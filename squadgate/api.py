"""The web API and the page that uses it: python run.py serve

Every function of squadgate is one HTTP call. The API adds no rules of its own: it calls the same gate, reader and
steward as the command line. It listens on this computer only, because a squad's name is taken on trust. In a container it
listens to everybody, and deploy/compose.yaml opens the container to this computer only.

A refusal by the gate is a normal answer (HTTP 200 with "status": "rejected"), not an error. HTTP errors mean that the
request itself could not be carried out.
"""

import difflib
import importlib.util
import json
import os
import signal
import socket
import sqlite3
import threading
import time
import tomllib
import uuid
import webbrowser
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import duckdb
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import contracts, demo, gate, ingest, sandbox, steward, store
from .audit import audit
from .catalog import Catalog
from .config import WAREHOUSE
from .jobs import JobRunning, Jobs
from .reader import NotInRelease, Snapshot
from .readers import session
from .sandbox import JobFailed, plain
from .sqlkit import SqlError
from .squads import NET_OF_RETURNS, restate

WEB = Path(__file__).resolve().parent / "web"
VERSION = (
    os.environ.get("SQUADGATE_VERSION") or "dev"
)  # a container knows which commit it was built from
FILES_HINT = os.environ.get(
    "SQUADGATE_FILES_HINT", ""
)  # where this server finds files, if that is not obvious
ROWS = 200  # a page needs no more
QUERY_SECONDS = 60
EDIT_SECONDS = 120  # for all SQL edits of one delivery together
OWNERS = {
    product: squad for squad, products in demo.TEAM.items() for product in products
}

RULES = [
    ("Starting point", "Has someone else changed this since you looked at it?"),
    ("Ownership", "Is this product yours?"),
    ("Same versions", "Was everything built from the files that are in this release?"),
    ("Proof", "Did the contract pass on exactly these files?"),
    (
        "Nothing else moved",
        "Is everything you did not touch still as its owner left it?",
    ),
    (
        "Old mistakes",
        "Was a new contract tried on the mistakes that were caught before?",
    ),
    ("Approval", "Did the right people approve this exact change of meaning?"),
]

DELIVERIES = {
    "bad_dates": (
        "Impossible dates",
        "1% of all orders get a date one year later, so they ship before they were placed.",
        demo.SHIFTED_DATES,
    ),
    "lost_order": (
        "A lost order",
        "The newest order and its lines are missing from the file.",
        demo.LOST_ORDER,
    ),
    "new_order": (
        "A good delivery",
        "One new order, one new customer without orders, and one new supplier.",
        demo.NEW_ORDER,
    ),
}

MESSAGES = {
    "published": "Published in release {release}. Everybody reads it from now on.",
    "unchanged": "Nothing to do: this is already live in release {live}.",
    "rejected": "Refused. Readers still see release {live}.",
    "conflict": "Refused: someone else published first. Look at the live version, then propose again.",
    "waiting": "Not possible yet: a table that is needed would be missing. Readers still see release {live}.",
    "needs_approval": "All checks passed, but this step also needs a person to approve it.",
    "lost_race": "Too many other changes went live meanwhile. Send it through the gate again.",
    "damaged": "A stored file is damaged, so nothing is built on it. Run a repair first.",
}


# --- what callers send ------------------------------------------------------------------------------------------


class Body(BaseModel):
    model_config = ConfigDict(
        extra="forbid"
    )  # a misspelt field must not be ignored in silence


class Load(Body):
    sf: float = Field(
        0.01,
        gt=0,
        le=10,
        description="TPC-H scale factor: 0.01 is quick, 1 is the full size",
    )
    erase: bool = Field(
        False, description="must be true if the warehouse already holds something"
    )


class FullDemo(Load):
    llm: bool = Field(
        False,
        description="let Claude write the SQL (needs requirements-llm.txt and an API key)",
    )


class Build(Body):
    llm: bool = Field(
        False,
        description="let Claude write the SQL (needs requirements-llm.txt and an API key)",
    )


class Redefine(Body):
    human: bool = Field(
        True,
        description="true: you are the steward and answer each request. false: a script approves",
    )


class Proposal(Body):
    squad: str = Field(min_length=1, max_length=60, examples=["finance"])
    product: str = Field(min_length=1, max_length=100, examples=["revenue_monthly"])
    sql: str | None = Field(None, description="one SELECT statement")
    contract: str | None = Field(None, description="the full contract text (TOML)")
    retire: bool = False
    base_release: int | None = Field(
        None,
        ge=0,
        description="the release the author was looking at; this is what prevents "
        "lost updates. Default: the live one",
    )
    change: str | None = Field(
        None, description="join this existing change instead of starting a new one"
    )
    reason: str = Field("", max_length=300)
    publish: bool = Field(
        True, description="false: only record the draft; publish it later"
    )


class Decision(Body):
    subject: str = Field(description="exactly as listed by GET /api/approvals")
    approver: str = "steward"
    approve: bool = Field(description="false refuses")


class Rollback(Body):
    squad: str = Field(min_length=1, examples=["finance"])
    product: str = Field(min_length=1, examples=["revenue_monthly"])
    to: int = Field(ge=1, description="the release whose version should come back")


class Repair(Body):
    source: str | None = Field(
        None,
        description="for raw tables: a DuckDB file to restore from (default: where each came from)",
    )


class Question(Body):
    sql: str = Field(
        min_length=1,
        examples=["select * from nation_scorecard order by net_revenue desc"],
    )
    release: int | None = Field(None, ge=1, description="default: the live one")
    limit: int = Field(ROWS, ge=1, le=5000)


class Audit(Body):
    release: int | None = Field(None, ge=1, description="default: the live one")


class Delivery(Body):
    preset: Literal["bad_dates", "lost_order", "new_order"] | None = None
    edits: list[str] | None = Field(
        None,
        description="or your own SQL statements, run on a copy of the live raw data",
    )


class FileDelivery(Body):
    path: str = Field(
        min_length=1,
        description="a DuckDB file on this computer that holds the eight TPC-H tables",
    )


class Damage(Body):
    product: str = Field(
        "customers",
        description="flip one byte in the middle of this product's live file",
    )


class Crash(Body):
    product: str = "customers"
    at: Literal[
        "planned",
        "files_written",
        "built",
        "verified",
        "before_commit",
        "inside_commit_before_insert",
        "inside_commit_after_insert",
        "after_commit",
    ] = "inside_commit_after_insert"


# --- the warehouse behind the API ---------------------------------------------------------------------------------


class Busy(Exception):
    """The request is fine, but not right now."""


class NotFound(Exception):
    pass


class Warehouse:
    """Opens the catalog once per request, and makes sure nobody has it open while it is being erased."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.jobs = Jobs(self.root)
        self.delivering = threading.Lock()
        self.state, self.users, self.erasing = threading.Condition(), 0, False

    @property
    def exists(self) -> bool:
        return (self.root / "catalog.sqlite").exists()

    @contextmanager
    def open(self):
        with self.state:
            if self.erasing:
                raise Busy(
                    "the warehouse is being set up again; try once more in a moment"
                )
            if not self.exists:
                raise Busy(
                    "there is no warehouse yet; load the raw data first (POST /api/warehouse)"
                )
            self.users += 1
        try:
            cat = Catalog(self.root)
            try:
                yield cat
            finally:
                cat.close()
        finally:
            with self.state:
                self.users -= 1
                self.state.notify_all()

    def restart(self, erase: bool) -> None:
        """Empty warehouse with the approved starting contracts. Refuses to throw anything away unless told to.

        Only called by Jobs.start, once nothing else can start any more."""
        with self.state:
            self.erasing = True
        try:
            if self.exists and not erase:
                cat = Catalog(self.root)
                release = cat.head()[0]
                cat.close()
                if release:
                    raise Busy(
                        f'{self.root} already holds release {release}. Send "erase": true to start again without it'
                    )
            with self.state:
                if not self.state.wait_for(lambda: self.users == 0, timeout=20):
                    raise Busy(
                        "other requests are still using the warehouse; try again when they have finished"
                    )
            try:
                demo.reset(self.root)
            except SystemExit as e:  # its message is meant for people
                raise Busy(str(e)) from None
            cat = Catalog(self.root)
            ingest.seed_approvals(cat)
            cat.close()
        finally:
            with self.state:
                self.erasing = False

    def answer(self, cat: Catalog, outcome: gate.Outcome) -> dict:
        """An outcome in words, with everything a person needs to decide what to do next."""
        if outcome.change:
            with cat.write() as db:
                db.execute("delete from asked where change_id=?", (outcome.change,))
                if outcome.status == "needs_approval":
                    db.executemany(
                        "insert or ignore into asked(change_id, subject, approver) values (?,?,?)",
                        [(outcome.change, *need) for need in outcome.needs],
                    )
        live = cat.head()[0]
        return {
            "status": outcome.status,
            "ok": outcome.ok,
            "change": outcome.change,
            "squad": outcome.squad,
            "release": outcome.release if outcome.ok else None,
            "live_release": live,
            "message": MESSAGES[outcome.status].format(
                release=outcome.release, live=live
            ),
            "detail": outcome.detail,
            "failures": outcome.failures,
            "approvals": (
                [describe(cat, s, who, outcome.change) for s, who in outcome.needs]
                if outcome.status == "needs_approval"
                else []
            ),
            "conflicts": (
                [{"product": p, "squad": s} for p, s in outcome.needs]
                if outcome.status == "conflict"
                else []
            ),
            "missing": list(outcome.needs) if outcome.status == "waiting" else [],
            "can_join": (
                [{"product": p, "owner": o} for p, o in outcome.others()]
                if outcome.change
                else []
            ),
        }


def entry_of(
    cat: Catalog, product: str, release: int | None = None
) -> tuple[int, dict, dict]:
    """(release, its items, this product's entry)"""
    rid, items = cat.head() if release is None else (release, cat.release(release))
    if product not in items:
        raise NotFound(f"release {rid} has no {product}")
    return rid, items, items[product]


def describe(
    cat: Catalog,
    subject: str,
    approver: str,
    change: str | None = None,
    asked_by: str | None = None,
) -> dict:
    """One approval in words, with the exact difference it is about."""
    kind, product, rest = subject.split(":", 2)
    before, _, after = rest.partition("->")

    def draft(tid: str) -> str:
        return next(
            (
                r["sql"]
                for r in cat.all(
                    "select sql from attempt where product=? and sql is not null",
                    product,
                )
                if gate.text_id(r["sql"]) == tid
            ),
            "",
        )

    def body(cid: str) -> str:
        row = cat.one("select body from contract where id=?", cid)
        return row["body"] if row else ""

    diff = []
    if kind == "contract":
        title = (
            f"{product} is new: approve its contract"
            if before == "new"
            else f"The meaning of {product} changes"
        )
        old = "" if before == "new" else body(before)
        diff = [
            line
            for line in difflib.unified_diff(
                old.splitlines(), body(after).splitlines(), n=1, lineterm=""
            )
        ][2:]
    elif kind == "retire":
        title = f"{product} will no longer exist"
    elif kind == "loss":
        lost = before.partition(":")[0]
        title = (
            f"1 row of {product} that is live now is missing from the new file"
            if lost == "1"
            else f"{lost if lost == 'unknown' else format(int(lost), ',')} rows of {product} that are live now are missing from the new file"
        )
    elif kind == "mistake":
        title = f"The new contract of {product} accepts a draft that was rejected before. Approving says it was no mistake, for good"
        diff = [" " + line for line in draft(rest).splitlines()]
    else:
        title = f"A rejected draft of {product} no longer fits the new contract, so it could not be tried again"
        diff = [" " + line for line in draft(before.partition(":")[0]).splitlines()]
    state = (
        "approved"
        if gate.approved(cat, subject, approver)
        else (
            "refused" if gate.approved(cat, subject, approver, granted=0) else "waiting"
        )
    )
    return {
        "subject": subject,
        "approver": approver,
        "kind": kind,
        "product": product,
        "title": title,
        "diff": diff,
        "change": change,
        "changes": [],
        "asked_by": asked_by,
        "state": state,
    }


def differences(cat: Catalog, before: dict, after: dict) -> list[dict]:
    """What one release changed, product by product."""
    out = []
    for product in sorted({*before, *after}):
        old, new = before.get(product), after.get(product)
        if old == new:
            continue
        what = (
            "retired"
            if not new
            else (
                "new"
                if not old
                else " and ".join(
                    (["contract"] if old["contract"] != new["contract"] else [])
                    + (
                        ["data" if product.startswith("raw.") else "SQL"]
                        if gate.version(cat, old) != gate.version(cat, new)
                        else []
                    )
                )
                or "rebuilt"
            )
        )
        out.append({"product": product, "what": what})
    return out


CHANGES = (
    "select c.*, r.id rid, (select count(*) from attempt a where a.change_id=c.id) refusals, "
    "(select count(*) from asked k where k.change_id=c.id) asks from change c left join release r on r.change_id=c.id"
)


def in_short(cat: Catalog, c) -> dict:
    """One row of CHANGES in words."""
    return {
        "change": c["id"],
        "squad": c["squad"],
        "reason": c["reason"],
        "at": c["at"],
        "status": c["status"],
        "release": c["rid"],
        "refusals": c["refusals"],
        "needs_approval": bool(c["asks"])
        and c["rid"] is None
        and not overtaken(cat, c["id"]),
        "parts": [
            {
                "product": p["product"],
                "squad": p["squad"],
                "sql": p["sql"] is not None,
                "contract": p["contract"] is not None,
                "retire": bool(p["retire"]),
            }
            for p in gate.parts_of(cat, c["id"])
            if p["sql"] or p["contract"] or p["artifact"] or p["retire"]
        ],
    }


def overtaken(cat: Catalog, change: str) -> list[dict]:
    """The products of an unpublished change that somebody else has changed since. It can no longer go live."""
    return [
        {"product": r.product, "why": r.detail}
        for r in gate.out_of_date(cat, gate.parts_of(cat, change), cat.head()[1])
    ]


def live_source(cat: Catalog) -> str:
    """The file most of the live raw data was loaded from last."""
    raw = [
        cat.artifact(e["artifact"])
        for p, e in cat.head()[1].items()
        if p.startswith("raw.")
    ]
    if not raw:
        raise Busy("load the raw data first (POST /api/warehouse)")
    return max(raw, key=lambda a: a["at"])["origin"]


def playbook(product: str) -> dict:
    folder = WAREHOUSE / "playbooks" / product
    book = tomllib.loads((folder / "playbook.toml").read_text(encoding="utf-8")).get(
        "draft", {}
    )
    return {
        "product": product,
        "owner": OWNERS[product],
        "contract": contracts.load(product),
        "drafts": [
            {
                "name": f.name,
                "mistake": book.get(f.name, {}).get("mistake"),
                "sql": f.read_text(encoding="utf-8"),
            }
            for f in sorted(folder.glob("*.sql"))
        ],
    }


# --- the API ------------------------------------------------------------------------------------------------------

TAGS = [
    {
        "name": "Setup and jobs",
        "description": "Create the warehouse and run the long stages. A stage returns a job to follow.",
    },
    {
        "name": "Look",
        "description": "What is live, how it was built, and everything that happened.",
    },
    {
        "name": "Read",
        "description": "Query one release. Files are hashed before and after, so an altered file gives an error.",
    },
    {
        "name": "Change",
        "description": "Everything that can alter what people read. All of it goes through the gate.",
    },
    {"name": "Approve", "description": "What the human steward does."},
    {"name": "Raw data", "description": "Deliveries from the source system."},
    {"name": "Check", "description": "Independent proof that a release is right."},
    {
        "name": "Attack",
        "description": "Break something on purpose, to see what the system does.",
    },
]


def create_app(root: Path) -> FastAPI:
    app = FastAPI(
        title="squadgate",
        version="1.0",
        description=__doc__.split("\n", 2)[2],
        openapi_tags=TAGS,
    )
    wh = Warehouse(root)
    app.state.warehouse = wh
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.middleware("http")
    async def same_site(request: Request, call_next):
        """Another web page open in the same browser must not be able to press our buttons."""
        origin = request.headers.get("origin")
        if request.method not in ("GET", "HEAD") and (
            (origin and urlsplit(origin).netloc != request.headers.get("host"))
            or request.headers.get("sec-fetch-site", "same-origin")
            not in ("same-origin", "none")
        ):
            return JSONResponse(
                {
                    "detail": "requests from other websites are refused",
                    "kind": "forbidden",
                },
                403,
            )
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    def problem(status: int, kind: str):
        async def handler(_request, error):
            text = (
                error.args[0]
                if isinstance(error, KeyError) and error.args
                else str(error)
            )
            return JSONResponse({"detail": str(text), "kind": kind}, status)

        return handler

    for error, status, kind in (
        (store.Damaged, 409, "damaged"),
        (Busy, 409, "busy"),
        (JobRunning, 409, "busy"),
        (gate.ChangeClosed, 409, "closed"),
        (NotFound, 404, "not_found"),
        (KeyError, 404, "not_found"),
        (NotInRelease, 404, "not_found"),
        (SqlError, 400, "sql"),
        (duckdb.Error, 400, "sql"),
        (ValueError, 400, "invalid"),
        (OverflowError, 400, "invalid"),
        (RecursionError, 400, "invalid"),
        (OSError, 400, "file"),
        (sqlite3.DatabaseError, 503, "catalog"),
    ):
        app.add_exception_handler(error, problem(status, kind))

    # Setup and jobs

    @app.post("/api/warehouse", tags=["Setup and jobs"], status_code=202)
    def load_raw_data(body: Load):
        """Empty the warehouse, then create TPC-H data and send it through the gate."""
        return wh.jobs.start("load", lambda: wh.restart(body.erase), sf=body.sf)

    @app.post("/api/demo", tags=["Setup and jobs"], status_code=202)
    def run_full_demo(body: FullDemo):
        """The same run as `python run.py`: build, race, attack, repair, audit. Empties the warehouse first."""
        need_llm(body.llm)
        return wh.jobs.start(
            "full", lambda: wh.restart(body.erase), sf=body.sf, llm=body.llm
        )

    @app.post("/api/squads/build", tags=["Setup and jobs"], status_code=202)
    def let_squads_build(body: Build):
        """Four squad processes build every product that does not exist yet, while two readers query all the time."""
        need_llm(body.llm)
        with wh.open() as cat:
            items = cat.head()[1]
            if "raw.orders" not in items:
                raise Busy("load the raw data first (POST /api/warehouse)")
            if all(p in items for p in OWNERS):
                raise Busy(
                    "all seven products are already published. Load the raw data again to start over"
                )
        return wh.jobs.start("build", llm=body.llm)

    @app.post("/api/squads/redefine", tags=["Setup and jobs"], status_code=202)
    def let_core_change_net_revenue(body: Redefine):
        """Core leaves returned goods out of net revenue, which affects five products of four squads, while Finance
        publishes an edit of its own. With human=true the squads wait for your answers at /api/approvals.
        """
        with wh.open() as cat:
            items = cat.head()[1]
            if missing := [p for p in OWNERS if p not in items]:
                raise Busy(
                    f"let the squads build first; {', '.join(missing)} is not published yet"
                )
            contract = gate.body_of(cat, items["order_lines"]["contract"])
            if restate(contract, NET_OF_RETURNS) == contract:
                raise Busy(
                    "this definition is already in force. Load the raw data again to see the change once more"
                )
        return wh.jobs.start("redefine", human=body.human)

    @app.post("/api/checks/race", tags=["Check"], status_code=202)
    def race_with_rules_on_and_off():
        """Is it the rules that protect readers, or luck? In a small separate warehouse, the same collision runs twice:
        with the rules on, and with some of them switched off."""
        return wh.jobs.start("race")

    @app.get("/api/jobs", tags=["Setup and jobs"])
    def list_jobs():
        """The latest 50, newest first."""
        return wh.jobs.find()

    def known(job_id: int, after: int | None = None) -> dict:
        if not (job := wh.jobs.get(job_id, after)):
            raise NotFound(f"there is no job {job_id}")
        return job

    @app.get("/api/jobs/{job_id}", tags=["Setup and jobs"])
    def follow_job(
        job_id: int,
        after: int = Query(
            0, ge=0, description="send only output lines from this position on"
        ),
    ):
        return known(job_id, after)

    @app.post("/api/jobs/{job_id}/stop", tags=["Setup and jobs"])
    def stop_job(job_id: int):
        """End a running job with all its processes. What was published stays, and the squads go on from there next time."""
        return wh.jobs.stop(known(job_id)["id"])

    # Look

    @app.get("/api/health", tags=["Look"])
    def health():
        """Can this server answer, and which version is it?"""
        with suppress(
            Busy
        ), wh.open() as cat:  # an empty warehouse, or one that is being emptied, is no fault of the server
            cat.head()
        return {"version": VERSION}

    @app.get("/api/overview", tags=["Look"])
    def overview():
        """One small answer for a page that refreshes all the time."""
        base = {
            "version": VERSION,
            "root": str(wh.root),
            "exists": wh.exists,
            "job": wh.jobs.last(),
            "llm_installed": bool(importlib.util.find_spec("anthropic")),
            "created": None,
            "release": 0,
            "products": 0,
            "raw_tables": 0,
            "rejected": 0,
            "lessons": 0,
            "waiting_approvals": 0,
            "restated": False,
            "damaged": [],
        }
        if wh.erasing:
            del base[
                "created"
            ]  # not known yet: this may still be refused, and until then the page must not forget anything
        if not wh.exists or wh.erasing:
            return base
        with wh.open() as cat:
            release, items = cat.head()
            contract = (
                gate.body_of(cat, items["order_lines"]["contract"])
                if "order_lines" in items
                else ""
            )
            first = cat.one("select at from release order by id limit 1")
            return {
                **base,
                "release": release,
                "created": first and first["at"],
                "products": sum(not p.startswith("raw.") for p in items),
                "raw_tables": sum(p.startswith("raw.") for p in items),
                "rejected": cat.one("select count(*) from attempt")[0],
                "lessons": cat.one("select count(*) from lesson")[0],
                "waiting_approvals": sum(a["state"] == "waiting" for a in pending(cat)),
                "restated": bool(contract)
                and restate(contract, NET_OF_RETURNS) == contract,
                "damaged": [
                    p
                    for p, e in items.items()
                    if cat.artifact(e["artifact"])["damaged"]
                ],
            }

    @app.get("/api/products", tags=["Look"])
    def list_products(
        release: int | None = Query(None, ge=1, description="default: the live one")
    ):
        """Every table of a release, with what it is built from. This is enough to draw the dependency graph."""
        with wh.open() as cat:
            rid, items = (
                cat.head() if release is None else (release, cat.release(release))
            )
            out = []
            for product, e in items.items():
                a, c = cat.artifact(e["artifact"]), contracts.parse(
                    gate.body_of(cat, e["contract"])
                )
                out.append(
                    {
                        "product": product,
                        "owner": e["owner"],
                        "raw": product.startswith("raw."),
                        "rows": a["rows"],
                        "version": a["id"][:8],
                        "contract": e["contract"][:8],
                        "grain": c["grain"],
                        "meaning": c["meaning"],
                        "reads": sorted(gate.inputs(a)),
                        "damaged": bool(a["damaged"]),
                        "built": a["at"],
                    }
                )
            return {"release": rid, "products": out}

    @app.get("/api/products/{product}", tags=["Look"])
    def show_product(product: str, release: int | None = Query(None, ge=1)):
        """SQL, contract, the evidence that it is right, and its history. `release` is the base for an edit."""
        with wh.open() as cat:
            rid, items, e = entry_of(cat, product, release)
            a, text = cat.artifact(e["artifact"]), gate.body_of(cat, e["contract"])
            c = contracts.parse(text)
            verdict = cat.one(
                "select evidence from verdict where contract_id=? and reads=?",
                e["contract"],
                gate.key(
                    {r: items.get(r, {}).get("artifact") for r in contracts.reads(c)}
                ),
            )
            tested = json.loads(
                cat.one("select admitted from contract where id=?", e["contract"])[
                    "admitted"
                ]
                or "{}"
            )
            history, before = [], {}
            for r in cat.all(
                "select id, squad, reason, at, items from release order by id"
            ):
                after = json.loads(r["items"])
                history += [
                    {
                        "release": r["id"],
                        "squad": r["squad"],
                        "reason": r["reason"],
                        "at": r["at"],
                        "what": d["what"],
                    }
                    for d in differences(
                        cat,
                        {k: v for k, v in before.items() if k == product},
                        {k: v for k, v in after.items() if k == product},
                    )
                ]
                before = after
            return {
                "product": product,
                "release": rid,
                "owner": e["owner"],
                "raw": product.startswith("raw."),
                "sql": a["sql"],
                "contract": text,
                "meaning": c["meaning"],
                "decisions": c.get("decisions", []),
                "grain": c["grain"],
                "columns": c["columns"],
                "rows": a["rows"],
                "file": a["path"],
                "sha256": a["sha256"],
                "origin": a["origin"],
                "reads": sorted(gate.inputs(a)),
                "damaged": bool(a["damaged"]),
                "used_by": sorted(
                    p
                    for p, x in items.items()
                    if product in gate.inputs(cat.artifact(x["artifact"]))
                ),
                "checks": json.loads(verdict["evidence"])["checks"] if verdict else [],
                "planted_faults": tested,
                "history": history[::-1],
            }

    @app.get("/api/releases", tags=["Look"])
    def list_releases():
        """Newest first, with what each one changed."""
        with wh.open() as cat:
            out, before = [], {}
            for r in cat.all("select * from release order by id"):
                after = json.loads(r["items"])
                spent = cat.all(
                    "select subject, approver from approval where used_in=?", r["id"]
                )
                out.append(
                    {
                        "release": r["id"],
                        "squad": r["squad"],
                        "reason": r["reason"],
                        "at": r["at"],
                        "change": r["change_id"],
                        "changed": differences(cat, before, after),
                        "approved_by": sorted({s["approver"] for s in spent}),
                    }
                )
                before = after
            return out[::-1]

    @app.get("/api/changes", tags=["Look"])
    def list_changes(limit: int = Query(50, ge=1, le=500)):
        """Every change that was proposed, newest first, whether it was published or not."""
        with wh.open() as cat:
            return [
                in_short(cat, c)
                for c in cat.all(
                    f"{CHANGES} order by c.at desc, c.rowid desc limit ?", limit
                )
            ]

    @app.get("/api/changes/{change}", tags=["Look"])
    def show_change(change: str):
        """One change: what it became, what it still waits for, and whether something else went live first."""
        with wh.open() as cat:
            c = cat.one(f"{CHANGES} where c.id=?", change)
            if not c:
                raise NotFound(f"there is no change {change}")
            short = in_short(cat, c)
            asked = (
                cat.all("select subject, approver from asked where change_id=?", change)
                if short["needs_approval"]
                else []
            )
            return {
                **short,
                "approvals": [
                    describe(cat, a["subject"], a["approver"], change) for a in asked
                ],
                "conflicts": [] if c["rid"] else overtaken(cat, change),
            }

    @app.get("/api/rejections", tags=["Look"])
    def list_rejected_drafts(limit: int = Query(100, ge=1, le=1000)):
        """Every refused draft, with the check that caught it. New contracts are tried on these again."""
        with wh.open() as cat:
            return [
                dict(r)
                for r in cat.all(
                    'select id, change_id change, squad, product, check_name "check", detail, sql, at '
                    "from attempt order by id desc limit ?",
                    limit,
                )
            ]

    @app.get("/api/squads", tags=["Look"])
    def show_squads():
        """What the squads are working on, what they wrote to each other, and what they have learned."""
        with wh.open() as cat:
            return {
                "team": demo.TEAM,
                "tasks": [
                    dict(r)
                    for r in cat.all(
                        "select id, squad, kind, product, status, detail from task order by id"
                    )
                ],
                "messages": [
                    {
                        "id": m["id"],
                        "from": m["sender"],
                        "to": m["recipient"],
                        "kind": m["kind"],
                        "change": m["change_id"],
                        "about": about(json.loads(m["body"])),
                        "answered": bool(m["done"]),
                        "at": m["at"],
                    }
                    for m in cat.all("select * from message order by id")
                ],
                "lessons": [
                    dict(r)
                    for r in cat.all(
                        'select mistake, check_name "check", squad, product, release_id release, at '
                        "from lesson order by at"
                    )
                ],
            }

    @app.get("/api/playbooks", tags=["Look"])
    def list_prepared_drafts():
        """The scripted agents' drafts, wrong ones included, and each product's starting contract."""
        return [playbook(p) for p in OWNERS]

    @app.get("/api/rules", tags=["Look"])
    def list_rules():
        """The seven questions the gate asks before every release: admissible() in gate.py."""
        return [
            {"number": i, "rule": rule, "question": question}
            for i, (rule, question) in enumerate(RULES, 1)
        ]

    # Read

    @app.post("/api/query", tags=["Read"])
    def ask(body: Question):
        """One SELECT on one release. Amounts come back as text, because a browser would round exact decimals."""
        began = time.perf_counter()
        with wh.open() as cat:
            snapshot = Snapshot(cat, body.release)
            try:
                columns, rows = snapshot.query_apart(
                    body.sql, body.limit + 1, QUERY_SECONDS
                )
            except JobFailed as e:
                raise SqlError(in_words(e)) from None
        return {
            "release": snapshot.release,
            "columns": columns,
            "rows": rows[: body.limit],
            "more": len(rows) > body.limit,
            "ms": round((time.perf_counter() - began) * 1000),
        }

    @app.get("/api/consistency", tags=["Read"])
    def do_reports_agree():
        """What a reader would notice first: do three products of two squads show the same revenue in this release?"""
        with wh.open() as cat:
            snapshot = Snapshot(cat)
            views = [
                p
                for p in ("revenue_monthly", "customer_value", "nation_scorecard")
                if p in snapshot.items
            ]
            totals = {
                p: plain(snapshot.scalar(f"select sum(net_revenue) from {p}"))
                for p in views
            }
            result = session(cat, snapshot)
        return {
            "release": snapshot.release,
            "totals": totals,
            "agree": result[1] is None if result else None,
            "problem": result[1] if result else None,
        }

    # Change

    @app.post("/api/changes", tags=["Change"])
    def propose(body: Proposal):
        """Act as an agent: hand in SQL, a contract, or both. The gate builds, checks, and publishes or refuses."""
        if bool(body.sql or body.contract) == body.retire:
            raise ValueError("send sql and/or contract, or retire")
        with wh.open() as cat:
            if body.change and not cat.one(
                "select 1 from change where id=?", body.change
            ):
                raise NotFound(f"there is no change {body.change}")
            base = cat.head()[0] if body.base_release is None else body.base_release
            change = gate.propose(
                cat,
                body.squad,
                body.product,
                reason=body.reason,
                base_release=base,
                change_id=body.change,
                sql=body.sql or None,
                contract=body.contract or None,
                retire=body.retire,
            )
            if not body.publish:
                return {
                    "status": "recorded",
                    "ok": True,
                    "change": change,
                    "squad": body.squad,
                    "live_release": cat.head()[0],
                    "message": "Recorded, but not sent through the gate yet.",
                }
            return wh.answer(cat, gate.publish(cat, change))

    @app.post("/api/changes/{change}/publish", tags=["Change"])
    def send_through_gate_again(change: str):
        """After an approval, a crash, or when another squad has joined. Safe to repeat: a change is published once."""
        with wh.open() as cat:
            if not cat.one("select 1 from change where id=?", change):
                raise NotFound(f"there is no change {change}")
            return wh.answer(cat, gate.publish(cat, change))

    @app.post("/api/rollbacks", tags=["Change"])
    def roll_back(body: Rollback):
        """Publish a product's older version as a new release. History only moves forward."""
        with wh.open() as cat:
            return wh.answer(
                cat, steward.rollback(cat, body.squad, body.product, body.to)
            )

    @app.post("/api/repairs", tags=["Change"])
    def repair(body: Repair):
        """Find damaged files in the live release, and publish a release without them."""
        with wh.open() as cat:
            damaged, outcome = steward.repair(
                cat, Path(body.source) if body.source else None
            )
            return {"damaged": damaged, **wh.answer(cat, outcome)}

    # Approve

    def pending(cat: Catalog) -> list[dict]:
        """Requests the squads have sent, and those of changes that came in through this API and can still go live."""
        found, late = {}, {}
        for m in cat.all(
            "select sender, recipient, change_id, body from message where kind='approval' and done=0 order by id"
        ):
            subject = json.loads(m["body"])["subject"]
            found[subject, m["recipient"]] = describe(
                cat, subject, m["recipient"], m["change_id"], m["sender"]
            )
        for a in cat.all(
            "select k.* from asked k join change c on c.id=k.change_id "
            "where not exists (select 1 from release r where r.change_id=k.change_id) order by c.at"
        ):
            key = a["subject"], a["approver"]
            if late.setdefault(a["change_id"], bool(overtaken(cat, a["change_id"]))):
                continue
            if key not in found:
                if steward.too_late(cat, a["subject"]):
                    continue  # the same step went live with another change
                found[key] = describe(cat, *key, a["change_id"])
            found[key]["changes"].append(a["change_id"])
        return list(found.values())

    @app.get("/api/approvals", tags=["Approve"])
    def list_approvals():
        """`pending`: what waits for an answer, each with the exact difference. `history`: every answer given."""
        with wh.open() as cat:
            return {
                "pending": pending(cat),
                "history": [
                    {
                        "subject": r["subject"],
                        "approver": r["approver"],
                        "at": r["at"],
                        "approved": bool(r["granted"]),
                        "used_in": r["used_in"],
                    }
                    for r in cat.all(
                        "select * from approval order by id desc limit 200"
                    )
                ],
            }

    @app.post("/api/approvals", tags=["Approve"])
    def decide(body: Decision):
        """Approve or refuse one exact step. An approval is good for one release. Afterwards, send the change again."""
        with wh.open() as cat:
            (steward.approve if body.approve else steward.refuse)(
                cat, body.subject, body.approver
            )
            asked = cat.one(
                "select change_id from asked where subject=? and approver=?",
                body.subject,
                body.approver,
            )
            return describe(
                cat, body.subject, body.approver, asked and asked["change_id"]
            )

    # Raw data

    @contextmanager
    def one_delivery():
        if not wh.delivering.acquire(blocking=False):
            raise Busy(
                "another delivery is being loaded; try again when it has finished"
            )
        try:
            yield
        finally:
            wh.delivering.release()

    @app.get("/api/deliveries", tags=["Raw data"])
    def list_deliveries():
        """Where the live raw data came from, and the prepared deliveries to try."""
        with wh.open() as cat:
            source = live_source(cat)
        return {
            "source": source,
            "hint": FILES_HINT,
            "presets": [
                {"preset": k, "title": t, "what": w, "edits": e}
                for k, (t, w, e) in DELIVERIES.items()
            ],
        }

    @app.post("/api/deliveries", tags=["Raw data"])
    def deliver(body: Delivery):
        """Write the live raw data into a new file, change that file with SQL, and load it like any delivery."""
        if (body.preset is None) == (not body.edits):
            raise ValueError("send either preset or edits")
        with wh.open() as cat:
            with one_delivery():
                live_source(cat)
                demo.tidy(cat)
                try:
                    outcome = demo.deliver(
                        cat,
                        *(DELIVERIES[body.preset][2] if body.preset else body.edits),
                        keep=True,
                        name=f"delivery-{uuid.uuid4().hex}.duckdb",
                        seconds=EDIT_SECONDS,
                    )
                except JobFailed as e:
                    raise SqlError(in_words(e)) from None
            return wh.answer(cat, outcome)

    @app.post("/api/deliveries/file", tags=["Raw data"])
    def deliver_file(body: FileDelivery):
        """Load a DuckDB file from this computer."""
        source = Path(body.path)
        if not source.is_file():
            raise NotFound(f"there is no file {source}")
        with wh.open() as cat:
            with one_delivery():
                outcome = ingest.ingest(cat, source)
            return wh.answer(cat, outcome)

    # Check

    @app.post("/api/audits", tags=["Check"])
    def audit_release(body: Audit):
        """Separate code rebuilds the whole release from raw data and compares every row. It trusts nothing the gate stored."""
        began = time.perf_counter()
        with wh.open() as cat:
            release = body.release or cat.head()[0]
            problems = audit(wh.root, release)
        return {
            "release": release,
            "sound": not problems,
            "problems": problems,
            "seconds": round(time.perf_counter() - began, 1),
        }

    # Attack

    @app.post("/api/attacks/damage", tags=["Attack"])
    def damage_file(body: Damage):
        """Change one byte of a stored file behind the system's back. Then read it, build on it, and repair it."""
        with wh.open() as cat:
            _, _, e = entry_of(cat, body.product)
            artifact = cat.artifact(e["artifact"])
            store.verify(
                cat, [artifact]
            )  # flipping the same byte twice would put it right again
            demo.damage(cat, body.product)
            return {
                "product": body.product,
                "file": artifact["path"],
                "message": f"One byte of {body.product} was changed on disk.",
            }

    @app.post("/api/attacks/crash", tags=["Attack"])
    def crash_while_publishing(body: Crash):
        """Publish a harmless edit in a process that is killed at the chosen step. Then send the change again."""
        with wh.open() as cat:
            before, _, e = entry_of(cat, body.product)
            sql = cat.artifact(e["artifact"])["sql"]
            if sql is None:
                raise ValueError("raw tables have no SQL; choose another product")
            text = "\n".join(
                line
                for line in sql.splitlines()
                if not line.startswith("-- crash test")
            )
            earlier = audit(wh.root, before, deep=False)
            change = gate.propose(
                cat,
                e["owner"],
                body.product,
                sql=f"-- crash test {time.time_ns()}\n{text}",
                reason=f"crash test on {body.product}",
                base_release=before,
            )
            code = demo.crash(cat, change, body.at)
            after = cat.head()[0]
            return {
                "change": change,
                "killed": code == 137,
                "exit_code": code,
                "at": body.at,
                "release_before": before,
                "release_after": after,
                "earlier": earlier,
                "problems": [
                    p for p in audit(wh.root, after, deep=False) if p not in earlier
                ],
                "message": (
                    f"The process died at {body.at!r}. Readers see release {after}."
                    if code == 137
                    else "The process ended before it reached that step."
                ),
            }

    # The page

    @app.get("/", include_in_schema=False)
    def page():
        return HTMLResponse(
            (WEB / "index.html")
            .read_text(encoding="utf-8")
            .replace("/static/", f"/static/{VERSION}/"),
            headers={
                "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'"
            },
        )

    app.mount(
        f"/static/{VERSION}", StaticFiles(directory=WEB), name="static"
    )  # so a browser never uses a file that it has kept from an earlier version
    return app


def about(body: dict) -> str:
    return (
        body.get("subject")
        or f"{body.get('product')}: {body.get('spec', {}).get('title', '')}"
    )


def in_words(e: JobFailed) -> str:
    return (
        "the SQL needed more than its process could give. Only that process died; try something smaller"
        if e.kind == "worker_died"
        else f"stopped: it {e}" if e.kind == "timeout" else str(e)
    )


def need_llm(wanted: bool) -> None:
    if wanted and not importlib.util.find_spec("anthropic"):
        raise HTTPException(
            409, "this needs one more package: pip install -r requirements-llm.txt"
        )


def serve(root: Path, port: int, browser: bool = True, host: str = "127.0.0.1") -> int:
    import uvicorn

    with socket.socket() as probe:
        if probe.connect_ex(("127.0.0.1", port)) == 0:
            print(
                f"Port {port} is in use, perhaps by another squadgate. Close it, or choose another: python run.py serve --port {port + 1}"
            )
            return 2
    url = f"http://127.0.0.1:{port}"
    print(
        f"squadgate is running. Stop it with Ctrl+C.\n  Demo page   {url}\n  API         {url}/docs\n  Warehouse   {root}",
        flush=True,
    )
    if browser:
        threading.Timer(1.5, webbrowser.open, [url]).start()

    class Server(uvicorn.Server):
        def handle_exit(self, sig, frame):
            """Ctrl+C means now. A plain request to end (docker stop) lets running requests finish: each has its time limit."""
            if sig != signal.SIGTERM:
                sandbox.abandon()
            super().handle_exit(sig, frame)

    Server(
        uvicorn.Config(create_app(root), host=host, port=port, log_level="warning")
    ).run()
    return 0
