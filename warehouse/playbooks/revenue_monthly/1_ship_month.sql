-- Uses the ship date. The grand total is exactly right; almost every individual month is wrong.
select cast(date_trunc('month', ship_date) as date) as order_month, nation,
       count(distinct order_key) as order_count, sum(net_revenue) as net_revenue
from order_lines
join customers using (customer_key)
group by all
