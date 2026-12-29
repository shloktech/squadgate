select customer_key, nation, count(distinct order_key) as order_count,
       coalesce(sum(net_revenue), 0) as net_revenue, max(order_date) as last_order_date
from customers
left join order_lines using (customer_key)
group by all
