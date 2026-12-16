"""HTTP API и раздача фронтенда."""
from __future__ import annotations

import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import date as Date
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import db, fifo, reports
from .integrations import ADAPTERS, sync_marketplace

STATIC = Path(__file__).resolve().parent / "static"
Marketplace = Literal["ozon", "wb"]
ExpenseType = Literal["commission", "logistics", "advertising", "storage", "penalty", "other"]


class PurchaseIn(BaseModel):
    date: Date
    product_id: int
    qty: int = Field(gt=0)
    unit_cost: float = Field(ge=0, description="руб. за единицу")
    supplier: Optional[str] = None


class SaleIn(BaseModel):
    date: Date
    marketplace: Marketplace
    product_id: int
    qty: int = Field(gt=0)
    unit_price: float = Field(ge=0, description="руб. за единицу")
    commission: float = Field(0, ge=0)
    logistics: float = Field(0, ge=0)
    advertising: float = Field(0, ge=0)


class ReturnIn(BaseModel):
    date: Date
    sale_id: int
    qty: int = Field(gt=0)


class ExpenseIn(BaseModel):
    date: Date
    marketplace: Marketplace
    product_id: int
    type: ExpenseType
    amount: float = Field(gt=0)
    sale_id: Optional[int] = None


def create_app(db_path: str = db.DEFAULT_DB) -> FastAPI:
    app = FastAPI(title="EXPIM — управленческая аналитика", version="0.1.0")
    conn = db.connect(db_path)
    db.ensure_db(conn)
    lock = threading.Lock()
    app.state.conn = conn
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @contextmanager
    def tx():
        """Транзакция записи: операция + пересчёт FIFO атомарны. Ошибка учёта -> 400 и откат."""
        with lock:
            try:
                yield conn
                conn.commit()
            except fifo.FifoError as e:
                conn.rollback()
                raise HTTPException(400, str(e))
            except sqlite3.IntegrityError as e:
                conn.rollback()
                raise HTTPException(400, f"Ошибка целостности данных: {e}")
            except Exception:
                conn.rollback()
                raise

    def period(date_from: Optional[str], date_to: Optional[str]) -> tuple[str, str]:
        row = conn.execute(
            "SELECT MIN(d), MAX(d) FROM (SELECT date d FROM purchases UNION ALL SELECT date FROM sales "
            "UNION ALL SELECT date FROM expenses UNION ALL SELECT date FROM returns)"
        ).fetchone()
        today = Date.today().isoformat()
        return date_from or row[0] or today, date_to or row[1] or today

    def product_exists(pid: int):
        if not conn.execute("SELECT 1 FROM products WHERE id = ?", (pid,)).fetchone():
            raise HTTPException(404, f"Товар {pid} не найден")

    # ---------- чтение ----------

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/health")
    def health():
        return {"status": "ok"}

    @app.get("/api/summary")
    def summary(date_from: Optional[str] = None, date_to: Optional[str] = None):
        f, t = period(date_from, date_to)
        return reports.summary(conn, f, t)

    @app.get("/api/drilldown")
    def drilldown(metric: str, date_from: Optional[str] = None, date_to: Optional[str] = None,
                  product_id: Optional[int] = None, marketplace: Optional[str] = None,
                  expense_type: Optional[str] = None):
        f, t = period(date_from, date_to)
        try:
            return reports.drilldown(conn, metric, f, t, product_id, marketplace, expense_type)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/products")
    def products():
        rows = conn.execute(
            "SELECT p.id, p.sku, p.name, "
            "(SELECT external_sku FROM marketplace_listings WHERE product_id=p.id AND marketplace='ozon') AS ozon_sku, "
            "(SELECT external_sku FROM marketplace_listings WHERE product_id=p.id AND marketplace='wb') AS wb_sku "
            "FROM products p ORDER BY p.name"
        ).fetchall()
        return [dict(r) for r in rows]

    @app.get("/api/purchases")
    def purchases(date_from: Optional[str] = None, date_to: Optional[str] = None):
        f, t = period(date_from, date_to)
        rows = conn.execute(
            "SELECT pu.id, pu.date, p.name AS product, pu.product_id, pu.qty, pu.unit_cost, pu.source, "
            "pu.qty - COALESCE((SELECT SUM(fa.qty) FROM fifo_allocations fa JOIN inventory_layers il "
            "  ON il.id = fa.layer_id WHERE il.source_type='purchase' AND il.source_id = pu.id), 0) AS qty_left "
            "FROM purchases pu JOIN products p ON p.id = pu.product_id "
            "WHERE pu.date BETWEEN ? AND ? ORDER BY pu.date, pu.id", (f, t)
        ).fetchall()
        return [{**dict(r), "unit_cost": reports.rub(r["unit_cost"]),
                 "total": reports.rub(r["qty"] * r["unit_cost"])} for r in rows]

    @app.get("/api/sales")
    def sales(date_from: Optional[str] = None, date_to: Optional[str] = None):
        f, t = period(date_from, date_to)
        rows = conn.execute(
            "SELECT s.id, s.date, s.marketplace, p.name AS product, s.product_id, s.qty, s.unit_price, "
            "s.external_id, s.source, "
            "COALESCE((SELECT SUM(amount) FROM fifo_allocations WHERE sale_id = s.id), 0) AS cogs, "
            "COALESCE((SELECT SUM(amount) FROM expenses WHERE sale_id = s.id), 0) AS expenses, "
            "COALESCE((SELECT SUM(qty) FROM returns WHERE sale_id = s.id), 0) AS returned "
            "FROM sales s JOIN products p ON p.id = s.product_id "
            "WHERE s.date BETWEEN ? AND ? ORDER BY s.date, s.id", (f, t)
        ).fetchall()
        out = []
        for r in rows:
            revenue = r["qty"] * r["unit_price"]
            out.append({**dict(r), "unit_price": reports.rub(r["unit_price"]), "revenue": reports.rub(revenue),
                        "cogs": reports.rub(r["cogs"]), "expenses": reports.rub(r["expenses"]),
                        "profit": reports.rub(revenue - r["cogs"] - r["expenses"])})
        return out

    @app.get("/api/expenses")
    def expenses(date_from: Optional[str] = None, date_to: Optional[str] = None):
        f, t = period(date_from, date_to)
        rows = conn.execute(
            "SELECT e.id, e.date, e.marketplace, e.type, e.amount, e.sale_id, e.external_id, p.name AS product "
            "FROM expenses e LEFT JOIN products p ON p.id = e.product_id "
            "WHERE e.date BETWEEN ? AND ? ORDER BY e.date, e.id", (f, t)
        ).fetchall()
        return [{**dict(r), "amount": reports.rub(r["amount"]),
                 "type_name": reports.EXPENSE_TYPES.get(r["type"], r["type"])} for r in rows]

    @app.get("/api/sync-runs")
    def sync_runs():
        return [dict(r) for r in conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 20")]

    # ---------- запись ----------

    @app.post("/api/purchases", status_code=201)
    def add_purchase(body: PurchaseIn):
        product_exists(body.product_id)
        with tx():
            cur = conn.execute(
                "INSERT INTO purchases(date, product_id, qty, unit_cost, supplier, source, external_id) "
                "VALUES (?,?,?,?,?, 'manual', ?)",
                (body.date.isoformat(), body.product_id, body.qty, db.rub_to_kop(body.unit_cost),
                 body.supplier, f"manual-{uuid.uuid4().hex[:8]}"),
            )
            fifo.rebuild(conn, [body.product_id])
        return {"id": cur.lastrowid}

    @app.post("/api/sales", status_code=201)
    def add_sale(body: SaleIn):
        product_exists(body.product_id)
        d = body.date.isoformat()
        with tx():
            ext = f"manual-{uuid.uuid4().hex[:8]}"
            cur = conn.execute(
                "INSERT INTO sales(date, marketplace, product_id, qty, unit_price, external_id, source) "
                "VALUES (?,?,?,?,?,?, 'manual')",
                (d, body.marketplace, body.product_id, body.qty, db.rub_to_kop(body.unit_price), ext),
            )
            sale_id = cur.lastrowid
            for typ in ("commission", "logistics", "advertising"):
                amount = getattr(body, typ)
                if amount:
                    conn.execute(
                        "INSERT INTO expenses(date, marketplace, product_id, sale_id, type, amount, external_id) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (d, body.marketplace, body.product_id, sale_id, typ, db.rub_to_kop(amount), f"{ext}:{typ}"),
                    )
            fifo.rebuild(conn, [body.product_id])
        return {"id": sale_id}

    @app.post("/api/returns", status_code=201)
    def add_return(body: ReturnIn):
        sale = conn.execute("SELECT product_id FROM sales WHERE id = ?", (body.sale_id,)).fetchone()
        if not sale:
            raise HTTPException(404, f"Продажа {body.sale_id} не найдена")
        with tx():
            cur = conn.execute(
                "INSERT INTO returns(date, sale_id, qty, external_id) VALUES (?,?,?,?)",
                (body.date.isoformat(), body.sale_id, body.qty, f"manual-{uuid.uuid4().hex[:8]}"),
            )
            fifo.rebuild(conn, [sale["product_id"]])
        return {"id": cur.lastrowid}

    @app.post("/api/expenses", status_code=201)
    def add_expense(body: ExpenseIn):
        product_exists(body.product_id)
        with tx():
            cur = conn.execute(
                "INSERT INTO expenses(date, marketplace, product_id, sale_id, type, amount, external_id) "
                "VALUES (?,?,?,?,?,?,?)",
                (body.date.isoformat(), body.marketplace, body.product_id, body.sale_id, body.type,
                 db.rub_to_kop(body.amount), f"manual-{uuid.uuid4().hex[:8]}"),
            )
        return {"id": cur.lastrowid}

    @app.delete("/api/purchases/{purchase_id}")
    def delete_purchase(purchase_id: int):
        row = conn.execute("SELECT product_id FROM purchases WHERE id = ?", (purchase_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Поступление не найдено")
        with tx():
            conn.execute("DELETE FROM fifo_allocations WHERE layer_id IN (SELECT id FROM inventory_layers "
                         "WHERE source_type='purchase' AND source_id = ?)", (purchase_id,))
            conn.execute("DELETE FROM inventory_layers WHERE source_type='purchase' AND source_id = ?", (purchase_id,))
            conn.execute("DELETE FROM purchases WHERE id = ?", (purchase_id,))
            fifo.rebuild(conn, [row["product_id"]])  # если без партии продажи не покрыты — откат
        return {"deleted": purchase_id}

    @app.delete("/api/sales/{sale_id}")
    def delete_sale(sale_id: int):
        row = conn.execute("SELECT product_id FROM sales WHERE id = ?", (sale_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Продажа не найдена")
        with tx():
            conn.execute("DELETE FROM fifo_allocations WHERE sale_id = ?", (sale_id,))
            conn.execute("DELETE FROM return_cost WHERE return_id IN (SELECT id FROM returns WHERE sale_id = ?)", (sale_id,))
            conn.execute("DELETE FROM returns WHERE sale_id = ?", (sale_id,))
            conn.execute("DELETE FROM expenses WHERE sale_id = ?", (sale_id,))
            conn.execute("DELETE FROM sales WHERE id = ?", (sale_id,))
            fifo.rebuild(conn, [row["product_id"]])
        return {"deleted": sale_id}

    @app.post("/api/sync/{marketplace}")
    def sync(marketplace: str):
        """Имитация загрузки из API маркетплейса. Повторный вызов ничего не дублирует."""
        if marketplace not in ADAPTERS:
            raise HTTPException(404, "Неизвестная площадка")
        with lock:
            try:
                return sync_marketplace(conn, marketplace)
            except (fifo.FifoError, ValueError) as e:
                raise HTTPException(400, str(e))

    @app.post("/api/reset")
    def reset():
        """Вернуть исходные тестовые данные из задания."""
        with lock:
            db.reset(conn)
        return {"status": "ok"}

    return app


app = create_app()
