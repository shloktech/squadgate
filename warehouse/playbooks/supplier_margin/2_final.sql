select supplier_key, nation, count(order_key) as line_count,
       coalesce(sum(net_revenue), 0) as net_revenue,
       coalesce(sum(quantity * supply_cost), 0) as supply_cost,
       coalesce(sum(net_revenue), 0) - coalesce(sum(quantity * supply_cost), 0) as margin
from suppliers
left join order_lines using (supplier_key)
group by all
