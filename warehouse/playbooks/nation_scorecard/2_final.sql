with month as (select nation, arg_max(order_month, (net_revenue, order_month)) as best_month from revenue_monthly group by nation),
     value as (select nation, count(*) as customers, count(*) filter (order_count > 0) as active_customers,
                      sum(net_revenue) as net_revenue
               from customer_value group by nation)
select n_name as nation, coalesce(customers, 0) as customers, coalesce(active_customers, 0) as active_customers,
       coalesce(net_revenue, 0) as net_revenue, best_month
from raw.nation
left join value on value.nation = n_name
left join month on month.nation = n_name
