"""Отчёты: эталонные цифры по каждому разрезу, SQL-запрос, фильтр периода, детализация."""
import pytest

from app import db
from conftest import kpi, product_id

ALL = {"date_from": "2026-12-01", "date_to": "2026-12-31"}


# ---------- эталон по каждой продаже и каждому разрезу ----------

def test_each_sale_matches_hand_calculation(client):
    rows = {(s["date"], s["marketplace"], s["product"]): s for s in client.get("/api/sales").json()}
    expected = {  # выручка, себестоимость FIFO, расходы, прибыль
        ("2026-12-05", "ozon", "Товар А"): (3000, 1800, 550, 650),
        ("2026-12-06", "wb", "Товар А"): (1500, 1000, 300, 200),
        ("2026-12-07", "ozon", "Товар Б"): (2400, 1200, 440, 760),
    }
    assert set(rows) == set(expected)
    for key, (rev, cogs, exp, profit) in expected.items():
        r = rows[key]
        assert (r["revenue"], r["cogs"], r["expenses"], r["profit"]) == (rev, cogs, exp, profit), key


def test_product_by_marketplace_breakdown(client):
    s = client.get("/api/summary").json()
    a = next(p for p in s["products"] if p["product"] == "Товар А")
    assert a["by_marketplace"]["ozon"]["profit"] == 650 and a["by_marketplace"]["ozon"]["margin"] == 21.7
    assert a["by_marketplace"]["wb"]["profit"] == 200 and a["by_marketplace"]["wb"]["margin"] == 13.3
    assert a["margin"] == 18.9
    b = next(p for p in s["products"] if p["product"] == "Товар Б")
    assert list(b["by_marketplace"]) == ["ozon"] and b["margin"] == 31.7


def test_marketplace_totals(client):
    mps = {m["marketplace"]: m for m in client.get("/api/summary").json()["marketplaces"]}
    assert (mps["ozon"]["revenue"], mps["ozon"]["cogs"], mps["ozon"]["expenses"], mps["ozon"]["profit"]) == (5400, 3000, 990, 1410)
    assert (mps["wb"]["revenue"], mps["wb"]["cogs"], mps["wb"]["expenses"], mps["wb"]["profit"]) == (1500, 1000, 300, 200)
    assert mps["ozon"]["margin"] == 26.1 and mps["wb"]["margin"] == 13.3


def test_expenses_by_type(client):
    ex = {e["type"]: e for e in client.get("/api/summary").json()["expenses_by_type"]}
    assert ex["commission"]["amount"] == 300 + 150 + 240
    assert ex["logistics"]["amount"] == 100 + 50 + 120
    assert ex["advertising"]["amount"] == 150 + 100 + 80
    assert ex["commission"]["by_marketplace"] == {"ozon": 540, "wb": 150}
    assert round(sum(e["share"] for e in ex.values()), 1) == 100.0
    # самая большая статья — первая (для блока «где наибольшие расходы»)
    assert client.get("/api/summary").json()["expenses_by_type"][0]["type"] == "commission"


def test_gross_profit_and_sorting(client):
    s = client.get("/api/summary").json()
    assert s["kpi"]["gross_profit"] == 6900 - 4000
    assert [p["product"] for p in s["products"]] == ["Товар А", "Товар Б"]  # по убыванию прибыли
    assert [m["marketplace"] for m in s["marketplaces"]] == ["ozon", "wb"]


def test_inventory_layers(client):
    inv = client.get("/api/summary").json()["inventory"]
    layers = {p["product"]: [(l["date"], l["qty"], l["unit_cost"]) for l in p["layers"]] for p in inv["products"]}
    assert layers == {"Товар А": [("2026-12-03", 1, 1000)], "Товар Б": [("2026-12-04", 3, 600)]}
    purchases = {p["date"]: p["qty_left"] for p in client.get("/api/purchases").json()}
    assert purchases == {"2026-12-01": 0, "2026-12-03": 1, "2026-12-04": 3}


# ---------- SQL-запрос отчётности напрямую ----------

def test_sql_report_query_directly(conn):
    rows = conn.execute(db.QUERIES["pnl_by_product_marketplace"], ALL).fetchall()
    got = {(r["product"], r["marketplace"]): (r["qty"], r["revenue"], r["cogs"], r["expenses"], r["profit"]) for r in rows}
    # в копейках
    assert got == {
        ("Товар А", "ozon"): (2, 300000, 180000, 55000, 65000),
        ("Товар А", "wb"): (1, 150000, 100000, 30000, 20000),
        ("Товар Б", "ozon"): (2, 240000, 120000, 44000, 76000),
    }
    assert [r["profit"] for r in rows] == sorted((r["profit"] for r in rows), reverse=True)


def test_sql_inventory_query_directly(conn):
    rows = conn.execute(db.QUERIES["inventory_at"], {"date_to": "2026-12-31"}).fetchall()
    assert sum(r["qty_left"] * r["unit_cost"] for r in rows) == 280000


# ---------- фильтр по периоду ----------

@pytest.mark.parametrize("date_from,date_to,revenue,profit", [
    ("2026-12-05", "2026-12-05", 3000, 650),
    ("2026-12-06", "2026-12-06", 1500, 200),
    ("2026-12-06", "2026-12-07", 3900, 960),
    ("2026-12-01", "2026-12-04", 0, 0),
    ("2026-12-08", "2026-12-31", 0, 0),
    ("2026-11-01", "2026-12-31", 6900, 1610),
])
def test_period_filter(client, date_from, date_to, revenue, profit):
    k = kpi(client, date_from=date_from, date_to=date_to)
    assert (k["revenue"], k["profit"]) == (revenue, profit)


@pytest.mark.parametrize("date_to,value", [
    ("2026-11-30", 0),          # ещё ничего не закуплено
    ("2026-12-01", 800),        # 1 шт. А × 800
    ("2026-12-03", 3800),       # 800 + 3000
    ("2026-12-04", 6800),       # + Б 5 × 600
    ("2026-12-05", 5000),       # продано 2 А (800 + 1000)
    ("2026-12-06", 4000),       # продано 1 А (1000)
    ("2026-12-07", 2800),       # продано 2 Б (1200)
])
def test_inventory_value_at_end_of_period(client, date_to, value):
    assert kpi(client, date_from="2026-11-01", date_to=date_to)["inventory_value"] == value


def test_default_period_covers_all_data(client):
    s = client.get("/api/summary").json()
    assert s["period"] == {"from": "2026-12-01", "to": "2026-12-07"}


def test_lists_respect_period(client):
    p = {"date_from": "2026-12-06", "date_to": "2026-12-07"}
    assert len(client.get("/api/sales", params=p).json()) == 2
    assert len(client.get("/api/purchases", params=p).json()) == 0
    assert len(client.get("/api/expenses", params=p).json()) == 6


def test_margin_is_none_without_revenue(client):
    assert kpi(client, date_from="2026-12-01", date_to="2026-12-02")["margin"] is None


# ---------- детализация: каждая цифра раскладывается на операции ----------

METRICS = ["revenue", "cogs", "expenses", "profit"]


@pytest.mark.parametrize("metric", METRICS)
def test_drilldown_total_equals_kpi(client, metric):
    d = client.get("/api/drilldown", params={"metric": metric}).json()
    assert d["total"] == kpi(client)[metric]
    assert round(sum(l["amount"] for l in d["lines"]), 2) == d["total"]


@pytest.mark.parametrize("metric", METRICS)
def test_drilldown_per_product_and_marketplace(client, metric):
    s = client.get("/api/summary").json()
    for p in s["products"]:
        d = client.get("/api/drilldown", params={"metric": metric, "product_id": p["product_id"]}).json()
        assert d["total"] == p[metric], (metric, p["product"])
        for mp, m in p["by_marketplace"].items():
            d = client.get("/api/drilldown", params={"metric": metric, "product_id": p["product_id"], "marketplace": mp}).json()
            assert d["total"] == m[metric], (metric, p["product"], mp)
    for m in s["marketplaces"]:
        d = client.get("/api/drilldown", params={"metric": metric, "marketplace": m["marketplace"]}).json()
        assert d["total"] == m[metric]


def test_drilldown_by_expense_type(client):
    for e in client.get("/api/summary").json()["expenses_by_type"]:
        d = client.get("/api/drilldown", params={"metric": "expenses", "expense_type": e["type"]}).json()
        assert d["total"] == e["amount"] and len(d["lines"]) == 3


def test_drilldown_cogs_shows_lots(client):
    a = product_id(client, "Товар А")
    d = client.get("/api/drilldown", params={"metric": "cogs", "product_id": a, "marketplace": "ozon"}).json()
    details = [l["detail"] for l in d["lines"]]
    assert any("2026-12-01" in x and "800" in x for x in details)
    assert any("2026-12-03" in x and "1 000" in x for x in details)


def test_drilldown_inventory(client):
    d = client.get("/api/drilldown", params={"metric": "inventory"}).json()
    assert d["total"] == 2800 and len(d["lines"]) == 2
    b = product_id(client, "Товар Б")
    assert client.get("/api/drilldown", params={"metric": "inventory", "product_id": b}).json()["total"] == 1800


def test_drilldown_respects_period(client):
    d = client.get("/api/drilldown", params={"metric": "profit", "date_from": "2026-12-06", "date_to": "2026-12-06"}).json()
    assert d["total"] == 200 and {l["date"] for l in d["lines"]} == {"2026-12-06"}


def test_drilldown_unknown_metric(client):
    assert client.get("/api/drilldown", params={"metric": "nonsense"}).status_code == 400
