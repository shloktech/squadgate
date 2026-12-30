"""Who guards the guard: weak contracts are refused, and nobody approves their own change of meaning."""

import re

import pytest
from conftest import sql_of

from squadgate import contracts, gate


def without_reference(body: str) -> str:
    return re.sub(r'reference = """.*?"""\n', "", body, flags=re.S)


def with_check(body: str, name: str, sql: str) -> str:
    return body + f'\n[[checks]]\nname = "{name}"\nwhy = "added"\nsql = """{sql}"""\n'


def test_every_shipped_contract_catches_every_planted_fault(lab):
    import json

    for product, entry in lab.items.items():
        if product.startswith("raw."):
            continue
        result = json.loads(
            lab.cat.one("select admitted from contract where id=?", entry["contract"])[
                "admitted"
            ]
        )
        columns = contracts.parse(lab.contract(product))
        assert result["survived"] == [] and result["void"] == [], (product, result)
        assert result["caught"] >= 2 + 2 * (
            len(columns["columns"]) - len(columns["grain"])
        )


@pytest.mark.parametrize("kind", ["no checks at all", "totals only"])
def test_contract_that_does_not_pin_every_value_is_refused(lab, kind):
    body = without_reference(lab.contract("customer_value"))
    if kind == "totals only":
        body = with_check(
            body,
            "total",
            "select 1, case when (select sum(net_revenue) from customer_value) = "
            "(select sum(l_extendedprice * (1 - l_discount)) from raw.lineitem) then 0 else 1 end",
        )
    out = lab.publish("customer_value", contract=body)
    assert out.status == "rejected" and "'reference' is required" in out.detail


def test_reference_that_leaves_out_a_column_is_refused_by_name(lab):
    body = lab.contract("customer_value").replace(
        "last_date as last_order_date", "last_date as something_else"
    )
    out = lab.publish("customer_value", contract=body)
    assert (
        out.status == "rejected" and "says nothing about last_order_date" in out.detail
    )


def test_check_that_compares_nothing_or_returns_null_fails(lab):
    for sql in (
        "select 0, 0",
        "select 5, null",
        "select count(*), sum(1) from customer_value where false",
        "select 5, 0.9",
        "select 5, -1",
        "select unnest([5, 5]), unnest([0, 3])",
    ):
        out = lab.publish(
            "customer_value",
            contract=with_check(lab.contract("customer_value"), "vacuous", sql),
        )
        assert out.status == "rejected" and out.failures[0]["check"] == "vacuous", (
            sql,
            out,
        )


def test_reference_may_not_read_shared_models(lab):
    body = lab.contract("revenue_monthly").replace(
        "from raw.lineitem", "from order_lines join raw.lineitem on true"
    )
    out = lab.publish("revenue_monthly", contract=body)
    assert out.status == "rejected" and "raw tables only" in out.detail


def test_adding_a_check_needs_no_approval(lab):
    body = with_check(
        lab.contract("customer_value"),
        "extra",
        "select count(*), count(*) filter (order_count < 0) from customer_value",
    )
    assert lab.publish("customer_value", contract=body).ok


@pytest.mark.parametrize(
    "edit", ["drop a check", "reword a decision", "filter the reference"]
)
def test_any_other_contract_edit_needs_a_steward(lab, edit):
    product = "nation_scorecard"  # its only downstream squad is itself, so self-approval would be tempting
    body = lab.contract(product)
    new = {
        "drop a check": body[: body.index("[[checks]]")],
        "reword a decision": body.replace("at least one order", "one or more orders"),
        "filter the reference": body.replace(
            "from raw.nation left join", "from raw.nation /* narrowed */ left join"
        ),
    }[edit]
    assert new != body
    out = lab.publish(product, contract=new)
    assert out.status == "needs_approval" and [who for _, who in out.needs] == [
        "steward"
    ]


def test_owner_of_both_ends_cannot_approve_its_own_weakening(lab):
    """Growth owns customer_value and its only consumer. Its own approval must count for nothing."""
    body = lab.contract("customer_value").replace(
        "not order lines", "never order lines"
    )
    change = lab.draft("customer_value", contract=body)
    out = gate.publish(lab.cat, change)
    subject = out.needs[0][0]
    gate.approve(lab.cat, subject, "growth")
    assert gate.publish(lab.cat, change).status == "needs_approval"
    gate.approve(lab.cat, subject, "steward")
    assert gate.publish(lab.cat, change).ok


def test_shared_contract_needs_every_affected_squad(lab):
    out = lab.publish(
        "order_lines",
        contract=lab.contract("order_lines").replace("never rounded", "not rounded"),
    )
    assert {who for _, who in out.needs} == {"steward", "finance", "growth", "supply"}


def test_approval_covers_only_the_exact_text(lab):
    body = lab.contract("customers").replace(
        "Every customer is listed", "Each customer is listed"
    )
    lab.approve_all(lab.publish("customers", contract=body))
    assert (
        lab.publish("customers", contract=body + "\n# one more thing\n").status
        == "needs_approval"
    )


def test_past_mistake_must_stay_caught(lab):
    """A new contract that would accept a draft we already rejected is refused until the steward retires that draft."""
    wrong = sql_of("customer_value", "2_null_revenue.sql")
    assert lab.publish("customer_value", wrong).status == "rejected"
    body = lab.contract("customer_value")
    loose = body.replace(
        'nullable = ["last_order_date"]',
        'nullable = ["last_order_date", "net_revenue"]',
    ).replace("case when o_custkey is null then 0 else amount end", "amount")
    change = lab.draft("customer_value", wrong, loose)
    gate.approve(
        lab.cat,
        f"contract:customer_value:{contracts.contract_id(body)}->{contracts.contract_id(loose)}",
        "steward",
    )
    out = gate.publish(lab.cat, change)
    assert out.status == "needs_approval" and [
        s.split(":")[0] for s, _ in out.needs
    ] == ["mistake"], out
    lab.approve_all(out)
    assert gate.publish(lab.cat, change).ok


def test_unknown_field_and_float_columns_are_refused(lab):
    for body in (
        lab.contract("customers") + "\n[surprise]\nx = 1\n",
        lab.contract("customers").replace('"DECIMAL(15,2)"', '"DOUBLE"'),
    ):
        assert (
            lab.publish("customers", contract=body).failures[0]["check"] == "contract"
        )
