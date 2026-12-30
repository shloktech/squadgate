"""The gate: the only code that can change what people read.

publish() = plan, build, verify, commit. Everything before commit runs without locks. commit() re-checks the whole
release that would result, in one short transaction, using admissible(). That function is the guarantee.
"""

import hashlib
import json
import random
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from . import contracts, store
from .catalog import Catalog, now
from .checks import VERSION as CHECKS, first_failure, passed
from .config import checkpoint
from .contracts import ContractError
from .sandbox import JobFailed, run_job
from .sqlkit import SqlError, refs, repeatable_refs

PARALLEL_JOBS = 3
MAX_TRIES = 8


@dataclass
class Outcome:
    status: str  # published | unchanged | rejected | conflict | waiting | needs_approval | lost_race | damaged
    release: int | None = None
    detail: str = ""
    failures: list = field(
        default_factory=list
    )  # [{product, owner, check, violations, sample}]
    needs: list = field(
        default_factory=list
    )  # [(subject, approver)], missing inputs, or [(product, squad)]
    change: str | None = None
    squad: str | None = None  # whose change it is

    @property
    def ok(self) -> bool:
        return self.status in ("published", "unchanged")

    def others(self) -> list[tuple[str, str]]:
        """If the only thing wrong is that other squads' products no longer pass, those products and their owners."""
        broken = [
            (f["product"], f["owner"])
            for f in self.failures
            if f["data"] and f["owner"] != self.squad
        ]
        return broken if len(broken) == len(self.failures) else []


@dataclass
class Reason:
    kind: str  # base | owner | closure | proof | drift | approval
    product: str
    detail: str


def text_id(text: str | None) -> str | None:
    return (
        None
        if text is None
        else hashlib.sha256(contracts.normal(text).encode()).hexdigest()[:16]
    )


# --- proposing -------------------------------------------------------------------------------------------------


class ChangeClosed(Exception):
    pass


SUBJECT = re.compile(
    r"contract:\S+:\w+->\w+|retire:\S+:\w+|loss:\S+:\w+:\w+->\w+|mistake:\S+:\w+|untested:\S+:\w+:\w+"
)


def submit(
    cat: Catalog,
    squad: str,
    reason: str,
    parts: list[dict],
    change_id: str | None = None,
    base_release: int | None = None,
    merge: bool = False,
) -> str:
    """Record a change and all its parts at once, so a process that dies here leaves either everything or nothing.

    Each part keeps the version its author was looking at (base_release). That base is never refreshed.
    With an existing change_id the parts join that change, unless it has already been published. merge=True keeps the
    half (SQL, contract or delivered file) of an earlier part by the same squad that the new part does not mention.
    """
    change_id = change_id or uuid.uuid4().hex[:12]
    with cat.write() as db:
        if cat.one("select 1 from release where change_id=?", change_id):
            raise ChangeClosed(
                f"change {change_id} is already published; start a new one"
            )
        items = (
            cat.head()[1]
            if base_release is None
            else (cat.release(base_release) if base_release else {})
        )
        db.execute(
            "insert or ignore into change(id, squad, reason, status, at) values (?,?,?,'open',?)",
            (change_id, squad, reason, now()),
        )
        for part in parts:
            seen = items.get(part["product"])
            text = {
                k: None if part.get(k) is None else contracts.normal(part[k])
                for k in ("sql", "contract")
            }
            text["artifact"] = part.get("artifact")
            base = version(cat, seen) if seen else None, (
                seen["contract"] if seen else None
            )
            earlier = cat.one(
                "select * from change_part where change_id=? and product=? and squad=?",
                change_id,
                part["product"],
                squad,
            )
            if merge and earlier and not (part.get("retire") or earlier["retire"]):
                kept = {
                    k: earlier[k]
                    for k in text
                    if text[k] is None and earlier[k] is not None
                }
                # An earlier raw part always counts: even an empty one says "this delivery relied on that version".
                if (kept or part["product"].startswith("raw.")) and base != (
                    earlier["base_sql"],
                    earlier["base_contract"],
                ):
                    raise ChangeClosed(
                        f"your earlier {' and '.join(kept) or 'part'} for {part['product']} in this change started "
                        "from another version; send both together in a new change"
                    )
                text |= kept
            db.execute(
                "insert or replace into change_part(change_id, product, squad, sql, contract, artifact, retire, base_sql, "
                "base_contract) values (?,?,?,?,?,?,?,?,?)",
                (
                    change_id,
                    part["product"],
                    squad,
                    text["sql"],
                    text["contract"],
                    text["artifact"],
                    int(part.get("retire", False)),
                    *base,
                ),
            )
    return change_id


def propose(
    cat: Catalog,
    squad: str,
    product: str,
    *,
    reason: str = "",
    change_id=None,
    base_release=None,
    **part,
) -> str:
    return submit(
        cat,
        squad,
        reason or f"{squad} updates {product}",
        [{"product": product, **part}],
        change_id,
        base_release,
        merge=True,
    )


def withdraw(cat: Catalog, change_id: str, squad: str, product: str) -> None:
    """Take our own part out of a change that has not been published."""
    with cat.write() as db:
        if not cat.one("select 1 from release where change_id=?", change_id):
            db.execute(
                "delete from change_part where change_id=? and squad=? and product=?",
                (change_id, squad, product),
            )


def version(cat: Catalog, entry: dict) -> str:
    """What makes this entry this author's work: the SQL text, or for raw tables, which have none, the delivery."""
    artifact = cat.artifact(entry["artifact"])
    return text_id(artifact["sql"]) or artifact["id"]


def parts_of(cat: Catalog, change_id: str) -> list:
    return cat.all(
        "select * from change_part where change_id=? order by product", change_id
    )


def approve(cat: Catalog, subject: str, approver: str) -> None:
    """Approve one exact step. It is spent by the release that uses it, so it cannot be replayed later."""
    decide(cat, subject, approver, True)


def refuse(cat: Catalog, subject: str, approver: str) -> None:
    """Say no. That stands until the same approver changes their mind."""
    decide(cat, subject, approver, False)


def decide(
    cat: Catalog, subject: str, approver: str, yes: bool, replace: bool = True
) -> bool:
    """Store an answer. With replace=False an answer that is already there stands, and the result is False."""
    if not SUBJECT.fullmatch(subject):
        raise ValueError(
            f"{subject!r} is not something that can be approved; copy the line the gate printed"
        )
    with cat.write() as db:
        if not replace and cat.one(
            "select 1 from approval where subject=? and approver=? and used_in is null",
            subject,
            approver,
        ):
            return False
        db.execute(
            "delete from approval where subject=? and approver=? and used_in is null",
            (subject, approver),
        )
        db.execute(
            "insert into approval(subject, approver, at, granted) values (?,?,?,?)",
            (subject, approver, now(), int(yes)),
        )
        return True


def approved(cat: Catalog, subject: str, approver: str, granted: int = 1) -> bool:
    return bool(
        cat.one(
            "select 1 from approval where subject=? and approver=? and used_in is null and granted=?",
            subject,
            approver,
            granted,
        )
    )


# --- the guarantee --------------------------------------------------------------------------------------------


def whole(part, live: dict | None) -> bool:
    """Does this part depend on both halves of the live version? One that edits only SQL, or only a contract, does not.

    A part that changes nothing says "I relied on this version staying live"; ingest uses it.
    """
    return bool(
        part["retire"]
        or part["artifact"]
        or not live
        or part["product"].startswith("raw.")
        or not (part["sql"] or part["contract"])
    )


def outdated(cat, part, live: dict | None) -> bool:
    """Has someone else published since the author looked?"""
    both = whole(part, live)
    return bool(
        (
            (part["sql"] or both)
            and part["base_sql"] != (version(cat, live) if live else None)
        )
        or (
            (part["contract"] or both)
            and part["base_contract"] != (live["contract"] if live else None)
        )
    )


def admissible(
    cat: Catalog, parts: list, old: dict, new: dict, skip=frozenset()
) -> list[Reason]:
    """May `new` replace `old` as what people read? Empty list = yes. Reads the catalog only, never the files."""
    reasons: list[Reason] = []
    arts = {p: cat.artifact(e["artifact"]) for p, e in new.items()}
    parsed = {
        e["contract"]: contracts.parse(body_of(cat, e["contract"]))
        for e in [*new.values(), *old.values()]
    }
    authored = {part["product"]: part for part in parts}

    # 1. The author's starting point is still current: no silent overwrite of someone else's edit.
    # 2. Squads change only what they own.
    for product, part in authored.items():
        live = old.get(product)
        if outdated(cat, part, live):
            reasons.append(Reason("base", product, changed_by(cat, product, part)))
        elif live and product in new and not whole(part, live):
            # The half this author did not touch must still be the live one; if not, rebuild on top of it.
            if (
                not part["sql"] and version(cat, new[product]) != version(cat, live)
            ) or (
                not part["contract"] and new[product]["contract"] != live["contract"]
            ):
                reasons.append(
                    Reason("drift", product, "its other half was changed meanwhile")
                )
        owner = (
            live["owner"] if live else new[product]["owner"] if product in new else None
        )
        if (
            owner and part["squad"] != owner
        ):  # no owner: it is gone, and the first rule has said so
            reasons.append(
                Reason("owner", product, f"belongs to {owner}, not {part['squad']}")
            )

    for product, entry in new.items():
        # 3. Consistent: built from exactly the files that are in this same release, none of them known to be damaged.
        if arts[product]["damaged"] and entry != old.get(product):
            reasons.append(Reason("closure", product, "its file was damaged meanwhile"))
        for source, used in json.loads(arts[product]["inputs"]).items():
            live = new.get(source, {}).get("artifact")
            if live != used and "closure" not in skip:
                reasons.append(
                    Reason(
                        "closure",
                        product,
                        f"built from {source} {used}, release has {live}",
                    )
                )
        # 4. Proven: the contract in this release passed on exactly the files in this release.
        needed = {
            r: new.get(r, {}).get("artifact")
            for r in contracts.reads(parsed[entry["contract"]])
        }
        verdict = cat.one(
            "select passed from verdict where contract_id=? and reads=?",
            entry["contract"],
            key(needed),
        )
        trusted = cat.one(
            "select admitted from contract where id=?", entry["contract"]
        )["admitted"]
        if not (verdict and verdict["passed"] and trusted) and "proof" not in skip:
            reasons.append(
                Reason(
                    "proof",
                    product,
                    "contract has not passed on this exact combination",
                )
            )
        # 5. Nothing outside this change was altered while we rebuilt it.
        if product not in authored and product not in old:
            reasons.append(
                Reason("drift", product, "was retired by its owner meanwhile")
            )
        elif product not in authored:
            if (
                version(cat, old[product]) != version(cat, entry)
                or old[product]["contract"] != entry["contract"]
            ):
                reasons.append(
                    Reason("drift", product, "was changed by another squad meanwhile")
                )

    # 6. A contract that replaces another has been tried on every mistake the old one is known to have caught.
    for product, entry in new.items():
        if entry["contract"] != old.get(product, {}).get("contract"):
            tried = json.loads(
                cat.one("select replayed from contract where id=?", entry["contract"])[
                    "replayed"
                ]
            )
            if any(
                str(m["id"]) not in tried
                for m in past_mistakes(cat, product, entry["contract"])
            ):
                reasons.append(
                    Reason(
                        "proof",
                        product,
                        "a mistake was caught after this contract was tested",
                    )
                )

    # 7. Changes of meaning carry the approvals they need, each bound to the exact text approved and not yet spent.
    reasons += [
        Reason("approval", subject, who)
        for subject, who in approvals_needed(cat, old, new)
        if not approved(cat, subject, who)
    ]
    return reasons


def approvals_needed(cat, old: dict, new: dict) -> list[tuple[str, str]]:
    """SQL-only edits need none: the contract already pins every value. Changing a contract is what needs people."""
    needed = []
    arts = {p: cat.artifact(e["artifact"]) for p, e in new.items()}
    parsed = {
        e["contract"]: contracts.parse(body_of(cat, e["contract"]))
        for e in [*new.values(), *old.values()]
    }
    for product, entry in new.items():
        before = old.get(product)
        if before is None or before["contract"] != entry["contract"]:
            tried = json.loads(
                cat.one("select replayed from contract where id=?", entry["contract"])[
                    "replayed"
                ]
            )
            for m in past_mistakes(cat, product, entry["contract"]):
                caught, mistake = (
                    tried.get(str(m["id"]), True),
                    f"mistake:{product}:{text_id(m['sql'])}",
                )
                if (
                    caught is False
                ):  # it would accept a draft that was once rejected. That may be the point; a human says so
                    needed.append((mistake, "steward"))
                elif caught is None and not approved(
                    cat, mistake, "steward"
                ):  # could not be tried; asked for this step only
                    needed.append(
                        (
                            f"untested:{product}:{text_id(m['sql'])}:{entry['contract']}",
                            "steward",
                        )
                    )
        if before is None:
            needed.append((f"contract:{product}:new->{entry['contract']}", "steward"))
        elif before["contract"] != entry["contract"]:
            if not contracts.only_adds_checks(
                parsed[before["contract"]], parsed[entry["contract"]]
            ):
                subject = (
                    f"contract:{product}:{before['contract']}->{entry['contract']}"
                )
                affected = {
                    new[d]["owner"]
                    for d in downstream(
                        product, {p: inputs(a) for p, a in arts.items()}
                    )
                }
                # The proposing squad never counts as its own approver; a human steward always has to agree.
                needed += [
                    (subject, who)
                    for who in ["steward", *sorted(affected - {before["owner"]})]
                ]
        if before and product.startswith("raw."):
            if (
                before["artifact"] != entry["artifact"]
                and (n := keys_lost(cat, before["artifact"], arts[product])) != 0
            ):
                step = f"{cat.artifact(before['artifact'])['sha256'][:12]}->{arts[product]['sha256'][:12]}"
                needed.append(
                    (
                        f"loss:{product}:{'unknown' if n is None else n}:{step}",
                        "steward",
                    )
                )
    needed += [
        (f"retire:{p}:{old[p]['contract']}", "steward") for p in old if p not in new
    ]
    return needed


def keys_lost(cat, old: str, new) -> int | None:
    """How many keys disappear from a raw table. Counting rows would miss a loss that new rows make up for."""
    if cat.artifact(old)["fingerprint"] == new["fingerprint"]:
        return 0
    row = cat.one("select keys from loss where old=? and new=?", old, new["id"])
    return (
        row["keys"] if row else None
    )  # not measurable, for example because the old file is gone


def changed_by(cat, product: str, part) -> str:
    """Who published after the author looked? Named, because it may be the author's own previous edit."""
    newer, gone, trailing = None, None, True
    for r in cat.all("select id, squad, items from release order by id desc"):
        seen = json.loads(r["items"]).get(product)
        trailing = trailing and seen is None
        gone = r if trailing else gone
        if (seen is None and part["base_contract"] is None) or (
            seen
            and (version(cat, seen), seen["contract"])
            == (part["base_sql"], part["base_contract"])
        ):
            break
        newer = r
    if gone and part["base_contract"]:
        return f"release {gone['id']} by {gone['squad']} retired it after this draft was started"
    return (
        f"release {newer['id']} by {newer['squad']} changed it after this draft was started"
        if newer
        else "it has changed"
    )


def key(reads: dict) -> str:
    """What a verdict is about: these files, looked at by this version of the checks. A corrected check has to look again
    at everything it has let through before."""
    return json.dumps({**reads, "checks": CHECKS}, sort_keys=True)


def inputs(artifact) -> set[str]:
    return set(json.loads(artifact["inputs"]))


def body_of(cat, cid: str) -> str:
    return cat.one("select body from contract where id=?", cid)["body"]


def downstream(product: str, deps: dict[str, set]) -> set[str]:
    found, frontier = set(), {product}
    while frontier:
        frontier = {p for p, d in deps.items() if d & frontier} - found
        found |= frontier
    return found


def commit(
    cat: Catalog,
    change_id: str,
    prepared: list,
    base: dict,
    planned: dict,
    skip=frozenset(),
) -> tuple[int | None, list[Reason]]:
    """One short transaction: overlay our work on whatever is live now, test the result, insert it or don't."""
    checkpoint("before_commit")
    with cat.write() as db:
        done = cat.one("select id from release where change_id=?", change_id)
        if done:
            return done["id"], []
        head, live = cat.head()
        ours = {p: e for p, e in planned.items() if base.get(p) != e}
        new = {
            p: e
            for p, e in {**live, **ours}.items()
            if not (p in base and p not in planned)
        }
        parts = parts_of(cat, change_id)
        if [tuple(p) for p in parts] != [tuple(p) for p in prepared]:
            return None, [
                Reason(
                    "drift",
                    change_id,
                    "another squad joined while it was being checked",
                )
            ]
        reasons = admissible(cat, parts, live, new, skip)
        if reasons:
            return None, reasons
        change = cat.one("select * from change where id=?", change_id)
        checkpoint("inside_commit_before_insert")
        rid = db.execute(
            "insert into release(parent, change_id, squad, reason, items, at) values (?,?,?,?,?,?)",
            (
                head,
                change_id,
                change["squad"],
                change["reason"],
                json.dumps(new, sort_keys=True),
                now(),
            ),
        ).lastrowid
        for subject, who in approvals_needed(cat, live, new):
            if not subject.startswith(
                "mistake:"
            ):  # a mistake is retired for good; everything else is one step, once
                db.execute(
                    "update approval set used_in=? where subject=? and approver=? and used_in is null",
                    (rid, subject, who),
                )
        db.execute("update change set status='published' where id=?", (change_id,))
        checkpoint("inside_commit_after_insert")
    checkpoint("after_commit")
    return rid, []


# --- doing the work ------------------------------------------------------------------------------------------


class Rejected(Exception):
    def __init__(self, failures: list, status: str = "rejected", needs=()):
        self.outcome = Outcome(
            status,
            failures=failures,
            needs=list(needs),
            detail="; ".join(
                f"{f['product']}: {f['check']} - {f['sample']}" for f in failures
            ),
        )


def failure(product, owner, check, sample, violations=1, data=False) -> dict:
    return {
        "product": product,
        "owner": owner,
        "check": check,
        "violations": violations,
        "sample": str(sample)[:500],
        "data": data,
    }


def publish(
    cat: Catalog, change_id: str, skip=frozenset(), max_tries: int = MAX_TRIES
) -> Outcome:
    """Run one change through the gate. Safe to call again with the same change_id after any crash."""
    outcome = attempt(cat, change_id, skip, max_tries)
    outcome.change = change_id
    outcome.squad = (
        cat.one("select squad from change where id=?", change_id) or {"squad": None}
    )["squad"]
    return outcome


def attempt(cat: Catalog, change_id: str, skip, max_tries: int) -> Outcome:
    change, raced = cat.one("select * from change where id=?", change_id), []
    if not change:
        return Outcome("rejected", detail=f"there is no change {change_id}")
    for n in range(max_tries):
        done = cat.one("select id from release where change_id=?", change_id)
        if done:
            return Outcome("published", done["id"], "already published")
        parts = parts_of(cat, change_id)
        if (
            not parts and change["squad"] != "steward"
        ):  # only a repair has nothing to say beyond "rebuild"
            return Outcome("rejected", detail=f"change {change_id} contains nothing")
        head, base = cat.head()
        if stale := out_of_date(
            cat, parts, base
        ):  # known already, so do not spend a build on it
            return conflict(head, parts, stale)
        try:
            planned = prepare(cat, parts, base)
            if planned == base:
                return Outcome("unchanged", head, "this is what is already live")
            rid, reasons = commit(cat, change_id, parts, base, planned, skip)
        except Rejected as r:
            record_rejection(cat, change_id, parts, r.outcome)
            return r.outcome
        except store.Damaged as d:
            cat.run("update artifact set damaged=1 where id=?", d.artifact_id)
            if d.artifact_id in {e["artifact"] for e in base.values()}:
                return Outcome(
                    "damaged",
                    detail=f"{d}. Refusing to build on it; run repair.",
                    needs=[d.product],
                )
            continue  # only a cached file nobody reads: ignore it and rebuild
        if rid:
            return Outcome("published", rid)
        kinds = {r.kind for r in reasons}
        text = "; ".join(f"{r.product}: {r.detail}" for r in reasons)
        if "owner" in kinds:
            return Outcome("rejected", detail=text)
        if "base" in kinds:
            return conflict(
                cat.head()[0], parts, [r for r in reasons if r.kind == "base"]
            )
        if refused := [
            f"{r.detail} refused {r.product}"
            for r in reasons
            if r.kind == "approval" and approved(cat, r.product, r.detail, granted=0)
        ]:
            return Outcome("rejected", detail="; ".join(refused))
        if kinds == {"approval"}:
            return Outcome(
                "needs_approval",
                detail=text,
                needs=[(r.product, r.detail) for r in reasons],
            )
        raced.append(
            text
        )  # the world moved: go round again, rebuilding only what went stale
        time.sleep(random.uniform(0, 0.05 * (n + 1)))
    return Outcome(
        "lost_race",
        detail=f"gave up after {max_tries} tries; last: {raced[-1] if raced else 'damage'}",
    )


def conflict(head: int, parts, reasons: list[Reason]) -> Outcome:
    squads = {p["product"]: p["squad"] for p in parts}
    return Outcome(
        "conflict",
        head,
        "; ".join(f"{r.product}: {r.detail}" for r in reasons),
        needs=[(r.product, squads[r.product]) for r in reasons],
    )


def out_of_date(cat, parts, base: dict) -> list[Reason]:
    """The first rule, asked early. Not for someone else's product, nor for a change that says what is live anyway."""

    def same(part) -> bool:
        live = base.get(part["product"])
        return (
            bool(live)
            and not part["retire"]
            and (not part["sql"] or text_id(part["sql"]) == version(cat, live))
            and (
                not part["contract"]
                or contracts.contract_id(part["contract"]) == live["contract"]
            )
            and (not part["artifact"] or part["artifact"] == live["artifact"])
        )

    if any(
        p["product"] in base and base[p["product"]]["owner"] != p["squad"]
        for p in parts
    ) or all(same(p) for p in parts):
        return []
    return [
        Reason("base", p["product"], changed_by(cat, p["product"], p))
        for p in parts
        if outdated(cat, p, base.get(p["product"]))
    ]


def prepare(cat, parts, base: dict) -> dict:
    """Plan, build and verify against `base`. Returns the release we would like: {product: entry}."""
    planned, sqls, fresh = dict(base), {}, set()
    for product, entry in base.items():
        artifact = cat.artifact(entry["artifact"])
        sqls[product] = artifact["sql"]
        if artifact["damaged"] and not recovered(cat, artifact):
            fresh.add(product)

    for part in parts:
        product, squad = part["product"], part["squad"]
        owner = base[product]["owner"] if product in base else squad
        if owner != squad:
            raise Rejected(
                [
                    failure(
                        product,
                        owner,
                        "ownership",
                        f"{product} belongs to {owner}, not {squad}",
                    )
                ]
            )
        if part["retire"]:
            if product not in base:
                raise Rejected([failure(product, owner, "retire", "is not published")])
            planned.pop(product, None)
            sqls.pop(product, None)
            continue
        entry = dict(
            planned.get(product, {"owner": squad, "artifact": None, "contract": None})
        )
        if part["contract"]:
            try:
                parsed = contracts.parse(part["contract"])
            except ContractError as e:
                raise Rejected([failure(product, owner, "contract", e)]) from None
            if parsed["product"] != product or (
                product not in base and parsed["owner"] != squad
            ):
                raise Rejected(
                    [
                        failure(
                            product, owner, "contract", "names another product or owner"
                        )
                    ]
                )
            entry["contract"], entry["owner"] = (
                contracts.contract_id(part["contract"]),
                parsed["owner"],
            )
            cat.run(
                "insert or ignore into contract(id, product, body, at) values (?,?,?,?)",
                entry["contract"],
                product,
                part["contract"],
                now(),
            )
        if entry["contract"] is None:
            raise Rejected(
                [failure(product, owner, "contract", "a new product needs a contract")]
            )
        if product.startswith("raw."):
            if part["sql"]:
                raise Rejected(
                    [
                        failure(
                            product,
                            owner,
                            "sql",
                            "raw tables come from ingest, not from SQL",
                        )
                    ]
                )
            if part["artifact"]:
                if not recovered(cat, cat.artifact(part["artifact"])):
                    raise Rejected(
                        [
                            failure(
                                product,
                                owner,
                                "file",
                                f"the stored file {part['artifact']}.parquet is missing or altered",
                            )
                        ]
                    )
                entry["artifact"] = part["artifact"]
                fresh.discard(product)
            if entry["artifact"] is None:
                raise Rejected(
                    [
                        failure(
                            product, owner, "file", "a new raw table comes from ingest"
                        )
                    ]
                )
        elif part["sql"]:
            sqls[product] = part["sql"]
            fresh.add(product)
        elif product not in base:
            raise Rejected([failure(product, owner, "sql", "a new product needs SQL")])
        planned[product] = entry

    if broken := sorted(p for p in fresh if p.startswith("raw.")):
        raise store.Damaged(
            broken[0], base[broken[0]]["artifact"], "is damaged; re-ingest the source"
        )

    deps = {}
    for product in planned:
        try:
            deps[product] = (
                repeatable_refs(sqls[product]) if sqls.get(product) else set()
            )
        except SqlError as e:
            raise Rejected(
                [failure(product, planned[product]["owner"], "sql", e)]
            ) from None
    wanted = {(p, d) for p, ds in deps.items() for d in ds if d not in planned}
    for p, e in planned.items():
        wanted |= {
            (p, r)
            for r in contracts.reads(contracts.parse(body_of(cat, e["contract"])))
            if r not in planned
        }
    if wanted:
        raise Rejected(
            [
                failure(
                    p, planned[p]["owner"], "missing_input", f"{d} is not published"
                )
                for p, d in sorted(wanted)
            ],
            status="waiting",
            needs=sorted({d for _, d in wanted}),
        )

    checkpoint("planned")
    # Judge new raw data first: a bad delivery should be blamed on itself, not on whatever it breaks downstream.
    verify_all(cat, planned, deps, [p for p in planned if p.startswith("raw.")])
    for product in planned:
        if (
            product.startswith("raw.")
            and product in base
            and planned[product]["artifact"] != base[product]["artifact"]
        ):
            measure_loss(cat, planned[product], base[product])
    for level in levels(deps, planned):
        todo = []
        for product in level:
            if product.startswith("raw."):
                continue
            used = {d: planned[d]["artifact"] for d in sorted(deps[product])}
            current = (
                cat.artifact(planned[product]["artifact"])
                if planned[product]["artifact"]
                else None
            )
            if product in fresh or json.loads(current["inputs"]) != used:
                todo.append((product, sqls[product], used))
        for product, artifact_id in build_all(cat, planned, todo):
            planned[product] = {**planned[product], "artifact": artifact_id}
    checkpoint("built")
    verify_all(cat, planned, deps, list(planned))
    # Known verdicts and files from earlier builds were not opened above, so look at everything that would go live.
    store.verify(
        cat,
        [
            cat.artifact(e["artifact"])
            for p, e in planned.items()
            if e["artifact"] != base.get(p, {}).get("artifact")
        ],
    )
    checkpoint("verified")
    return planned


def measure_loss(cat, new: dict, old: dict) -> None:
    before, after = cat.artifact(old["artifact"]), cat.artifact(new["artifact"])
    if keys_lost(cat, before["id"], after) is not None:
        return
    try:
        store.verify(cat, [before])
        grain = contracts.parse(body_of(cat, new["contract"]))["grain"]
        n = run_job(
            {
                "op": "lost",
                "old": str(cat.path(before)),
                "new": str(cat.path(after)),
                "grain": grain,
            }
        )["keys"]
    except (store.Damaged, JobFailed):
        return  # unknown, so a human will be asked
    cat.run(
        "insert or replace into loss(old, new, keys) values (?,?,?)",
        before["id"],
        after["id"],
        n,
    )


def recovered(cat, artifact) -> bool:
    """A file marked as damaged may be whole again, for example because someone put it back."""
    try:
        store.verify(cat, [artifact])
    except store.Damaged:
        return False
    if artifact["damaged"]:
        cat.run("update artifact set damaged=0 where id=?", artifact["id"])
    return True


def levels(deps: dict, planned: dict) -> list[list[str]]:
    """Topological order in layers; products in one layer can build at the same time."""
    done, out = set(), []
    while len(done) < len(deps):
        layer = sorted(p for p, d in deps.items() if p not in done and d <= done)
        if not layer:
            stuck = sorted(set(deps) - done)
            raise Rejected(
                [
                    failure(
                        p,
                        planned[p]["owner"],
                        "cycle",
                        f"circular dependency among {stuck}",
                    )
                    for p in stuck
                ]
            )
        out.append(layer)
        done |= set(layer)
    return out


def build_all(cat, planned: dict, todo: list) -> list[tuple[str, str]]:
    """Build each product into a new file, or reuse an undamaged file made by the same SQL from the same inputs."""
    import duckdb

    results, jobs = [], []
    for product, sql, used in todo:
        recipe = hashlib.sha256(
            json.dumps([product, text_id(sql), used, duckdb.__version__]).encode()
        ).hexdigest()
        cached = cat.one(
            "select * from artifact where recipe=? and damaged=0 order by at limit 1",
            recipe,
        )
        if cached:
            store.verify(cat, [cached])
            results.append((product, cached["id"]))
        else:
            jobs.append(
                (
                    product,
                    sql,
                    used,
                    recipe,
                    [dict(cat.artifact(a)) for a in used.values()],
                )
            )

    def work(job):
        product, sql, used, recipe, sources = job
        artifact_id = uuid.uuid4().hex
        out = cat.store / f"{artifact_id}.parquet"
        store.verify(cat, sources)
        try:
            built = run_job(
                {
                    "op": "build",
                    "sql": sql,
                    "out": str(out),
                    "inputs": {s["product"]: str(cat.path(s)) for s in sources},
                }
            )
        except JobFailed as e:
            out.unlink(missing_ok=True)
            return failure(
                product,
                planned[product]["owner"],
                "build" if e.kind == "error" else e.kind,
                e,
            )
        store.verify(cat, sources)  # still the same bytes after we read them
        return (
            artifact_id,
            product,
            sql,
            recipe,
            json.dumps(used, sort_keys=True),
            out.name,
            store.seal(out),
            built["rows"],
            now(),
        )

    with ThreadPoolExecutor(PARALLEL_JOBS) as pool:
        rows = list(pool.map(work, jobs))
    checkpoint("files_written")
    if failed := [r for r in rows if isinstance(r, dict)]:
        raise Rejected(failed)
    for row in rows:
        # One row holds the artifact and its inputs, so an artifact can never exist without its lineage.
        cat.run(
            "insert into artifact(id, product, sql, recipe, inputs, path, sha256, rows, at) values (?,?,?,?,?,?,?,?,?)",
            *row,
        )
        results.append((row[1], row[0]))
    return results


def verify_all(cat, planned: dict, deps: dict, products: list[str]) -> None:
    """Get a verdict for these products' contracts on exactly the files in the planned release; reuse known ones."""
    jobs = []
    for product in products:
        entry = planned[product]
        parsed = contracts.parse(body_of(cat, entry["contract"]))
        reads = {r: planned[r]["artifact"] for r in contracts.reads(parsed)}
        known = cat.one(
            "select * from verdict where contract_id=? and reads=?",
            entry["contract"],
            key(reads),
        )
        admitted, replayed = cat.one(
            "select admitted, replayed from contract where id=?", entry["contract"]
        )
        replayed, live = json.loads(replayed), cat.head()[1].get(product, {}).get(
            "contract"
        )
        untried = (
            [
                m
                for m in past_mistakes(cat, product, entry["contract"])
                if str(m["id"]) not in replayed
            ]
            if entry["contract"] != live
            else []
        )
        if known and known["passed"] and admitted and not untried:
            continue
        jobs.append(
            {
                "product": product,
                "entry": entry,
                "parsed": parsed,
                "reads": reads,
                "admit": not admitted,
                "files": [dict(cat.artifact(a)) for a in reads.values()],
                "mutants": [mutant(cat, planned, m) for m in untried],
                "replayed": replayed,
            }
        )

    with ThreadPoolExecutor(PARALLEL_JOBS) as pool:
        results = list(pool.map(lambda j: check_one(cat, j), jobs))

    failures = []
    for job, result in zip(jobs, results):
        product, cid, owner = (
            job["product"],
            job["entry"]["contract"],
            job["entry"]["owner"],
        )
        ok = passed(result["checks"])
        cat.run(
            "insert or replace into verdict(contract_id, reads, passed, evidence, at) values (?,?,?,?,?)",
            cid,
            key(job["reads"]),
            int(ok),
            json.dumps(result),
            now(),
        )
        if not ok:
            bad = first_failure(result["checks"])
            failures.append(
                failure(
                    product,
                    owner,
                    bad["name"],
                    bad["sample"] or "nothing was compared",
                    bad["violations"],
                    data=True,
                )
            )
            continue
        if job["admit"]:
            if missed := result.get("faults", {}).get("survived"):
                failures.append(
                    failure(
                        product,
                        owner,
                        "contract_too_weak",
                        "contract does not notice: " + ", ".join(missed),
                        len(missed),
                    )
                )
                continue
            cat.run(
                "update contract set admitted=? where id=?",
                json.dumps(result.get("faults", {})),
                cid,
            )
        if job["mutants"]:
            cat.run(
                "update contract set replayed=? where id=?",
                json.dumps({**job["replayed"], **result["replayed"]}),
                cid,
            )
    if failures:
        raise Rejected(failures)


def check_one(cat, job: dict) -> dict:
    """Runs in a thread; touches files and worker processes, never the catalog."""
    store.verify(cat, job["files"])
    parsed = job["parsed"]
    files = {a["product"]: str(cat.path(a)) for a in job["files"]}
    try:
        result = run_job(
            {
                "op": "verify",
                "contract": parsed,
                "inputs": files,
                "faults": job["admit"] and parsed["kind"] == "model",
            }
        )
    except JobFailed as e:
        name = "verify_error" if e.kind == "error" else e.kind
        result = {
            "checks": [{"name": name, "violations": 1, "compared": 0, "sample": str(e)}]
        }
    if passed(result["checks"]):
        result["replayed"] = {
            m["id"]: caught_again(cat, m, parsed, files) for m in job["mutants"]
        }
    store.verify(cat, job["files"])
    return result


def mutant(cat, planned: dict, mistake) -> dict:
    """An old rejected draft, with today's version of what it reads. None if its inputs no longer exist."""
    names = refs(mistake["sql"])
    known = all(n in planned and planned[n]["artifact"] for n in names)
    return {
        "id": mistake["id"],
        "sql": mistake["sql"],
        "check": mistake["check_name"],
        "inputs": (
            {n: str(cat.path(cat.artifact(planned[n]["artifact"]))) for n in names}
            if known
            else None
        ),
    }


def caught_again(cat, m: dict, parsed: dict, files: dict) -> bool | None:
    """Does this contract still reject the old mistake? None = cannot tell, because the draft no longer runs or fits."""
    if m["inputs"] is None:
        return None
    out = (
        cat.store / f"{uuid.uuid4().hex}.parquet"
    )  # named like any other build, so SQL cannot tell it is a replay
    try:
        try:
            run_job(
                {"op": "build", "sql": m["sql"], "out": str(out), "inputs": m["inputs"]}
            )
        except JobFailed:
            return None
        try:
            again = run_job(
                {
                    "op": "verify",
                    "contract": parsed,
                    "inputs": {**files, parsed["product"]: str(out)},
                }
            )
        except JobFailed as e:
            return (
                True if e.kind == "error" else None
            )  # a check that stops on the bad data rejects it too
        failed = first_failure(again["checks"])
        if failed and failed["name"] == "schema" and m["check"] != "schema":
            return None  # the columns have changed, so the values that were wrong were never looked at
        return failed is not None
    finally:
        out.unlink(missing_ok=True)


def past_mistakes(cat, product: str, contract: str) -> list:
    """Drafts that ran, failed a data check, and were judged by another contract that was live at some time."""
    live, published = (
        set(),
        {},
    )  # published: when this exact pair was last part of a release
    for r in cat.all("select at, items from release order by id"):
        if entry := json.loads(r["items"]).get(product):
            live.add(entry["contract"])
            published[version(cat, entry), entry["contract"]] = r["at"]
    rows = cat.all(
        "select id, check_name, sql, contract_id, at from attempt where product=? and sql is not null and "
        "check_name not in ('sql','build','contract','missing_input','cycle','ownership','retire','file',"
        "'contract_too_weak','verify_error','timeout','worker_died') order by id",
        product,
    )
    first, last = {}, {}
    for r in rows:
        pair = text_id(r["sql"]), r["contract_id"]
        first.setdefault(pair, r)
        last[pair] = r["at"]
    # Rejected at first, for example because a partner had not joined yet, but published later: not a mistake.
    # The other way round it is one: it was right once, and then the data showed that it is not.
    return [
        r
        for pair, r in first.items()
        if r["contract_id"] in live
        and r["contract_id"] != contract
        and published.get(pair, "") <= last[pair]
    ]


def record_rejection(cat, change_id, parts, outcome: Outcome) -> None:
    if outcome.status != "rejected":
        return
    authored = {p["product"]: p for p in parts}
    live = cat.head()[1]
    for f in outcome.failures:
        part = authored.get(f["product"])
        cid = None
        if part:
            cid = (
                contracts.contract_id(part["contract"])
                if part["contract"]
                else live.get(f["product"], {}).get("contract")
            )
        cat.run(
            "insert into attempt(change_id, squad, product, sql, contract_id, check_name, detail, at) "
            "values (?,?,?,?,?,?,?,?)",
            change_id,
            part["squad"] if part else f["owner"],
            f["product"],
            part["sql"] if part else None,
            cid,
            f["check"],
            f["sample"],
            now(),
        )
