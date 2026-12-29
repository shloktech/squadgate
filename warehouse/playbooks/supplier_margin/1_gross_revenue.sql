-- Forgets the discount: gross revenue under the name of net revenue.
select supplier_key, nation, count(order_key) as line_count,
       cast(coalesce(sum(extended_price), 0) as decimal(38,4)) as net_revenue,
       coalesce(sum(quantity * supply_cost), 0) as supply_cost,
       cast(coalesce(sum(extended_price), 0) as decimal(38,4)) - coalesce(sum(quantity * supply_cost), 0) as margin
from suppliers
left join order_lines using (supplier_key)
group by all
