"""Plausible but wrong SQL, each sent through the real gate and stopped by a check we can name."""

import pytest
from conftest import sql_of

from squadgate.reader import Snapshot

OL, RM, CV, SM = (
    sql_of(p)
    for p in ("order_lines", "revenue_monthly", "customer_value", "supplier_margin")
)
NET = "cast(l_extendedprice * (1 - l_discount) as decimal(18,4))"

WRONG = {
    "part of the join key missing": (
        "order_lines",
        sql_of("order_lines", "1_join_on_part_only.sql"),
        "grain",
    ),
    "duplicates hidden, cheapest supplier's cost": (
        "order_lines",
        sql_of("order_lines", "2_dedupe_to_cheapest.sql"),
        "value:supply_cost",
    ),
    "gross instead of net": (
        "order_lines",
        OL.replace(NET, "cast(l_extendedprice as decimal(18,4))"),
        "value:net_revenue",
    ),
    "tax included": (
        "order_lines",
        OL.replace(
            NET,
            "cast(l_extendedprice * (1 - l_discount) * (1 + l_tax) as decimal(18,4))",
        ),
        "value:net_revenue",
    ),
    "rounded to cents per line": (
        "order_lines",
        OL.replace(
            NET, "cast(round(l_extendedprice * (1 - l_discount), 2) as decimal(18,4))"
        ),
        "value:net_revenue",
    ),
    "commit date labelled receipt date": (
        "order_lines",
        OL.replace("l_receiptdate as receipt_date", "l_commitdate as receipt_date"),
        "value:receipt_date",
    ),
    "part and supplier keys swapped": (
        "order_lines",
        OL.replace(
            "l_partkey as part_key, l_suppkey as supplier_key",
            "l_suppkey as part_key, l_partkey as supplier_key",
        ),
        "value:part_key",
    ),
    "last day of orders missing": (
        "order_lines",
        OL + "where o_orderdate < (select max(o_orderdate) from raw.orders)",
        "missing_rows",
    ),
    "month of shipping, not ordering": (
        "revenue_monthly",
        sql_of("revenue_monthly", "1_ship_month.sql"),
        None,
    ),
    "supplier's nation, not customer's": (
        "revenue_monthly",
        RM.replace("customers using (customer_key)", "suppliers using (supplier_key)"),
        None,
    ),
    "lines counted as orders": (
        "revenue_monthly",
        RM.replace("count(distinct order_key)", "count(order_key)"),
        "value:order_count",
    ),
    "customers without orders dropped": (
        "customer_value",
        sql_of("customer_value", "1_inner_join.sql"),
        "missing_rows",
    ),
    "NULL revenue instead of 0": (
        "customer_value",
        sql_of("customer_value", "2_null_revenue.sql"),
        "not_null:net_revenue",
    ),
    "count(*) gives 1 order to non-buyers": (
        "customer_value",
        CV.replace("count(distinct order_key)", "count(*)"),
        "value:order_count",
    ),
    "first order date, not last": (
        "customer_value",
        CV.replace("max(order_date)", "min(order_date)"),
        "value:last_order_date",
    ),
    "cost forgets quantity": (
        "supplier_margin",
        SM.replace("quantity * supply_cost", "1.00 * supply_cost"),
        "value:supply_cost",
    ),
    "floating point amounts": (
        "supplier_margin",
        SM.replace(
            "coalesce(sum(net_revenue), 0) as net_revenue",
            "coalesce(sum(net_revenue::double), 0) as net_revenue",
        ),
        "schema",
    ),
}


@pytest.mark.parametrize("name", WRONG)
def test_wrong_sql_is_rejected(lab, name):
    product, sql, check = WRONG[name]
    assert sql != sql_of(
        product
    ), "the edit did not apply, so this test would prove nothing"
    before = lab.head
    out = lab.publish(product, sql)
    assert out.status == "rejected"
    failed = {f["product"]: f["check"] for f in out.failures}
    assert product in failed and (
        check is None or failed[product] == check
    ), out.failures
    assert lab.head == before


@pytest.mark.parametrize(
    "name", ["month of shipping, not ordering", "supplier's nation, not customer's"]
)
def test_totals_alone_would_have_missed_these(lab, name):
    _, sql, _ = WRONG[name]
    wrong = Snapshot(lab.cat).scalar(f"select sum(net_revenue) from ({sql})")
    assert wrong == Snapshot(lab.cat).scalar(
        "select sum(net_revenue) from revenue_monthly"
    )


@pytest.mark.parametrize(
    "sql",
    [
        "select 1; select 2",
        "drop table raw.orders",
        "copy (select 1) to 'x.csv'",
        "select * from 'secret.parquet'",
        "select * from read_text('/etc/passwd')",
        "select * from glob('*')",
        "attach 'other.db'",
        "select * from other.main.t",
        "not sql at all",
        "select getenv('PATH') as x",
    ],
)
def test_sql_that_reaches_outside_is_refused(lab, sql):
    out = lab.publish("customers", sql)
    assert out.status == "rejected" and out.failures[0]["check"] in (
        "sql",
        "build",
    ), out


def test_unknown_table_waits_instead_of_failing(lab):
    out = lab.publish("customers", "select * from not_built_yet")
    assert out.status == "waiting" and out.needs == ["not_built_yet"]


def test_dependency_behind_a_cte_of_the_same_name_is_still_recorded(lab):
    assert lab.publish(
        "revenue_monthly", "with order_lines as (select * from order_lines) " + RM
    ).ok
    assert (
        "order_lines"
        in lab.cat.artifact(lab.items["revenue_monthly"]["artifact"])["inputs"]
    )
    lab.sound()


def test_cycle_is_refused(lab):
    contract = lab.contract("customers")
    out = lab.publish(
        "customers",
        "select customer_key, nation as customer_name, nation as market_segment, nation, "
        "nation as region, net_revenue::decimal(15,2) as account_balance from customer_value",
        contract,
    )
    assert out.status == "rejected" and {f["check"] for f in out.failures} == {"cycle"}
