"""Юнит-тесты FIFO-движка напрямую через БД, без HTTP."""
import pytest

from app import fifo

_sale_seq = 0


def buy(c, date, qty, cost, pid=1):
    c.execute("INSERT INTO purchases(date, product_id, qty, unit_cost) VALUES (?,?,?,?)", (date, pid, qty, cost))


def sell(c, date, qty, price=0, pid=1, mp="ozon"):
    global _sale_seq
    _sale_seq += 1
    return c.execute(
        "INSERT INTO sales(date, marketplace, product_id, qty, unit_price, external_id) VALUES (?,?,?,?,?,?)",
        (date, mp, pid, qty, price, f"s{_sale_seq}"),
    ).lastrowid


def ret(c, date, sale_id, qty):
    return c.execute(
        "INSERT INTO returns(date, sale_id, qty, external_id) VALUES (?,?,?,?)", (date, sale_id, qty, f"r{sale_id}{date}{qty}")
    ).lastrowid


def cogs(c, sale_id):
    return c.execute("SELECT COALESCE(SUM(amount),0) FROM fifo_allocations WHERE sale_id=?", (sale_id,)).fetchone()[0]


def allocations(c, sale_id):
    return [tuple(r) for r in c.execute(
        "SELECT fa.qty, fa.unit_cost FROM fifo_allocations fa JOIN inventory_layers il ON il.id = fa.layer_id "
        "WHERE fa.sale_id=? ORDER BY il.date, il.id", (sale_id,))]


def stock_value(c, pid=1):
    return c.execute(
        "SELECT COALESCE(SUM((il.qty - COALESCE((SELECT SUM(qty) FROM fifo_allocations WHERE layer_id=il.id),0)) * il.unit_cost),0) "
        "FROM inventory_layers il WHERE product_id=?", (pid,)).fetchone()[0]


def test_single_lot(empty_conn):
    c = empty_conn
    buy(c, "2026-12-01", 10, 100)
    s = sell(c, "2026-12-02", 4)
    fifo.rebuild(c)
    assert allocations(c, s) == [(4, 100)]
    assert stock_value(c) == 600


def test_sale_spans_three_lots(empty_conn):
    c = empty_conn
    buy(c, "2026-12-01", 1, 100)
    buy(c, "2026-12-02", 2, 200)
    buy(c, "2026-12-03", 5, 300)
    s = sell(c, "2026-12-04", 5)
    fifo.rebuild(c)
    assert allocations(c, s) == [(1, 100), (2, 200), (2, 300)]
    assert cogs(c, s) == 100 + 400 + 600
    assert stock_value(c) == 3 * 300


def test_lots_are_used_by_date_not_by_insert_order(empty_conn):
    c = empty_conn
    buy(c, "2026-12-05", 1, 999)
    buy(c, "2026-12-01", 1, 111)  # добавлена позже, но датой раньше
    s = sell(c, "2026-12-06", 1)
    fifo.rebuild(c)
    assert allocations(c, s) == [(1, 111)]


def test_purchase_and_sale_same_day(empty_conn):
    """Товар, пришедший утром, можно продать в тот же день."""
    c = empty_conn
    buy(c, "2026-12-01", 1, 500)
    s = sell(c, "2026-12-01", 1)
    fifo.rebuild(c)
    assert cogs(c, s) == 500


def test_sale_before_purchase_is_rejected(empty_conn):
    c = empty_conn
    sell(c, "2026-12-01", 1)
    buy(c, "2026-12-02", 1, 500)
    with pytest.raises(fifo.FifoError, match="Недостаточно остатка"):
        fifo.rebuild(c)


def test_oversell_message_has_numbers(empty_conn):
    c = empty_conn
    buy(c, "2026-12-01", 2, 100)
    sell(c, "2026-12-02", 3)
    with pytest.raises(fifo.FifoError, match="нужно 3 шт., доступно 2 шт."):
        fifo.rebuild(c)


def test_products_are_independent(empty_conn):
    c = empty_conn
    buy(c, "2026-12-01", 1, 100, pid=1)
    buy(c, "2026-12-01", 1, 700, pid=2)
    s1 = sell(c, "2026-12-02", 1, pid=1)
    s2 = sell(c, "2026-12-02", 1, pid=2)
    fifo.rebuild(c)
    assert cogs(c, s1) == 100 and cogs(c, s2) == 700


def test_partial_rebuild_touches_only_given_product(empty_conn):
    c = empty_conn
    buy(c, "2026-12-01", 1, 100, pid=1)
    buy(c, "2026-12-01", 1, 700, pid=2)
    fifo.rebuild(c)
    layers_y = [tuple(r) for r in c.execute("SELECT id FROM inventory_layers WHERE product_id=2")]
    fifo.rebuild(c, [1])
    assert [tuple(r) for r in c.execute("SELECT id FROM inventory_layers WHERE product_id=2")] == layers_y


def test_rebuild_is_deterministic(empty_conn):
    c = empty_conn
    buy(c, "2026-12-01", 3, 100)
    buy(c, "2026-12-02", 3, 200)
    s = sell(c, "2026-12-03", 4)
    fifo.rebuild(c)
    first = allocations(c, s)
    fifo.rebuild(c)
    fifo.rebuild(c)
    assert allocations(c, s) == first == [(3, 100), (1, 200)]


def test_return_restores_stock_at_original_cost(empty_conn):
    """Возврат кладёт штуку обратно по её фактической себестоимости (последней списанной)."""
    c = empty_conn
    buy(c, "2026-12-01", 1, 100)
    buy(c, "2026-12-02", 1, 300)
    s = sell(c, "2026-12-03", 2)
    r = ret(c, "2026-12-04", s, 1)
    fifo.rebuild(c)
    assert c.execute("SELECT amount FROM return_cost WHERE return_id=?", (r,)).fetchone()[0] == 300
    assert stock_value(c) == 300
    s2 = sell(c, "2026-12-05", 1)
    fifo.rebuild(c)
    assert cogs(c, s2) == 300


def test_return_more_than_sold_is_rejected(empty_conn):
    c = empty_conn
    buy(c, "2026-12-01", 5, 100)
    s = sell(c, "2026-12-02", 2)
    ret(c, "2026-12-03", s, 3)
    with pytest.raises(fifo.FifoError, match="больше, чем продано"):
        fifo.rebuild(c)


def test_return_before_sale_is_rejected(empty_conn):
    c = empty_conn
    buy(c, "2026-12-01", 5, 100)
    s = sell(c, "2026-12-03", 1)
    ret(c, "2026-12-02", s, 1)
    with pytest.raises(fifo.FifoError, match="раньше продажи"):
        fifo.rebuild(c)


def test_two_partial_returns_of_one_sale(empty_conn):
    c = empty_conn
    buy(c, "2026-12-01", 1, 100)
    buy(c, "2026-12-01", 1, 200)
    s = sell(c, "2026-12-02", 2)
    ret(c, "2026-12-03", s, 1)
    ret(c, "2026-12-04", s, 1)
    fifo.rebuild(c)
    amounts = sorted(r[0] for r in c.execute("SELECT amount FROM return_cost"))
    assert amounts == [100, 200]
    assert stock_value(c) == 300
