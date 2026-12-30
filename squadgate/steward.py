"""What a human steward does from the command line: approve, refuse, roll back, repair."""

from pathlib import Path

from . import gate, ingest
from .catalog import Catalog


def approve(cat: Catalog, subject: str, approver: str = "steward") -> None:
    check(cat, subject, approver)
    if too_late(
        cat, subject
    ):  # nothing would use up this yes, so it would silently wave through a later change
        answer(cat, subject, approver)
        raise ValueError(
            f"{subject} is already live in release {cat.head()[0]}; there is nothing left to approve"
        )
    if outlived(cat, subject):
        answer(cat, subject, approver)
        raise ValueError(
            f"{subject} starts from a version that is no longer live. Propose the change again on top of what is live now"
        )
    gate.approve(cat, subject, approver)
    answer(cat, subject, approver)


def refuse(cat: Catalog, subject: str, approver: str = "steward") -> None:
    """Answer with no. The change is then rejected, and a squad that asked stops waiting and parks its task."""
    check(cat, subject, approver)
    if too_late(cat, subject):
        raise ValueError(
            f"{subject} is already live in release {cat.head()[0]}; use rollback, or propose the version you want"
        )
    gate.refuse(cat, subject, approver)
    answer(cat, subject, approver)


def check(cat: Catalog, subject: str, approver: str) -> None:
    """A typing mistake must not look like a decision."""
    live = cat.head()[1]
    joining = cat.all(
        "select distinct p.squad from change_part p join change c on c.id=p.change_id where c.status='open'"
    )
    voices = {
        "steward",
        *(e["owner"] for e in live.values()),
        *(r["squad"] for r in joining),
    }
    if approver not in voices:
        raise ValueError(
            f"{approver!r} cannot approve anything; use one of {', '.join(sorted(voices))}"
        )
    kind, product, rest = (subject.split(":", 2) + ["", ""])[:3]

    def contract(cid: str) -> bool:
        return bool(
            cat.one("select 1 from contract where id=? and product=?", cid, product)
        )

    def draft(tid: str) -> bool:
        return any(
            gate.text_id(r["sql"]) == tid
            for r in cat.all("select sql from attempt where product=?", product)
        )

    before, _, after = rest.partition("->")
    if kind == "contract":
        known = (before == "new" or contract(before)) and contract(after)
    elif kind == "retire":
        known = contract(rest)
    elif kind == "mistake":
        known = draft(rest)
    elif kind == "untested":
        known = draft(before.partition(":")[0]) and contract(before.partition(":")[2])
    elif kind == "loss":
        keys, _, old = before.partition(":")
        known = any(
            keys == ("unknown" if r["keys"] is None else str(r["keys"]))
            for r in cat.all(
                "select l.keys from artifact a join artifact b on b.product=a.product left join loss l on l.old=a.id and "
                "l.new=b.id where a.product=? and substr(a.sha256,1,12)=? and substr(b.sha256,1,12)=?",
                product,
                old,
                after,
            )
        )
    else:
        known = False
    if not known:
        raise ValueError(
            f"nothing in this warehouse asks for {subject!r}; copy the line the gate printed"
        )


def too_late(cat: Catalog, subject: str) -> bool:
    kind, product, rest = subject.split(":", 2)
    live, after = cat.head()[1].get(product), rest.partition("->")[2]
    if kind == "retire":
        return live is None
    if not live or kind not in ("contract", "loss"):
        return False
    return after == (
        live["contract"]
        if kind == "contract"
        else cat.artifact(live["artifact"])["sha256"][:12]
    )


def outlived(cat: Catalog, subject: str) -> bool:
    """Is what this step starts from no longer live? Then its change ends in a conflict, whatever a person says."""
    kind, product, rest = subject.split(":", 2)
    live, before = cat.head()[1].get(product), rest.partition("->")[0]
    if kind == "contract":
        return before != (live["contract"] if live else "new")
    if kind == "retire":
        return not live or live["contract"] != rest
    return kind == "loss" and (
        not live
        or cat.artifact(live["artifact"])["sha256"][:12] != before.partition(":")[2]
    )


def answer(cat: Catalog, subject: str, approver: str) -> None:
    cat.run(
        "update message set done=1 where recipient=? and kind='approval' and json_extract(body,'$.subject')=?",
        approver,
        subject,
    )


def rollback(cat: Catalog, squad: str, product: str, release: int) -> gate.Outcome:
    """Publish what a product was in an older release. History only ever moves forward."""
    was, live = cat.release(release).get(product), cat.head()[1].get(product)
    if not was:
        raise KeyError(f"release {release} has no {product}")
    raw = product.startswith("raw.")
    change = gate.propose(
        cat,
        squad,
        product,
        reason=f"roll {product} back to release {release}",
        sql=None if raw else cat.artifact(was["artifact"])["sql"],
        artifact=was["artifact"] if raw else None,
        contract=(
            None
            if live and live["contract"] == was["contract"]
            else gate.body_of(cat, was["contract"])
        ),
    )
    return gate.publish(cat, change)


def repair(cat: Catalog, source: Path | None = None) -> tuple[list[str], gate.Outcome]:
    """Find damaged files in the live release and publish a new release built without them."""
    damaged = []
    for product, entry in cat.head()[1].items():
        if not gate.recovered(cat, cat.artifact(entry["artifact"])):
            damaged.append(product)
            cat.run("update artifact set damaged=1 where id=?", entry["artifact"])
    if raw := [p for p in damaged if p.startswith("raw.")]:
        return damaged, ingest.restore(cat, raw, source)
    if not damaged:
        return [], gate.Outcome("unchanged", cat.head()[0], "nothing is damaged")
    return damaged, gate.publish(
        cat, gate.submit(cat, "steward", f"repair {', '.join(damaged)}", [])
    )
