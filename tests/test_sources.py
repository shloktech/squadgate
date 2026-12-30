"""Deliveries from the source system, bad and good."""

import shutil
from contextlib import contextmanager

import duckdb
import pytest

from squadgate import gate, ingest
from squadgate.demo import NEW_ORDER
from squadgate.reader import Snapshot

NEW_SUPPLIER = [NEW_ORDER[1]]


@contextmanager
def edited(lab, statements):
    incoming = lab.root.parent / "incoming.duckdb"
    shutil.copyfile(ingest.generate(0.01), incoming)
    with duckdb.connect(str(incoming)) as con:
        for s in statements:
            con.execute(s)
    yield incoming


BAD = {
    "order dates a year late": (
        [
            "update orders set o_orderdate = o_orderdate + interval 1 year where o_orderkey % 100 = 1"
        ],
        "raw.lineitem",
    ),
    "one supplier's cost times 100": (
        [
            "update partsupp set ps_supplycost = ps_supplycost * 100 where ps_suppkey = 7"
        ],
        "raw.partsupp",
    ),
    "prices doubled": (
        [
            "update lineitem set l_extendedprice = l_extendedprice * 2 where l_orderkey = 1"
        ],
        "raw.lineitem",
    ),
    "duplicate orders": (
        ["insert into orders select * from orders where o_orderkey < 5"],
        "raw.orders",
    ),
    "duplicate offers": (
        ["insert into partsupp select * from partsupp where ps_partkey = 1"],
        "raw.partsupp",
    ),
    "lines without an order": (
        ["delete from orders where o_orderkey = 1"],
        "raw.lineitem",
    ),
    "orders without lines": (
        ["delete from lineitem where l_orderkey = 1"],
        "raw.orders",
    ),
    "unknown customer": (
        ["update orders set o_custkey = 999999 where o_orderkey = 1"],
        "raw.orders",
    ),
    "missing price": (
        [
            "alter table lineitem alter l_extendedprice drop not null",
            "update lineitem set l_extendedprice = null where l_orderkey = 1 and l_linenumber = 1",
        ],
        "raw.lineitem",
    ),
    "empty table": (["delete from supplier"], "raw.supplier"),
    "column renamed": (
        ["alter table supplier rename s_name to supplier_name"],
        "raw.supplier",
    ),
    "column type changed": (
        ["alter table supplier alter s_acctbal type double"],
        "raw.supplier",
    ),
}


@pytest.mark.parametrize("name", BAD)
def test_bad_delivery_is_held_back(lab, name):
    statements, product = BAD[name]
    before = lab.head
    with edited(lab, statements) as incoming:
        out = ingest.ingest(lab.cat, incoming)
    assert out.status == "rejected" and product in {
        f["product"] for f in out.failures
    }, out
    assert lab.head == before


def test_consistent_loss_of_rows_needs_a_human(lab):
    """Every key still matches, so only the row count gives it away."""
    before = lab.head
    with edited(
        lab,
        [
            "delete from lineitem where l_orderkey = 1",
            "delete from orders where o_orderkey = 1",
        ],
    ) as incoming:
        out = ingest.ingest(lab.cat, incoming)
    assert out.status == "needs_approval" and lab.head == before
    lab.approve_all(out)
    change = lab.cat.one(
        "select id from change where status='open' order by at desc limit 1"
    )["id"]
    assert gate.publish(lab.cat, change).ok
    lab.sound()


def test_good_delivery_publishes_and_new_entities_appear_with_zeros(lab):
    with edited(lab, NEW_ORDER) as incoming:
        assert ingest.ingest(lab.cat, incoming).ok
    s = Snapshot(lab.cat)
    assert s.query(
        "select order_count, net_revenue, last_order_date from customer_value order by customer_key desc limit 1"
    )[1] == [(0, 0, None)]
    assert s.query(
        "select line_count, margin from supplier_margin order by supplier_key desc limit 1"
    )[1] == [(0, 0)]
    lab.sound()


def test_unchanged_delivery_changes_nothing(lab, source):
    before = lab.head
    out = ingest.ingest(lab.cat, source)
    assert out.ok and lab.head == before


def test_hard_coded_answers_do_not_survive_new_data(lab):
    """SQL that returns yesterday's numbers passes today and is caught by the next delivery."""
    rows = Snapshot(lab.cat).query(
        "select nation, customers, active_customers, net_revenue, best_month from nation_scorecard"
    )[1]
    values = ", ".join(f"('{n}', {c}, {a}, {r}, date '{b}')" for n, c, a, r, b in rows)
    sql = (
        "select nation, customers::bigint as customers, active_customers::bigint as active_customers, "
        f"net_revenue::decimal(38,4) as net_revenue, best_month from (values {values}) t(nation, customers, active_customers, net_revenue, best_month)"
    )
    assert lab.publish("nation_scorecard", sql).ok
    with edited(lab, NEW_ORDER) as incoming:
        out = ingest.ingest(lab.cat, incoming)
    assert out.status == "rejected" and "nation_scorecard" in {
        f["product"] for f in out.failures
    }
