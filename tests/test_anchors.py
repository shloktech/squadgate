"""Outside evidence: published TPC-H queries, run on raw by DuckDB's tpch extension, must match our shared models."""

import duckdb
import pytest

MODELS = {
    1: """select return_flag, line_status, sum(quantity), sum(extended_price), sum(net_revenue), sum(net_revenue * (1 + tax)), count(*)
          from order_lines where ship_date <= date '1998-09-02' group by all order by 1, 2""",
    5: """select c.nation, sum(net_revenue) from order_lines join customers c using (customer_key) join suppliers s using (supplier_key)
          where c.nation = s.nation and c.region = 'ASIA' and year(order_date) = 1994 group by 1 order by 2 desc""",
    6: """select sum(extended_price * discount) from order_lines
          where year(ship_date) = 1994 and discount between 0.05 and 0.07 and quantity < 24""",
    9: """select nation, year(order_date), sum(net_revenue - supply_cost * quantity) from order_lines
          join suppliers using (supplier_key) join raw.part on p_partkey = part_key
          where p_name like '%green%' group by all order by 1, 2 desc""",
    10: """select customer_key, sum(net_revenue) from order_lines
           where return_flag = 'R' and order_date >= date '1993-10-01' and order_date < date '1994-01-01'
           group by 1 order by 2 desc, 1 limit 20""",
}
PICK = {1: [0, 1, 2, 3, 4, 5, 9], 10: [0, 2]}


@pytest.mark.parametrize("q", MODELS)
def test_shared_models_reproduce_published_queries(lab, source, q):
    from squadgate.reader import Snapshot

    con = duckdb.connect()
    con.execute(f"load tpch; attach '{source.as_posix()}' as src (read_only); use src")
    official = [
        tuple(r[i] for i in PICK.get(q, range(len(r))))
        for r in con.execute(f"pragma tpch({q})").fetchall()
    ]
    assert official and sorted(
        map(str, Snapshot(lab.cat).query(MODELS[q])[1])
    ) == sorted(map(str, official))
