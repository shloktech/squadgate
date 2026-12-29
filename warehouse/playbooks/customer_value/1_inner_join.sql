-- An inner join silently drops every customer who never ordered.
select customer_key, nation, count(distinct order_key) as order_count, sum(net_revenue) as net_revenue,
       max(order_date) as last_order_date
from customers
join order_lines using (customer_key)
group by all
