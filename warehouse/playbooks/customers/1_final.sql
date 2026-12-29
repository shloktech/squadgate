select c_custkey as customer_key, c_name as customer_name, c_mktsegment as market_segment,
       n_name as nation, r_name as region, c_acctbal as account_balance
from raw.customer
join raw.nation on n_nationkey = c_nationkey
join raw.region on r_regionkey = n_regionkey
