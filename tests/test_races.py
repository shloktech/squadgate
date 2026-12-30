"""Forced interleavings. A hook runs the rival's change at the worst possible moment."""

import json

import pytest
from conftest import sql_of

from squadgate import config, contracts, gate
from squadgate.audit import audit

SM, RM, OL, CV = (
    sql_of(p)
    for p in ("supplier_margin", "revenue_monthly", "order_lines", "customer_value")
)


def just_before_commit(action):
    def hook():
        config.HOOKS.clear()
        action()

    config.HOOKS["before_commit"] = hook


def test_two_edits_from_one_base_one_conflicts(lab):
    a, b = lab.draft("supplier_margin", "-- a\n" + SM), lab.draft(
        "supplier_margin", "-- b\n" + SM
    )
    assert gate.publish(lab.cat, b).ok
    assert (
        gate.publish(lab.cat, a).status == "conflict"
    )  # a starts publishing only after b is live
    assert lab.sql("supplier_margin").startswith("-- b")


def test_stale_base_is_caught_even_if_the_draft_is_submitted_late(lab):
    seen = lab.head
    assert lab.publish("supplier_margin", "-- b\n" + SM).ok
    out = lab.publish("supplier_margin", "-- a\n" + SM, base_release=seen)
    assert out.status == "conflict"


def test_conflict_during_the_build(lab):
    a, b = lab.draft("supplier_margin", "-- a\n" + SM), lab.draft(
        "supplier_margin", "-- b\n" + SM
    )
    just_before_commit(lambda: gate.publish(lab.cat, b))
    assert gate.publish(lab.cat, a).status == "conflict"


@pytest.mark.parametrize(
    "first,second",
    [("order_lines", "revenue_monthly"), ("revenue_monthly", "order_lines")],
)
def test_shared_model_against_dependent_keeps_both(lab, first, second):
    text = {"order_lines": "-- new\n" + OL, "revenue_monthly": "-- new\n" + RM}
    late, early = lab.draft(first, text[first]), lab.draft(second, text[second])
    just_before_commit(lambda: gate.publish(lab.cat, early))
    assert gate.publish(lab.cat, late).ok
    assert lab.sql("order_lines").startswith("-- new") and lab.sql(
        "revenue_monthly"
    ).startswith("-- new")
    lab.sound()


def test_new_consumer_appearing_mid_build_is_rebuilt(lab):
    body = (
        contracts.load("suppliers")
        .replace('product = "suppliers"', 'product = "supplier_copy"')
        .replace('"core"', '"supply"')
    )
    gate.approve(
        lab.cat, f"contract:supplier_copy:new->{contracts.contract_id(body)}", "steward"
    )
    consumer = gate.propose(
        lab.cat, "supply", "supplier_copy", sql="select * from suppliers", contract=body
    )
    change = lab.draft("suppliers", "-- new\n" + sql_of("suppliers"))
    just_before_commit(lambda: gate.publish(lab.cat, consumer))
    assert gate.publish(lab.cat, change).ok
    built_from = json.loads(
        lab.cat.artifact(lab.items["supplier_copy"]["artifact"])["inputs"]
    )
    assert built_from == {"suppliers": lab.items["suppliers"]["artifact"]}
    lab.sound()


def test_product_retired_mid_build_is_not_resurrected(lab):
    gone = lab.draft("supplier_margin", retire=True)
    lab.approve_all(gate.publish(lab.cat, gone))
    change = lab.draft("suppliers", "-- new\n" + sql_of("suppliers"))
    just_before_commit(lambda: gate.publish(lab.cat, gone))
    assert gate.publish(lab.cat, change).ok
    assert "supplier_margin" not in lab.items


def test_retiring_something_still_in_use_is_refused(lab):
    out = lab.publish("customers", retire=True)
    assert not out.ok and "customers" in lab.items


def test_contract_edit_and_sql_edit_merge(lab):
    """One author changed only the contract, another only the SQL. Neither edit may vanish."""
    body = (
        lab.contract("supplier_margin")
        + '\n[[checks]]\nname = "m"\nwhy = "w"\nsql = "select count(*), 0 from supplier_margin"\n'
    )
    contract_only, sql_only = lab.draft("supplier_margin", contract=body), lab.draft(
        "supplier_margin", "-- s\n" + SM
    )
    just_before_commit(lambda: gate.publish(lab.cat, sql_only))
    assert gate.publish(lab.cat, contract_only).ok
    assert lab.sql("supplier_margin").startswith(
        "-- s"
    ) and 'name = "m"' in lab.contract("supplier_margin")


def test_each_passed_alone_but_not_together(lab):
    """Write skew: a stricter contract and new data, each fine against the other's old version."""
    strict = lab.contract("supplier_margin") + (
        '\n[[checks]]\nname = "ten"\nwhy = "exactly the suppliers we know"\n'
        'sql = "select count(*), abs(count(*) - 100) from suppliers"\n'
    )
    from squadgate import ingest
    from test_sources import NEW_SUPPLIER, edited

    change = lab.draft("supplier_margin", contract=strict)
    with edited(lab, NEW_SUPPLIER) as incoming:
        just_before_commit(lambda: ingest.ingest(lab.cat, incoming))
        out = gate.publish(lab.cat, change)
    assert out.status == "rejected" and out.failures[0]["check"] == "ten"


def test_lost_acknowledgement(lab):
    """A commits, dies before hearing back; B builds on top; A retries. B's work must survive."""
    a = lab.draft("supplier_margin", "-- a\n" + SM)
    first = gate.publish(lab.cat, a)
    assert lab.publish("supplier_margin", "-- b\n" + SM).ok
    again = gate.publish(lab.cat, a)
    assert (
        again.ok
        and again.release == first.release
        and lab.sql("supplier_margin").startswith("-- b")
    )


def test_failing_contract_of_one_squad_does_not_block_another(lab):
    bad = (
        lab.contract("revenue_monthly")
        + '\n[[checks]]\nname = "no"\nwhy = "never"\nsql = "select 1, 1"\n'
    )
    assert lab.publish("revenue_monthly", contract=bad).status == "rejected"
    assert lab.publish("supplier_margin", "-- x\n" + SM).ok


def test_unrepeatable_sql_cannot_mix_versions(lab):
    """Row order may differ between two builds. Lineage is by file, so dependents always match the file being served."""
    tie = "select * from (" + sql_of("customers") + "\n) order by nation"
    one, two = lab.draft("customers", tie), lab.draft(
        "suppliers", "-- x\n" + sql_of("suppliers")
    )
    just_before_commit(lambda: gate.publish(lab.cat, two))
    assert gate.publish(lab.cat, one).ok
    lab.sound(deep=False)


def test_a_change_that_keeps_losing_gives_up_politely(lab):
    n = [0]

    def rival():
        hook = config.HOOKS.pop("before_commit")
        n[0] += 1
        gate.publish(
            lab.cat, lab.draft("customers", f"-- {n[0]}\n" + sql_of("customers"))
        )
        config.HOOKS["before_commit"] = hook

    config.HOOKS["before_commit"] = rival
    out = gate.publish(
        lab.cat, lab.draft("customer_value", "-- slow\n" + CV), max_tries=3
    )
    assert out.status == "lost_race" and n[0] == 3
    config.HOOKS.clear()
    lab.sound(deep=False)


def test_with_the_rule_off_the_same_race_breaks(lab):
    """Negative control: if this stops failing, the race tests above have stopped proving anything."""
    late, early = lab.draft("revenue_monthly", "-- new\n" + RM), lab.draft(
        "order_lines", "-- new\n" + OL
    )
    just_before_commit(lambda: gate.publish(lab.cat, early))
    gate.publish(lab.cat, late, skip=frozenset({"closure", "proof", "drift"}))
    assert any("lineage" in p for p in audit(lab.root))


def test_history_cannot_fork(lab):
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        lab.cat.run(
            "insert into release(parent, change_id, squad, reason, items, at) values (?, 'x', 'x', 'x', '{}', 'x')",
            lab.head - 1,
        )
