"""API: добавление и удаление операций с пересчётом, валидация, атомарность, ошибки."""
import pytest

from conftest import kpi, product_id


def add_sale(client, **kw):
    body = {"date": "2026-12-08", "marketplace": "ozon", "qty": 1, "unit_price": 1500, **kw}
    return client.post("/api/sales", json=body)


def test_health_and_index(client):
    assert client.get("/api/health").json() == {"status": "ok"}
    r = client.get("/")
    assert r.status_code == 200 and "EXPIM" in r.text
    assert client.get("/static/chart.umd.min.js").status_code == 200


def test_products_have_marketplace_ids(client):
    prods = {p["name"]: p for p in client.get("/api/products").json()}
    assert prods["Товар А"]["ozon_sku"] != prods["Товар А"]["wb_sku"]
    assert all(p["ozon_sku"] and p["wb_sku"] for p in prods.values())


def test_add_purchase_increases_stock(client):
    b = product_id(client, "Товар Б")
    r = client.post("/api/purchases", json={"date": "2026-12-08", "product_id": b, "qty": 10, "unit_cost": 550.5})
    assert r.status_code == 201
    k = kpi(client)
    assert k["inventory_value"] == 2800 + 5505 and k["inventory_qty"] == 14
    assert k["profit"] == 1610  # прибыль от закупки не меняется


def test_add_sale_with_expenses(client):
    b = product_id(client, "Товар Б")
    r = add_sale(client, product_id=b, qty=3, unit_price=1100, commission=330, logistics=90, advertising=60)
    assert r.status_code == 201
    sale = next(s for s in client.get("/api/sales").json() if s["id"] == r.json()["id"])
    assert (sale["revenue"], sale["cogs"], sale["expenses"], sale["profit"]) == (3300, 1800, 480, 1020)
    k = kpi(client)
    assert (k["revenue"], k["profit"], k["inventory_value"]) == (10200, 2630, 1000)


def test_kopecks_are_exact(client):
    """Цены с копейками не дают ошибок округления float."""
    a = product_id(client, "Товар А")
    client.post("/api/purchases", json={"date": "2026-12-08", "product_id": a, "qty": 3, "unit_cost": 0.1})
    for _ in range(3):
        add_sale(client, product_id=a, date="2026-12-09", unit_price=0.1, commission=0.03)
    # 1 шт. А из 03.12 по 1000 + 2 шт. по 0.1
    k = kpi(client, date_from="2026-12-09", date_to="2026-12-09")
    assert k["revenue"] == 0.3 and k["cogs"] == 1000.2 and k["expenses"] == 0.09
    assert k["profit"] == round(0.3 - 1000.2 - 0.09, 2)


def test_backdated_sale_changes_later_sales_cogs(client):
    """Продажа задним числом забирает старую дешёвую партию, и себестоимость более поздних продаж растёт."""
    a = product_id(client, "Товар А")
    assert add_sale(client, product_id=a, date="2026-12-02", unit_price=1500).status_code == 201
    cogs = {(s["date"], s["marketplace"]): s["cogs"] for s in client.get("/api/sales").json() if s["product"] == "Товар А"}
    assert cogs == {("2026-12-02", "ozon"): 800, ("2026-12-05", "ozon"): 2000, ("2026-12-06", "wb"): 1000}
    assert kpi(client)["inventory_value"] == 1800  # А закончился


def test_oversell_is_atomic(client):
    """Ошибочная продажа не оставляет следов: ни продажи, ни расходов, ни изменений FIFO."""
    a = product_id(client, "Товар А")
    before_sales = client.get("/api/sales").json()
    before_exp = client.get("/api/expenses").json()
    r = add_sale(client, product_id=a, qty=2, commission=100)
    assert r.status_code == 400 and "Недостаточно остатка «Товар А»" in r.json()["detail"]
    assert client.get("/api/sales").json() == before_sales
    assert client.get("/api/expenses").json() == before_exp
    assert kpi(client)["profit"] == 1610


def test_sale_before_any_purchase_rejected(client):
    b = product_id(client, "Товар Б")
    assert add_sale(client, product_id=b, date="2026-12-03").status_code == 400


@pytest.mark.parametrize("body,field", [
    ({"qty": 0}, "qty"),
    ({"qty": -1}, "qty"),
    ({"unit_price": -5}, "unit_price"),
    ({"marketplace": "amazon"}, "marketplace"),
    ({"date": "32.12.2026"}, "date"),
    ({"commission": -1}, "commission"),
])
def test_sale_validation(client, body, field):
    a = product_id(client, "Товар А")
    r = add_sale(client, product_id=a, **body)
    assert r.status_code == 422
    assert any(field in e["loc"] for e in r.json()["detail"])


@pytest.mark.parametrize("body", [{"qty": 0}, {"unit_cost": -1}, {"date": ""}])
def test_purchase_validation(client, body):
    a = product_id(client, "Товар А")
    payload = {"date": "2026-12-08", "product_id": a, "qty": 1, "unit_cost": 100, **body}
    assert client.post("/api/purchases", json=payload).status_code == 422


def test_unknown_product(client):
    assert client.post("/api/purchases", json={"date": "2026-12-08", "product_id": 999, "qty": 1, "unit_cost": 1}).status_code == 404
    assert add_sale(client, product_id=999).status_code == 404


def test_delete_sale_returns_stock(client):
    sale = next(s for s in client.get("/api/sales").json() if s["date"] == "2026-12-07")
    assert client.delete(f"/api/sales/{sale['id']}").status_code == 200
    k = kpi(client)
    assert (k["revenue"], k["expenses"], k["inventory_value"]) == (4500, 850, 4000)
    assert len(client.get("/api/expenses").json()) == 6  # расходы удалённой продажи тоже ушли


def test_delete_purchase_recalculates(client):
    """Удаление партии 01.12 (800) → продажа 05.12 берёт 2 шт. по 1000, продажа 06.12 — третью по 1000,
    а партия 04.12 по 1200 остаётся на складе."""
    a = product_id(client, "Товар А")
    client.post("/api/purchases", json={"date": "2026-12-04", "product_id": a, "qty": 1, "unit_cost": 1200})
    first = next(p for p in client.get("/api/purchases").json() if p["date"] == "2026-12-01")
    assert client.delete(f"/api/purchases/{first['id']}").status_code == 200
    cogs = {s["date"]: s["cogs"] for s in client.get("/api/sales").json() if s["product"] == "Товар А"}
    assert cogs == {"2026-12-05": 2000, "2026-12-06": 1000}
    assert kpi(client)["inventory_value"] == 1200 + 1800


def test_delete_purchase_that_is_needed_is_rejected(client):
    first = next(p for p in client.get("/api/purchases").json() if p["date"] == "2026-12-03")
    r = client.delete(f"/api/purchases/{first['id']}")
    assert r.status_code == 400
    assert len(client.get("/api/purchases").json()) == 3 and kpi(client)["cogs"] == 4000


def test_delete_missing(client):
    assert client.delete("/api/sales/999").status_code == 404
    assert client.delete("/api/purchases/999").status_code == 404


def test_returns_api(client):
    sale = next(s for s in client.get("/api/sales").json() if s["date"] == "2026-12-06")
    assert client.post("/api/returns", json={"date": "2026-12-08", "sale_id": sale["id"], "qty": 2}).status_code == 400
    assert client.post("/api/returns", json={"date": "2026-12-08", "sale_id": 999, "qty": 1}).status_code == 404
    assert client.post("/api/returns", json={"date": "2026-12-08", "sale_id": sale["id"], "qty": 1}).status_code == 201
    k = kpi(client, date_from="2026-12-01", date_to="2026-12-08")
    assert (k["revenue"], k["cogs"], k["inventory_value"]) == (5400, 3000, 3800)
    returned = next(s for s in client.get("/api/sales").json() if s["id"] == sale["id"])["returned"]
    assert returned == 1
    d = client.get("/api/drilldown", params={"metric": "revenue", "date_to": "2026-12-08"}).json()
    assert any(l["kind"] == "Возврат (выручка)" and l["amount"] == -1500 for l in d["lines"])


def test_add_period_expense(client):
    """Расход без привязки к продаже (например, хранение за период) попадает в товар и площадку."""
    a = product_id(client, "Товар А")
    r = client.post("/api/expenses", json={"date": "2026-12-07", "marketplace": "wb", "product_id": a, "type": "storage", "amount": 75})
    assert r.status_code == 201
    s = client.get("/api/summary").json()
    assert s["kpi"]["profit"] == 1610 - 75
    a_row = next(p for p in s["products"] if p["product"] == "Товар А")
    assert a_row["by_marketplace"]["wb"]["expenses"] == 375
    assert any(e["type"] == "storage" for e in s["expenses_by_type"])


def test_reset_restores_task_data(client):
    a = product_id(client, "Товар А")
    client.post("/api/purchases", json={"date": "2026-12-08", "product_id": a, "qty": 5, "unit_cost": 1})
    assert client.post("/api/reset").json() == {"status": "ok"}
    k = kpi(client)
    assert (k["revenue"], k["profit"], k["inventory_value"]) == (6900, 1610, 2800)


def test_app_restart_keeps_data(tmp_path):
    """Данные хранятся в БД и переживают перезапуск; повторный старт не дублирует тестовые данные."""
    from fastapi.testclient import TestClient
    from app.main import create_app
    path = str(tmp_path / "persist.db")
    c1 = TestClient(create_app(path))
    a = product_id(c1, "Товар А")
    c1.post("/api/purchases", json={"date": "2026-12-08", "product_id": a, "qty": 1, "unit_cost": 100})
    c2 = TestClient(create_app(path))
    assert len(c2.get("/api/purchases").json()) == 4
    assert kpi(c2)["profit"] == 1610


def test_openapi_docs(client):
    assert client.get("/docs").status_code == 200
    paths = client.get("/openapi.json").json()["paths"]
    for p in ["/api/summary", "/api/drilldown", "/api/sales", "/api/purchases", "/api/returns", "/api/sync/{marketplace}"]:
        assert p in paths
