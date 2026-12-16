"""Ключевые сценарии из текста задания: эталонные цифры, FIFO, пересчёт, идемпотентность загрузки."""
from conftest import product_id


def sale_cogs(client):
    return {(s["product"], s["marketplace"], s["date"]): s["cogs"] for s in client.get("/api/sales").json()}


def test_reference_numbers_from_task(client):
    """«Золотые» цифры, посчитанные вручную по тестовым данным задания."""
    s = client.get("/api/summary").json()
    k = s["kpi"]
    assert (k["revenue"], k["cogs"], k["expenses"], k["profit"]) == (6900, 4000, 1290, 1610)
    assert k["margin"] == 23.3
    assert k["inventory_value"] == 2800 and k["inventory_qty"] == 4  # A: 1×1000, Б: 3×600

    by_product = {p["product"]: p["profit"] for p in s["products"]}
    assert by_product == {"Товар А": 850, "Товар Б": 760}
    by_mp = {m["marketplace"]: m["profit"] for m in s["marketplaces"]}
    assert by_mp == {"ozon": 1410, "wb": 200}


def test_fifo_takes_oldest_lots_first(client):
    """Продажа 2 шт. А 05.12 съедает партию 01.12 (800) и 1 шт. из партии 03.12 (1000)."""
    cogs = sale_cogs(client)
    assert cogs[("Товар А", "ozon", "2026-12-05")] == 1800
    assert cogs[("Товар А", "wb", "2026-12-06")] == 1000
    assert cogs[("Товар Б", "ozon", "2026-12-07")] == 1200

    d = client.get("/api/drilldown", params={"metric": "cogs"}).json()
    assert d["total"] == 4000
    assert len(d["lines"]) == 4  # по одной строке на каждый задействованный слой


def test_backdated_purchase_recalculates_cogs(client):
    """Поступление задним числом меняет себестоимость уже прошедших продаж."""
    a = product_id(client, "Товар А")
    r = client.post("/api/purchases", json={"date": "2026-12-02", "product_id": a, "qty": 1, "unit_cost": 500})
    assert r.status_code == 201
    cogs = sale_cogs(client)
    assert cogs[("Товар А", "ozon", "2026-12-05")] == 800 + 500
    assert cogs[("Товар А", "wb", "2026-12-06")] == 1000
    k = client.get("/api/summary").json()["kpi"]
    assert k["cogs"] == 3500 and k["profit"] == 2110
    assert k["inventory_value"] == 3800  # А: 2 × 1000, Б: 3 × 600


def test_new_sale_is_recalculated_and_oversell_rejected(client):
    """Новая продажа сразу попадает в отчёт; продать больше остатка нельзя, БД не меняется."""
    a = product_id(client, "Товар А")
    ok = client.post("/api/sales", json={"date": "2026-12-08", "marketplace": "wb", "product_id": a, "qty": 1,
                                         "unit_price": 1600, "commission": 160, "logistics": 50})
    assert ok.status_code == 201
    k = client.get("/api/summary").json()["kpi"]
    assert k["revenue"] == 8500 and k["cogs"] == 5000 and k["expenses"] == 1500
    assert k["inventory_value"] == 1800  # А закончился

    bad = client.post("/api/sales", json={"date": "2026-12-09", "marketplace": "ozon", "product_id": a,
                                          "qty": 1, "unit_price": 1500})
    assert bad.status_code == 400 and "Недостаточно остатка" in bad.json()["detail"]
    assert client.get("/api/summary").json()["kpi"]["revenue"] == 8500


def test_marketplace_sync_is_idempotent(client):
    """Повторная загрузка тех же операций из API не дублирует данные."""
    for mp in ("ozon", "wb"):
        stats = client.post(f"/api/sync/{mp}").json()
        assert stats["inserted"] == 0 and stats["updated"] == 0
    assert client.get("/api/summary").json()["kpi"]["profit"] == 1610


def test_return_puts_goods_back_at_original_cost(client):
    """Возврат 1 шт. из продажи 05.12 сторнирует выручку и возвращает штуку по её себестоимости (1000)."""
    sale = next(s for s in client.get("/api/sales").json() if s["date"] == "2026-12-05")
    r = client.post("/api/returns", json={"date": "2026-12-09", "sale_id": sale["id"], "qty": 1})
    assert r.status_code == 201
    k = client.get("/api/summary", params={"date_from": "2026-12-01", "date_to": "2026-12-09"}).json()["kpi"]
    assert k["revenue"] == 6900 - 1500
    assert k["cogs"] == 4000 - 1000
    assert k["inventory_value"] == 2800 + 1000


def test_marketplace_correction_updates_existing_operation(client):
    """Маркетплейс задним числом изменил операцию (цену продажи): запись обновляется, а не дублируется."""
    import copy, json
    from app.db import DATA_DIR
    from app.integrations import sync_marketplace

    payload = json.loads((DATA_DIR / "mock_wb.json").read_text(encoding="utf-8"))
    fixed = copy.deepcopy(payload)
    fixed["report"][0]["retail_price_withdisc_rub"] = 1400
    stats = sync_marketplace(client.app.state.conn, "wb", fixed)
    assert stats["inserted"] == 0 and stats["updated"] == 1
    sales = client.get("/api/sales").json()
    assert len(sales) == 3
    assert client.get("/api/summary").json()["kpi"]["revenue"] == 6800
