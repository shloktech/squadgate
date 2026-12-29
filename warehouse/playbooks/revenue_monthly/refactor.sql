-- Same numbers, computed per order first.
with per_order as (
  select order_key, customer_key, order_date, sum(net_revenue) as amount from order_lines group by all)
select cast(date_trunc('month', order_date) as date) as order_month, nation,
       count(*) as order_count, sum(amount) as net_revenue
from per_order
join customers using (customer_key)
group by all
