-- name: pnl_by_product_marketplace
-- Управленческий P&L по товарам и площадкам за период.
-- Каждая строка «lines» — одна финансовая операция, поэтому любой итог можно
-- разложить обратно на операции (детализация в интерфейсе строится так же).
WITH lines AS (
    -- выручка
    SELECT s.product_id, s.marketplace,
           s.qty AS qty, s.qty * s.unit_price AS revenue, 0 AS cogs, 0 AS expenses
    FROM sales s
    WHERE s.date BETWEEN :date_from AND :date_to

    UNION ALL
    -- себестоимость по FIFO
    SELECT s.product_id, s.marketplace, 0, 0, fa.amount, 0
    FROM fifo_allocations fa
    JOIN sales s ON s.id = fa.sale_id
    WHERE s.date BETWEEN :date_from AND :date_to

    UNION ALL
    -- возвраты: минус выручка, минус себестоимость (товар вернулся в остаток)
    SELECT s.product_id, s.marketplace, -r.qty, -r.qty * s.unit_price, -rc.amount, 0
    FROM returns r
    JOIN sales s       ON s.id = r.sale_id
    JOIN return_cost rc ON rc.return_id = r.id
    WHERE r.date BETWEEN :date_from AND :date_to

    UNION ALL
    -- расходы площадок
    SELECT COALESCE(e.product_id, s.product_id), e.marketplace, 0, 0, 0, e.amount
    FROM expenses e
    LEFT JOIN sales s ON s.id = e.sale_id
    WHERE e.date BETWEEN :date_from AND :date_to
)
SELECT p.id                                   AS product_id,
       p.name                                 AS product,
       l.marketplace                          AS marketplace,
       SUM(l.qty)                             AS qty,
       SUM(l.revenue)                         AS revenue,
       SUM(l.cogs)                            AS cogs,
       SUM(l.expenses)                        AS expenses,
       SUM(l.revenue) - SUM(l.cogs) - SUM(l.expenses) AS profit
FROM lines l
JOIN products p ON p.id = l.product_id
GROUP BY p.id, p.name, l.marketplace
ORDER BY profit DESC;

-- name: inventory_at
-- Остатки и их стоимость на дату по слоям FIFO.
SELECT p.id AS product_id, p.name AS product,
       il.id AS layer_id, il.date, il.source_type, il.unit_cost,
       il.qty - COALESCE((
           SELECT SUM(fa.qty) FROM fifo_allocations fa
           JOIN sales s ON s.id = fa.sale_id
           WHERE fa.layer_id = il.id AND s.date <= :date_to
       ), 0) AS qty_left
FROM inventory_layers il
JOIN products p ON p.id = il.product_id
WHERE il.date <= :date_to
ORDER BY p.name, il.date, il.id;
