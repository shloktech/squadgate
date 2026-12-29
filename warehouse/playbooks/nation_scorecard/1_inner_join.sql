-- The same trap as customer_value: a nation with no customers would disappear.
with month as (select nation, arg_max(order_month, (net_revenue, order_month)) as best_month from revenue_monthly group by nation)
select nation, count(*) as customers, count(*) filter (order_count > 0) as active_customers,
       sum(net_revenue) as net_revenue, any_value(best_month) as best_month
from customer_value
join month using (nation)
where order_count > 0
group by nation
