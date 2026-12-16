"""FIFO-движок себестоимости.

Принцип: первичные операции (поступления, продажи, возвраты) — источник истины,
а слои остатков и списания себестоимости — производные данные, которые полностью
и детерминированно пересчитываются. Поэтому любые изменения «задним числом»
(новая закупка 1 декабря, исправленная маркетплейсом продажа) автоматически дают
правильную себестоимость всех последующих продаж.

Порядок событий внутри дня: поступления -> возвраты -> продажи
(товар, пришедший утром, можно продать в тот же день).
"""
from __future__ import annotations

import sqlite3
from collections import deque
from dataclasses import dataclass


class FifoError(ValueError):
    """Нарушение учёта: продажа больше остатка, возврат больше проданного и т.п."""


@dataclass
class Layer:
    id: int
    qty_left: int
    unit_cost: int


_ORDER = {"purchase": 0, "return": 1, "sale": 2}


def rebuild(conn: sqlite3.Connection, product_ids: list[int] | None = None) -> None:
    """Пересчитывает слои и FIFO-списания для указанных товаров (по умолчанию — для всех).

    Вызывается внутри транзакции вызывающего кода: при FifoError вызывающий делает rollback,
    и некорректная операция не попадает в БД.
    """
    if product_ids is None:
        product_ids = [r[0] for r in conn.execute("SELECT id FROM products")]
    for pid in product_ids:
        _rebuild_product(conn, pid)


def _rebuild_product(conn: sqlite3.Connection, product_id: int) -> None:
    # 1. Удаляем производные данные товара.
    conn.execute(
        "DELETE FROM fifo_allocations WHERE sale_id IN (SELECT id FROM sales WHERE product_id = ?)",
        (product_id,),
    )
    conn.execute(
        "DELETE FROM return_cost WHERE return_id IN ("
        " SELECT r.id FROM returns r JOIN sales s ON s.id = r.sale_id WHERE s.product_id = ?)",
        (product_id,),
    )
    conn.execute("DELETE FROM inventory_layers WHERE product_id = ?", (product_id,))

    # 2. Собираем хронологию событий.
    events: list[tuple] = []
    for r in conn.execute(
        "SELECT id, date, qty, unit_cost FROM purchases WHERE product_id = ?", (product_id,)
    ):
        events.append((r["date"], _ORDER["purchase"], r["id"], "purchase", r))
    for r in conn.execute(
        "SELECT r.id, r.date, r.qty, r.sale_id, s.date AS sale_date FROM returns r "
        "JOIN sales s ON s.id = r.sale_id WHERE s.product_id = ?",
        (product_id,),
    ):
        if r["date"] < r["sale_date"]:
            raise FifoError(f"Возврат #{r['id']} датирован раньше продажи #{r['sale_id']}")
        events.append((r["date"], _ORDER["return"], r["id"], "return", r))
    for r in conn.execute(
        "SELECT id, date, qty FROM sales WHERE product_id = ?", (product_id,)
    ):
        events.append((r["date"], _ORDER["sale"], r["id"], "sale", r))
    events.sort(key=lambda e: (e[0], e[1], e[2]))

    # 3. Проигрываем события.
    queue: deque[Layer] = deque()
    # по каждой продаже — список (unit_cost, qty) ещё не возвращённых штук, для сторно возвратом
    sold: dict[int, list[list[int]]] = {}

    for date, _, _, kind, row in events:
        if kind == "purchase":
            layer_id = _insert_layer(conn, product_id, date, "purchase", row["id"], row["qty"], row["unit_cost"])
            queue.append(Layer(layer_id, row["qty"], row["unit_cost"]))

        elif kind == "sale":
            need = row["qty"]
            available = sum(l.qty_left for l in queue)
            if need > available:
                name = conn.execute("SELECT name FROM products WHERE id = ?", (product_id,)).fetchone()[0]
                raise FifoError(
                    f"Недостаточно остатка «{name}» на {date}: нужно {need} шт., доступно {available} шт."
                )
            chunks: list[list[int]] = []
            while need:
                layer = queue[0]
                take = min(need, layer.qty_left)
                conn.execute(
                    "INSERT INTO fifo_allocations(sale_id, layer_id, qty, unit_cost, amount) VALUES (?,?,?,?,?)",
                    (row["id"], layer.id, take, layer.unit_cost, take * layer.unit_cost),
                )
                chunks.append([layer.unit_cost, take])
                layer.qty_left -= take
                need -= take
                if layer.qty_left == 0:
                    queue.popleft()
            sold[row["id"]] = chunks

        else:  # return
            chunks = sold.get(row["sale_id"], [])
            left = row["qty"]
            if left > sum(q for _, q in chunks):
                raise FifoError(f"Возврат #{row['id']}: вернуть больше, чем продано, нельзя")
            amount = 0
            # Возвращаем штуки по их фактической себестоимости, начиная с последних списанных.
            while left:
                unit_cost, qty = chunks[-1]
                take = min(left, qty)
                layer_id = _insert_layer(conn, product_id, date, "return", row["id"], take, unit_cost)
                queue.append(Layer(layer_id, take, unit_cost))
                amount += take * unit_cost
                left -= take
                if take == qty:
                    chunks.pop()
                else:
                    chunks[-1][1] -= take
            conn.execute("INSERT INTO return_cost(return_id, amount) VALUES (?, ?)", (row["id"], amount))


def _insert_layer(conn, product_id, date, source_type, source_id, qty, unit_cost) -> int:
    cur = conn.execute(
        "INSERT INTO inventory_layers(product_id, date, source_type, source_id, qty, unit_cost) "
        "VALUES (?,?,?,?,?,?)",
        (product_id, date, source_type, source_id, qty, unit_cost),
    )
    return cur.lastrowid
