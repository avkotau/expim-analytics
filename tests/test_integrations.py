"""Интеграции Ozon/WB: разбор ответов API, сопоставление ID, идемпотентность, корректировки, ошибки."""
import copy
import json

import pytest

from app.db import DATA_DIR
from app.integrations import ADAPTERS, sync_marketplace
from conftest import kpi


def mock(name):
    return json.loads((DATA_DIR / f"mock_{name}.json").read_text(encoding="utf-8"))


def test_ozon_parser():
    b = ADAPTERS["ozon"].parse(mock("ozon"))
    assert [(s.external_id, s.date, s.qty, s.unit_price) for s in b.sales] == [
        ("0123456789-0001-1", "2026-12-05", 2, 150000), ("0123456789-0002-1", "2026-12-07", 2, 120000)]
    assert sorted((e.type, e.amount) for e in b.expenses) == sorted([
        ("commission", 30000), ("logistics", 10000), ("commission", 24000), ("logistics", 12000),
        ("advertising", 15000), ("advertising", 8000)])
    assert all(e.amount > 0 for e in b.expenses)  # в API расходы отрицательные, у нас положительные
    assert len(b.raw) == 4


def test_wb_parser():
    b = ADAPTERS["wb"].parse(mock("wb"))
    assert [(s.external_id, s.qty, s.unit_price) for s in b.sales] == [("wb-srid-6b1f0c7e", 1, 150000)]
    assert sorted((e.type, e.amount) for e in b.expenses) == [("advertising", 10000), ("commission", 15000), ("logistics", 5000)]


def test_same_product_different_ids_on_marketplaces(client):
    """Товар А на Ozon (1489327501) и на WB (212345678) — один внутренний товар."""
    a = next(p for p in client.get("/api/summary").json()["products"] if p["product"] == "Товар А")
    assert set(a["by_marketplace"]) == {"ozon", "wb"}


def test_repeat_sync_is_idempotent(client, conn):
    counts = lambda: [conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("sales", "expenses", "returns")]
    before = counts()
    for _ in range(3):
        for mp in ("ozon", "wb"):
            st = client.post(f"/api/sync/{mp}").json()
            assert st["inserted"] == 0 and st["updated"] == 0 and st["unchanged"] == st["received"]
    assert counts() == before
    assert kpi(client)["profit"] == 1610


def test_correction_of_expense(conn, client):
    """Ozon пересчитал комиссию задним числом: расход обновляется, прибыль меняется."""
    p = mock("ozon")
    p["result"]["operations"][0]["sale_commission"] = -350
    st = sync_marketplace(conn, "ozon", p)
    assert st["updated"] == 1 and st["inserted"] == 0
    assert kpi(client)["profit"] == 1560


def test_correction_of_quantity_recalculates_fifo(conn, client):
    """Ozon исправил количество в продаже 05.12 с 2 на 1 → себестоимость и остатки пересчитаны."""
    p = mock("ozon")
    op = p["result"]["operations"][0]
    op["items"][0]["quantity"] = 1
    op["accruals_for_sale"] = 1500
    sync_marketplace(conn, "ozon", p)
    cogs = {(s["date"], s["marketplace"]): s["cogs"] for s in client.get("/api/sales").json()}
    assert cogs[("2026-12-05", "ozon")] == 800
    assert cogs[("2026-12-06", "wb")] == 1000
    assert kpi(client)["inventory_value"] == 2000 + 1800


def test_new_operations_are_inserted(conn, client):
    p = mock("wb")
    row = copy.deepcopy(p["report"][0])
    row.update(rrd_id=7000000002, srid="wb-srid-new", sale_dt="2026-12-08T10:00:00", nm_id=212349999,
               retail_price_withdisc_rub=1300, ppvz_sales_commission=130, delivery_rub=60)
    p["report"].append(row)
    st = sync_marketplace(conn, "wb", p)
    assert st["inserted"] == 3  # продажа + комиссия + логистика
    k = kpi(client)
    assert k["revenue"] == 6900 + 1300 and k["profit"] == 1610 + 1300 - 600 - 190


def test_ozon_return_operation(conn, client):
    p = mock("ozon")
    p["result"]["operations"].append({
        "operation_id": 900000010, "operation_type": "ClientReturnAgentOperation",
        "operation_date": "2026-12-09 10:00:00", "posting": {"posting_number": "0123456789-0002-1"},
        "items": [{"sku": 1489327777, "quantity": 1}]})
    sync_marketplace(conn, "ozon", p)
    k = kpi(client, date_from="2026-12-01", date_to="2026-12-09")
    assert (k["revenue"], k["cogs"], k["inventory_value"]) == (6900 - 1200, 4000 - 600, 2800 + 600)
    # повторная загрузка не дублирует возврат
    sync_marketplace(conn, "ozon", p)
    assert conn.execute("SELECT COUNT(*) FROM returns").fetchone()[0] == 1


def test_wb_return_operation(conn, client):
    p = mock("wb")
    p["report"].append({**p["report"][0], "rrd_id": 7000000099, "doc_type_name": "Возврат", "sale_dt": "2026-12-10T10:00:00"})
    sync_marketplace(conn, "wb", p)
    k = kpi(client, date_from="2026-12-01", date_to="2026-12-10")
    assert k["revenue"] == 5400 and k["inventory_value"] == 3800


def test_unknown_sku_rolls_back_and_is_logged(conn, client):
    p = mock("ozon")
    p["result"]["operations"][0]["items"][0]["sku"] = 555
    p["result"]["operations"][0]["sale_commission"] = -999  # не должно примениться
    with pytest.raises(ValueError, match="не сопоставлен"):
        sync_marketplace(conn, "ozon", p)
    assert kpi(client)["profit"] == 1610
    last = client.get("/api/sync-runs").json()[0]
    assert last["status"] == "error" and "555" in last["message"]


def test_sync_endpoint_errors(client):
    assert client.post("/api/sync/amazon").status_code == 404


def test_sync_log_and_raw_events(client, conn):
    client.post("/api/sync/ozon")
    runs = client.get("/api/sync-runs").json()
    assert runs[0]["marketplace"] == "ozon" and runs[0]["status"] == "ok"
    assert runs[0]["period_from"] == "2026-12-05" and runs[0]["period_to"] == "2026-12-07"
    raw = conn.execute("SELECT payload FROM raw_api_events WHERE marketplace='ozon' LIMIT 1").fetchone()[0]
    assert "operation_id" in json.loads(raw)
