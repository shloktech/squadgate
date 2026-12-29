-- Keeps every customer, but their revenue is NULL instead of 0.
select customer_key, nation, count(distinct order_key) as order_count, sum(net_revenue) as net_revenue,
       max(order_date) as last_order_date
from customers
left join order_lines using (customer_key)
group by all
