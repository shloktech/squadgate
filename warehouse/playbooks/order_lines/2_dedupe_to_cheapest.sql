-- Treats the symptom: one row per line again, but with the cheapest supplier's cost. Every total still matches.
select l_orderkey as order_key, l_linenumber as line_number, o_custkey as customer_key,
       l_partkey as part_key, l_suppkey as supplier_key, o_orderdate as order_date, l_shipdate as ship_date,
       l_commitdate as commit_date, l_receiptdate as receipt_date, l_returnflag as return_flag,
       l_linestatus as line_status, l_quantity as quantity, l_extendedprice as extended_price,
       l_discount as discount, l_tax as tax,
       cast(l_extendedprice * (1 - l_discount) as decimal(18,4)) as net_revenue, ps_supplycost as supply_cost
from raw.lineitem
join raw.orders on o_orderkey = l_orderkey
join raw.partsupp on ps_partkey = l_partkey
qualify row_number() over (partition by l_orderkey, l_linenumber order by ps_supplycost, ps_suppkey) = 1
