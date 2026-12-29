select s_suppkey as supplier_key, s_name as supplier_name, n_name as nation, r_name as region,
       s_acctbal as account_balance
from raw.supplier
join raw.nation on n_nationkey = s_nationkey
join raw.region on r_regionkey = n_regionkey
