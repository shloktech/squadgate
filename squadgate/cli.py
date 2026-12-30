"""python run.py <command>. Every command goes through the same gate and reader the squads use."""

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

import duckdb

from . import contracts, gate, ingest, steward
from .audit import audit
from .catalog import Catalog
from .config import VAR, command
from .reader import NotInRelease, Snapshot
from .sqlkit import SqlError
from .store import Damaged


def table(columns, rows, limit=40) -> str:
    cells = [[str(c) for c in columns]] + [
        ["" if v is None else str(v) for v in r] for r in rows[:limit]
    ]
    widths = [max(len(r[i]) for r in cells) for i in range(len(columns))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in cells]
    lines.insert(1, "  ".join("-" * w for w in widths))
    if len(rows) > limit:
        lines.append(f"... {len(rows) - limit:,} more rows")
    return "\n".join(lines)


def read_text(path: Path) -> tuple[str, int | None]:
    """A file's text, and the release named in its first line by `show`. PowerShell's > may write UTF-16 or a BOM."""
    data = path.read_bytes()
    text = data.decode(
        "utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    ).replace("\r\n", "\n")
    base = re.match(r"(?:--|#) base release (\d+)[^\n]*\n", text)
    text = text[base.end() :] if base else text
    if not text.strip():
        raise ValueError(f"{path} is empty")
    return text, int(base[1]) if base else None


WHY = {
    "loss": "rows with these keys are live now and missing from the new file",
    "mistake": "the new contract accepts a draft that was once rejected; approving this says it was no mistake, for good",
    "untested": "a draft that was once rejected no longer fits the new contract, so it could not be tried again",
}


def report(cat: Catalog, outcome: gate.Outcome) -> int:
    run, live = command(cat.root), cat.head()[1]
    print(
        f"{outcome.status.upper()}"
        + (f" in release {outcome.release}" if outcome.release and outcome.ok else "")
        + (f" ({outcome.detail})" if outcome.detail and not outcome.failures else "")
    )
    for f in outcome.failures:
        print(
            f"  {f['product']} (owner {f['owner']}) failed {f['check']}: {f['sample']}"
        )
    if outcome.status == "needs_approval":
        for subject, who in outcome.needs:
            if why := WHY.get(subject.split(":")[0]):
                print(f"  # {why}")
            print(f'  {run} approve --as {who} "{subject}"')
        print(f"  then: {run} resume {outcome.change}")
    elif outcome.status == "conflict":
        product = outcome.needs[0][0]
        if product.startswith("raw."):
            print(
                f"  Another delivery came first. If yours is the newer one, send it again: {run} ingest <file>"
            )
            return 1
        if product in live:
            print(
                f"  Look at the live version: {run} show {product} --sql   (or --contract)"
            )
        print(
            f"  If you have already taken it into account, propose again with --base {outcome.release}"
        )
    elif outcome.change and (others := outcome.others()):
        print("  If that is intended, their owners can join this change:")
        for product, owner in others:
            print(
                f"  {run} propose --change {outcome.change} --squad {owner} --product {product} --contract <file>"
            )
    for f in outcome.failures:
        if (
            f["check"] == "schema"
            and f["product"].startswith("raw.")
            and outcome.change
        ):
            print(
                f"  If the source really has new columns, add a contract that lists them to this delivery:\n"
                f"  {run} propose --change {outcome.change} --squad {f['owner']} --product {f['product']} --contract <file>"
            )
    return 0 if outcome.ok else 1


def scale(text: str) -> float:
    if not 0 < float(text) <= 100:
        raise argparse.ArgumentTypeError("must be above 0, for example 0.01 or 1")
    return float(text)


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(
        prog="run.py",
        description="Squads build in parallel; readers only see proven releases.",
    )
    ap.add_argument(
        "--store",
        type=Path,
        help="warehouse folder (default: var/demo, or var/ui for the web page)",
    )
    sub = ap.add_subparsers(dest="command")

    p = sub.add_parser(
        "demo", help="the full run: build, race, break, repair, audit (default)"
    )
    p.add_argument("--sf", type=scale, default=1.0)
    p.add_argument(
        "--llm",
        action="store_true",
        help="let Claude write the SQL instead of the scripted agent",
    )

    p = sub.add_parser("serve", help="the web page and its API, on this computer only")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--no-browser", action="store_true", help="do not open the page")
    p.add_argument(
        "--host",
        default="127.0.0.1",
        help="leave this: whoever can reach the page can act as any squad. "
        "Only a container needs 0.0.0.0",
    )

    p = sub.add_parser("propose", help="act as an agent: submit SQL and/or a contract")
    p.add_argument("--squad", required=True)
    p.add_argument("--product", required=True)
    p.add_argument("--sql", type=Path)
    p.add_argument("--contract", type=Path)
    p.add_argument("--retire", action="store_true")
    p.add_argument(
        "--base",
        type=int,
        help="release the draft was started from (default: what `show` wrote in the "
        "file's first line, else the live one)",
    )
    p.add_argument(
        "--change", help="join an existing change instead of starting a new one"
    )

    p = sub.add_parser("resume", help="send an existing change through the gate again")
    p.add_argument("change")
    p = sub.add_parser("approve", help="approve one exact change of meaning")
    p.add_argument("subject")
    p.add_argument("--as", dest="who", default="steward")
    p = sub.add_parser("refuse", help="say no to one exact change of meaning")
    p.add_argument("subject")
    p.add_argument("--as", dest="who", default="steward")
    p = sub.add_parser("read", help="query a release")
    p.add_argument("query")
    p.add_argument("--release", type=int)
    p = sub.add_parser("show", help="live SQL and contract of a product")
    p.add_argument("product")
    p.add_argument("--contract", action="store_true", help="print the contract only")
    p.add_argument("--sql", action="store_true", help="print the SQL only")
    p.add_argument(
        "--out",
        type=Path,
        help="write to this file instead (always UTF-8; a shell's > may damage accents)",
    )
    sub.add_parser("status", help="releases, products, rejected drafts, lessons")
    p = sub.add_parser("audit", help="independent recomputation of a release from raw")
    p.add_argument("--release", type=int)
    p = sub.add_parser("ingest", help="load raw data from a DuckDB file")
    p.add_argument("source", type=Path)
    p = sub.add_parser("repair", help="replace damaged files in the live release")
    p.add_argument(
        "--source",
        type=Path,
        help="for raw tables (default: the file each one was loaded from)",
    )
    p = sub.add_parser(
        "rollback", help="publish a product's older definition as a new release"
    )
    p.add_argument("--squad", required=True)
    p.add_argument("--product", required=True)
    p.add_argument("--to", type=int, required=True)

    a = ap.parse_args(argv)
    a.store = a.store or VAR / ("ui" if a.command == "serve" else "demo")
    if a.command == "serve":
        from .api import serve

        return serve(a.store.resolve(), a.port, not a.no_browser, a.host)
    if a.command in (None, "demo"):
        from .demo import demo

        return demo(a.store, getattr(a, "sf", 1.0), getattr(a, "llm", False))
    if not (a.store / "catalog.sqlite").exists():
        print(f"No warehouse in {a.store}. Create one first: {command(a.store)} demo")
        return 2
    try:
        return run(Catalog(a.store), a)
    except (
        Damaged,
        NotInRelease,
        SqlError,
        gate.ChangeClosed,
        KeyError,
        ValueError,
        OSError,
        OverflowError,
        RecursionError,
        duckdb.Error,
        sqlite3.DatabaseError,
    ) as e:
        print(f"ERROR: {e.args[0] if isinstance(e, KeyError) else e}")
        return 1


def run(cat: Catalog, a) -> int:
    if a.command == "propose":
        if bool(a.sql or a.contract) == a.retire:
            raise ValueError("give --sql and/or --contract, or --retire")
        if a.change and not cat.one("select 1 from change where id=?", a.change):
            raise ValueError(f"there is no change {a.change}")
        files = {
            k: read_text(v) for k, v in (("sql", a.sql), ("contract", a.contract)) if v
        }
        named = {base for _, base in files.values() if base is not None}
        named_in_file = a.base is None and bool(named)
        if a.base is None and len(named) > 1:
            raise ValueError(
                f"the two files were taken from different releases {sorted(named)}; start from one"
            )
        base = a.base if a.base is not None else named.pop() if named else cat.head()[0]
        change = gate.propose(
            cat,
            a.squad,
            a.product,
            retire=a.retire,
            base_release=base,
            change_id=a.change,
            **{k: text for k, (text, _) in files.items()},
        )
        print(f"change {change}, drafted against release {base}")
        outcome = gate.publish(cat, change)
        code = report(cat, outcome)
        if outcome.ok and named_in_file:
            print(
                f"  Your file still says it is based on release {base}. Run show again before the next edit."
            )
        return code
    if a.command == "resume":
        return report(cat, gate.publish(cat, a.change))
    if a.command == "approve":
        steward.approve(cat, a.subject, a.who)
        print(f"{a.who} approved {a.subject}")
        return 0
    if a.command == "refuse":
        steward.refuse(cat, a.subject, a.who)
        print(f"{a.who} refused {a.subject}")
        return 0
    if a.command == "read":
        snapshot = Snapshot(cat, a.release)
        columns, rows = snapshot.query(a.query)
        print(f"release {snapshot.release}\n{table(columns, rows)}")
        return 0
    if a.command == "show":
        release, items = cat.head()
        if a.product not in items:
            raise ValueError(
                f"release {release} has no {a.product}; it has {', '.join(items)}"
            )
        entry = items[a.product]
        sql, contract = cat.artifact(entry["artifact"])["sql"], gate.body_of(
            cat, entry["contract"]
        )
        if a.sql and a.contract or a.out and not (a.sql or a.contract):
            raise ValueError("choose one of --sql and --contract")
        if a.sql and not sql:
            raise ValueError(f"{a.product} is a raw table, so it has no SQL")
        if (
            a.sql or a.contract
        ):  # the first line lets propose notice edits made since this text was taken
            text = f"{'--' if a.sql else '#'} base release {release}\n{sql if a.sql else contract}"
            if a.out:
                a.out.write_text(text, encoding="utf-8", newline="\n")
                print(f"wrote {a.out}")
            else:
                print(text, end="")
        else:
            print(
                f"-- release {release}, owner {entry['owner']}\n{sql or '-- raw table'}\n{contract}"
            )
        return 0
    if a.command == "status":
        return status(cat)
    if a.command == "audit":
        problems = audit(cat.root, a.release)
        print(
            "\n".join(problems)
            or f"release {cat.head()[0] if a.release is None else a.release} is sound: files, lineage, rebuild and "
            "reference all match"
        )
        return 1 if problems else 0
    if a.command == "ingest":
        return report(cat, ingest.ingest(cat, a.source))
    if a.command == "repair":
        damaged, outcome = steward.repair(cat, a.source)
        print(f"damaged: {', '.join(damaged) or 'none'}")
        return report(cat, outcome)
    if a.command == "rollback":
        return report(cat, steward.rollback(cat, a.squad, a.product, a.to))
    return 2


def status(cat: Catalog) -> int:
    release, items = cat.head()
    print(f"live release: {release}\n")
    rows = []
    for product, e in items.items():
        art = cat.artifact(e["artifact"])
        rows.append(
            (
                product,
                e["owner"],
                f"{art['rows']:,}",
                art["id"][:8],
                e["contract"][:8],
                ", ".join(contracts.parse(gate.body_of(cat, e["contract"]))["grain"]),
            )
        )
    print(table(["product", "owner", "rows", "version", "contract", "grain"], rows))
    print("\nreleases")
    print(
        table(
            ["id", "squad", "reason", "at"],
            [
                tuple(r)
                for r in cat.all(
                    "select id, squad, reason, at from release order by id"
                )
            ],
        )
    )
    print("\nrejected drafts")
    print(
        table(
            ["squad", "product", "check", "evidence"],
            [
                (*tuple(r)[:3], r[3][:80])
                for r in cat.all(
                    "select squad, product, check_name, detail from attempt order by id"
                )
            ],
        )
    )
    print("\nlessons")
    print(
        table(
            ["mistake", "caught by", "learned by", "on"],
            [
                tuple(r)
                for r in cat.all(
                    "select mistake, check_name, squad, product from lesson order by at"
                )
            ],
        )
    )
    if unfinished := cat.all(
        "select squad, kind, product, status, detail from task where status<>'done' order by id"
    ):
        print("\nunfinished tasks")
        print(
            table(
                ["squad", "task", "product", "status", "why"],
                [(*tuple(r)[:4], r[4][:90]) for r in unfinished],
            )
        )
    if asked := cat.all(
        "select recipient, kind, body from message where done=0 order by id"
    ):
        print("\nwaiting for an answer")
        print(
            table(
                ["from", "about"],
                [
                    (r["recipient"], json.loads(r["body"]).get("subject") or r["kind"])
                    for r in asked
                ],
            )
        )
    size = sum(f.stat().st_size for f in cat.store.iterdir())
    print(
        f"\nstore: {size / 1e6:,.0f} MB. Old versions are kept; nothing is deleted automatically."
    )
    return 0
