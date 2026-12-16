"""Случайные сценарии: сотни операций через API сверяются с независимой эталонной моделью учёта,
плюс проверяются бухгалтерские инварианты. Сиды фиксированы — тест воспроизводим."""
import random
from collections import defaultdict
from datetime import date, timedelta

import pytest

from conftest import kpi

START = date(2026, 11, 1)


class Model:
    """Простейшая независимая реализация FIFO «на бумаге»: всё в копейках, без БД."""

    def __init__(self):
        self.purchases, self.sales, self.returns, self.expenses = [], [], [], []

    def copy_with(self, kind, item):
        m = Model()
        m.purchases, m.sales, m.returns, m.expenses = (list(self.purchases), list(self.sales),
                                                       list(self.returns), list(self.expenses))
        getattr(m, kind).append(item)
        return m

    def run(self):
        """Возвращает (себестоимость по продажам, себестоимость возвратов, слои) или None, если учёт невозможен."""
        events = []
        for i, p in enumerate(self.purchases):
            events.append((p["date"], 0, i, "p", p))
        for i, r in enumerate(self.returns):
            events.append((r["date"], 1, i, "r", r))
        for i, s in enumerate(self.sales):
            events.append((s["date"], 2, i, "s", s))
        events.sort(key=lambda e: e[:3])
        stock = defaultdict(list)          # product -> [[qty, cost, date]]
        layers = []                        # все слои для оценки остатков на дату: [date, product, qty, cost, used_by]
        sale_cogs, sold_chunks, ret_cost = {}, {}, {}
        for d, _, i, kind, x in events:
            pid = x["product"] if kind != "r" else self.sales[x["sale"]]["product"]
            if kind == "p":
                layer = {"date": d, "product": pid, "qty": x["qty"], "cost": x["cost"], "out": []}
                layers.append(layer)
                stock[pid].append([x["qty"], layer])
            elif kind == "s":
                need = x["qty"]
                if need > sum(q for q, _ in stock[pid]):
                    return None
                total, chunks = 0, []
                while need:
                    q, layer = stock[pid][0]
                    take = min(q, need)
                    layer["out"].append((d, take))
                    total += take * layer["cost"]
                    chunks.append([take, layer["cost"]])
                    need -= take
                    if take == q:
                        stock[pid].pop(0)
                    else:
                        stock[pid][0][0] -= take
                sale_cogs[i], sold_chunks[i] = total, chunks
            else:
                if d < self.sales[x["sale"]]["date"]:
                    return None
                chunks = sold_chunks.get(x["sale"], [])
                left = x["qty"]
                if left > sum(q for q, _ in chunks):
                    return None
                amount = 0
                while left:
                    q, cost = chunks[-1]
                    take = min(q, left)
                    layer = {"date": d, "product": pid, "qty": take, "cost": cost, "out": []}
                    layers.append(layer)
                    stock[pid].append([take, layer])
                    amount += take * cost
                    left -= take
                    if take == q:
                        chunks.pop()
                    else:
                        chunks[-1][0] -= take
                ret_cost[i] = amount
        return sale_cogs, ret_cost, layers

    def report(self, f, t):
        sale_cogs, ret_cost, layers = self.run()
        rev = sum(s["qty"] * s["price"] for s in self.sales if f <= s["date"] <= t)
        rev -= sum(r["qty"] * self.sales[r["sale"]]["price"] for r in self.returns if f <= r["date"] <= t)
        cogs = sum(c for i, c in sale_cogs.items() if f <= self.sales[i]["date"] <= t)
        cogs -= sum(c for i, c in ret_cost.items() if f <= self.returns[i]["date"] <= t)
        exp = sum(e["amount"] for e in self.expenses if f <= e["date"] <= t)
        inv = sum((l["qty"] - sum(q for d, q in l["out"] if d <= t)) * l["cost"] for l in layers if l["date"] <= t)
        return {"revenue": rev / 100, "cogs": cogs / 100, "expenses": exp / 100,
                "profit": (rev - cogs - exp) / 100, "inventory_value": inv / 100}


def seed_model(client):
    """Тестовые данные задания в терминах модели (ID товаров и продаж берём из API)."""
    m = Model()
    for p in client.get("/api/purchases").json():
        m.purchases.append({"date": p["date"], "product": p["product_id"], "qty": p["qty"], "cost": round(p["unit_cost"] * 100)})
    sale_ids = {}
    for s in client.get("/api/sales").json():
        sale_ids[s["id"]] = len(m.sales)
        m.sales.append({"date": s["date"], "product": s["product_id"], "qty": s["qty"], "price": round(s["unit_price"] * 100)})
    for e in client.get("/api/expenses").json():
        m.expenses.append({"date": e["date"], "amount": round(e["amount"] * 100)})
    return m, sale_ids


def d(n):
    return (START + timedelta(days=n)).isoformat()


@pytest.mark.parametrize("seed", range(8))
def test_random_operations_match_reference_model(client, seed):
    rnd = random.Random(seed)
    products = [p["id"] for p in client.get("/api/products").json()]
    model, sale_ids = seed_model(client)
    accepted = rejected = 0

    for step in range(60):
        kind = rnd.choices(["purchase", "sale", "return", "expense"], weights=[4, 5, 1, 1])[0]
        pid = rnd.choice(products)
        day = d(rnd.randint(0, 60))
        if kind == "purchase":
            item = {"date": day, "product": pid, "qty": rnd.randint(1, 5), "cost": rnd.randint(1, 200000)}
            r = client.post("/api/purchases", json={"date": day, "product_id": pid, "qty": item["qty"], "unit_cost": item["cost"] / 100})
            new = model.copy_with("purchases", item)
        elif kind == "sale":
            item = {"date": day, "product": pid, "qty": rnd.randint(1, 4), "price": rnd.randint(1, 300000)}
            fee = rnd.randint(0, 20000)
            r = client.post("/api/sales", json={"date": day, "marketplace": rnd.choice(["ozon", "wb"]), "product_id": pid,
                                                "qty": item["qty"], "unit_price": item["price"] / 100, "commission": fee / 100})
            new = model.copy_with("sales", item)
            if fee:
                new.expenses.append({"date": day, "amount": fee})
        elif kind == "return":
            if not sale_ids:
                continue
            api_id = rnd.choice(list(sale_ids))
            item = {"date": day, "sale": sale_ids[api_id], "qty": rnd.randint(1, 2)}
            r = client.post("/api/returns", json={"date": day, "sale_id": api_id, "qty": item["qty"]})
            new = model.copy_with("returns", item)
        else:
            amount = rnd.randint(1, 50000)
            r = client.post("/api/expenses", json={"date": day, "marketplace": "wb", "product_id": pid, "type": "storage", "amount": amount / 100})
            new = model.copy_with("expenses", {"date": day, "amount": amount})

        feasible = new.run() is not None
        assert r.status_code == (201 if feasible else 400), (step, kind, r.json())
        if feasible:
            model = new
            accepted += 1
            if kind == "sale":
                sale_ids[r.json()["id"]] = len(model.sales) - 1
        else:
            rejected += 1

    assert accepted > 20
    # сверяем отчёты на случайных периодах
    for _ in range(10):
        a, b = sorted([rnd.randint(0, 60), rnd.randint(0, 60)])
        got = kpi(client, date_from=d(a), date_to=d(b))
        exp = model.report(d(a), d(b))
        for key, val in exp.items():
            assert got[key] == pytest.approx(val, abs=0.011), (key, d(a), d(b))
    check_invariants(client, d(0), d(60))


def check_invariants(client, f, t):
    s = client.get("/api/summary", params={"date_from": "2000-01-01", "date_to": "2100-01-01"}).json()
    k = s["kpi"]
    # 1. Остаток в штуках = закуплено − продано + возвращено
    bought = sum(p["qty"] for p in client.get("/api/purchases", params={"date_from": "2000-01-01", "date_to": "2100-01-01"}).json())
    sales = client.get("/api/sales", params={"date_from": "2000-01-01", "date_to": "2100-01-01"}).json()
    assert k["inventory_qty"] == bought - sum(x["qty"] for x in sales) + sum(x["returned"] for x in sales)
    # 2. Стоимость закупок = себестоимость проданного + стоимость остатков
    bought_value = sum(p["total"] for p in client.get("/api/purchases", params={"date_from": "2000-01-01", "date_to": "2100-01-01"}).json())
    assert bought_value == pytest.approx(k["cogs"] + k["inventory_value"], abs=0.02)
    # 3. Сумма по товарам = сумма по площадкам = итог
    for key in ("revenue", "cogs", "expenses", "profit"):
        assert sum(p[key] for p in s["products"]) == pytest.approx(k[key], abs=0.02)
        assert sum(m[key] for m in s["marketplaces"]) == pytest.approx(k[key], abs=0.02)
    # 4. Детализация совпадает с итогом
    for key in ("revenue", "cogs", "expenses", "profit"):
        dd = client.get("/api/drilldown", params={"metric": key, "date_from": f, "date_to": t}).json()
        assert dd["total"] == pytest.approx(kpi(client, date_from=f, date_to=t)[key], abs=0.02)
    # 5. Нет отрицательных остатков
    assert all(l["qty"] > 0 for p in s["inventory"]["products"] for l in p["layers"])
