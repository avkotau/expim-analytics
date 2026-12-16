"""Отчёты и детализация. Все суммы на выходе — в рублях."""
from __future__ import annotations

import sqlite3
from collections import defaultdict

from .db import MARKETPLACES, QUERIES

EXPENSE_TYPES = {
    "commission": "Комиссия",
    "logistics": "Логистика",
    "advertising": "Реклама",
    "storage": "Хранение",
    "penalty": "Штрафы",
    "other": "Прочее",
}


def rub(kop: int | None) -> float:
    return round((kop or 0) / 100, 2)


def _metrics(revenue: int, cogs: int, expenses: int, qty: int = 0) -> dict:
    profit = revenue - cogs - expenses
    return {
        "qty": qty,
        "revenue": rub(revenue),
        "cogs": rub(cogs),
        "expenses": rub(expenses),
        "gross_profit": rub(revenue - cogs),
        "profit": rub(profit),
        "margin": round(profit / revenue * 100, 1) if revenue else None,
    }


def pnl_rows(conn: sqlite3.Connection, date_from: str, date_to: str) -> list[sqlite3.Row]:
    return conn.execute(QUERIES["pnl_by_product_marketplace"],
                        {"date_from": date_from, "date_to": date_to}).fetchall()


def inventory(conn: sqlite3.Connection, date_to: str) -> dict:
    rows = conn.execute(QUERIES["inventory_at"], {"date_to": date_to}).fetchall()
    products: dict[int, dict] = {}
    total = 0
    for r in rows:
        if r["qty_left"] <= 0:
            continue
        p = products.setdefault(r["product_id"], {"product_id": r["product_id"], "product": r["product"],
                                                  "qty": 0, "value": 0, "layers": []})
        value = r["qty_left"] * r["unit_cost"]
        p["qty"] += r["qty_left"]
        p["value"] += value
        total += value
        p["layers"].append({"layer_id": r["layer_id"], "date": r["date"], "source": r["source_type"],
                            "qty": r["qty_left"], "unit_cost": rub(r["unit_cost"]), "value": rub(value)})
    items = sorted(products.values(), key=lambda x: -x["value"])
    for p in items:
        p["value"] = rub(p["value"])
        p["avg_cost"] = round(p["value"] / p["qty"], 2) if p["qty"] else 0
    return {"total_value": rub(total), "total_qty": sum(p["qty"] for p in items), "products": items}


def summary(conn: sqlite3.Connection, date_from: str, date_to: str) -> dict:
    rows = pnl_rows(conn, date_from, date_to)
    tot = defaultdict(int)
    by_product: dict[int, dict] = {}
    by_mp: dict[str, dict] = {}
    for r in rows:
        for k in ("revenue", "cogs", "expenses", "qty"):
            tot[k] += r[k]
        p = by_product.setdefault(r["product_id"], {"product_id": r["product_id"], "product": r["product"],
                                                    "revenue": 0, "cogs": 0, "expenses": 0, "qty": 0, "by_mp": {}})
        m = by_mp.setdefault(r["marketplace"], {"revenue": 0, "cogs": 0, "expenses": 0, "qty": 0})
        for k in ("revenue", "cogs", "expenses", "qty"):
            p[k] += r[k]
            m[k] += r[k]
        p["by_mp"][r["marketplace"]] = _metrics(r["revenue"], r["cogs"], r["expenses"], r["qty"])

    products = [
        {"product_id": p["product_id"], "product": p["product"],
         **_metrics(p["revenue"], p["cogs"], p["expenses"], p["qty"]), "by_marketplace": p["by_mp"]}
        for p in by_product.values()
    ]
    products.sort(key=lambda x: -x["profit"])
    marketplaces = [
        {"marketplace": code, "name": MARKETPLACES.get(code, code),
         **_metrics(m["revenue"], m["cogs"], m["expenses"], m["qty"])}
        for code, m in by_mp.items()
    ]
    marketplaces.sort(key=lambda x: -x["profit"])

    exp_rows = conn.execute(
        "SELECT e.marketplace, e.type, SUM(e.amount) AS amount FROM expenses e "
        "WHERE e.date BETWEEN ? AND ? GROUP BY e.marketplace, e.type",
        (date_from, date_to),
    ).fetchall()
    exp_by_type: dict[str, dict] = {}
    for r in exp_rows:
        t = exp_by_type.setdefault(r["type"], {"type": r["type"], "name": EXPENSE_TYPES.get(r["type"], r["type"]),
                                               "amount": 0, "by_marketplace": {}})
        t["amount"] += r["amount"]
        t["by_marketplace"][r["marketplace"]] = rub(r["amount"])
    expenses = sorted(exp_by_type.values(), key=lambda x: -x["amount"])
    exp_total = sum(t["amount"] for t in expenses) or 1
    for t in expenses:
        t["share"] = round(t["amount"] / exp_total * 100, 1)
        t["amount"] = rub(t["amount"])

    inv = inventory(conn, date_to)
    return {
        "period": {"from": date_from, "to": date_to},
        "kpi": {**_metrics(tot["revenue"], tot["cogs"], tot["expenses"], tot["qty"]),
                "inventory_value": inv["total_value"], "inventory_qty": inv["total_qty"]},
        "products": products,
        "marketplaces": marketplaces,
        "expenses_by_type": expenses,
        "inventory": inv,
    }


def drilldown(conn: sqlite3.Connection, metric: str, date_from: str, date_to: str,
              product_id: int | None = None, marketplace: str | None = None,
              expense_type: str | None = None) -> dict:
    """Из каких операций сложился показатель. metric: revenue | cogs | expenses | profit | inventory."""
    if metric == "inventory":
        inv = inventory(conn, date_to)
        items = [p for p in inv["products"] if product_id is None or p["product_id"] == product_id]
        lines = [
            {"date": l["date"], "kind": "Партия" if l["source"] == "purchase" else "Возврат на склад",
             "product": p["product"], "marketplace": None,
             "detail": f"{l['qty']} шт. × {l['unit_cost']:,.2f} ₽".replace(",", " "), "amount": l["value"]}
            for p in items for l in p["layers"]
        ]
        return {"metric": metric, "lines": lines, "total": round(sum(l["amount"] for l in lines), 2)}

    if metric not in ("revenue", "cogs", "expenses", "profit"):
        raise ValueError(f"Неизвестный показатель: {metric}")
    flt = ""
    params: dict = {"f": date_from, "t": date_to}
    if product_id is not None:
        flt += " AND s.product_id = :pid"
        params["pid"] = product_id
    if marketplace:
        flt += " AND s.marketplace = :mp"
        params["mp"] = marketplace

    lines: list[dict] = []

    if metric in ("revenue", "profit"):
        for r in conn.execute(
            "SELECT s.id, s.date, s.marketplace, s.qty, s.unit_price, s.external_id, p.name FROM sales s "
            f"JOIN products p ON p.id = s.product_id WHERE s.date BETWEEN :f AND :t {flt} ORDER BY s.date", params
        ):
            lines.append({"date": r["date"], "kind": "Продажа", "product": r["name"], "marketplace": r["marketplace"],
                          "sale_id": r["id"],
                          "detail": f"{r['qty']} шт. × {rub(r['unit_price']):,.0f} ₽ · {r['external_id']}".replace(",", " "),
                          "amount": rub(r["qty"] * r["unit_price"])})
        for r in conn.execute(
            "SELECT r.id, r.date, s.marketplace, r.qty, s.unit_price, p.name, s.id AS sale_id FROM returns r "
            "JOIN sales s ON s.id = r.sale_id JOIN products p ON p.id = s.product_id "
            f"WHERE r.date BETWEEN :f AND :t {flt} ORDER BY r.date", params
        ):
            lines.append({"date": r["date"], "kind": "Возврат (выручка)", "product": r["name"],
                          "marketplace": r["marketplace"], "sale_id": r["sale_id"],
                          "detail": f"{r['qty']} шт. по продаже #{r['sale_id']}",
                          "amount": -rub(r["qty"] * r["unit_price"])})

    if metric in ("cogs", "profit"):
        k = -1 if metric == "profit" else 1
        for r in conn.execute(
            "SELECT s.id AS sale_id, s.date, s.marketplace, p.name, fa.qty, fa.unit_cost, fa.amount, "
            "il.date AS layer_date, il.source_type FROM fifo_allocations fa "
            "JOIN sales s ON s.id = fa.sale_id JOIN products p ON p.id = s.product_id "
            "JOIN inventory_layers il ON il.id = fa.layer_id "
            f"WHERE s.date BETWEEN :f AND :t {flt} ORDER BY s.date, il.date", params
        ):
            src = "партии от" if r["source_type"] == "purchase" else "возврата от"
            lines.append({"date": r["date"], "kind": "Себестоимость FIFO", "product": r["name"],
                          "marketplace": r["marketplace"], "sale_id": r["sale_id"],
                          "detail": f"{r['qty']} шт. из {src} {r['layer_date']} × {rub(r['unit_cost']):,.0f} ₽".replace(",", " "),
                          "amount": k * rub(r["amount"])})
        for r in conn.execute(
            "SELECT r.date, s.marketplace, p.name, rc.amount, r.qty, s.id AS sale_id FROM returns r "
            "JOIN return_cost rc ON rc.return_id = r.id JOIN sales s ON s.id = r.sale_id "
            f"JOIN products p ON p.id = s.product_id WHERE r.date BETWEEN :f AND :t {flt}", params
        ):
            lines.append({"date": r["date"], "kind": "Возврат (себестоимость)", "product": r["name"],
                          "marketplace": r["marketplace"], "sale_id": r["sale_id"],
                          "detail": f"{r['qty']} шт. вернулись в остаток", "amount": -k * rub(r["amount"])})

    if metric in ("expenses", "profit"):
        k = -1 if metric == "profit" else 1
        eflt = flt.replace("s.product_id", "COALESCE(e.product_id, s.product_id)").replace("s.marketplace", "e.marketplace")
        if expense_type:
            eflt += " AND e.type = :et"
            params["et"] = expense_type
        for r in conn.execute(
            "SELECT e.date, e.marketplace, e.type, e.amount, e.external_id, e.sale_id, p.name FROM expenses e "
            "LEFT JOIN sales s ON s.id = e.sale_id "
            "JOIN products p ON p.id = COALESCE(e.product_id, s.product_id) "
            f"WHERE e.date BETWEEN :f AND :t {eflt} ORDER BY e.date", params
        ):
            lines.append({"date": r["date"], "kind": EXPENSE_TYPES.get(r["type"], r["type"]), "product": r["name"],
                          "marketplace": r["marketplace"], "sale_id": r["sale_id"],
                          "detail": (f"к продаже #{r['sale_id']}" if r["sale_id"] else "на товар за период")
                                    + f" · {r['external_id']}",
                          "amount": k * rub(r["amount"])})

    lines.sort(key=lambda l: (l["date"], l.get("sale_id") or 0))
    return {"metric": metric, "lines": lines, "total": round(sum(l["amount"] for l in lines), 2)}
