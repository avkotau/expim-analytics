"""Подключение к SQLite, создание схемы, именованные SQL-запросы и начальные данные."""
from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SQL_DIR = ROOT / "sql"
DATA_DIR = ROOT / "data"
DEFAULT_DB = os.environ.get("EXPIM_DB", str(ROOT / "expim.db"))

MARKETPLACES = {"ozon": "Ozon", "wb": "Wildberries"}


def rub_to_kop(value: float | int) -> int:
    """Рубли -> копейки без ошибок float (1499.99 -> 149999)."""
    return int(round(float(value) * 100))


def connect(path: str = DEFAULT_DB) -> sqlite3.Connection:
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript((SQL_DIR / "schema.sql").read_text(encoding="utf-8"))
    conn.executemany(
        "INSERT OR IGNORE INTO marketplaces(code, name) VALUES (?, ?)", MARKETPLACES.items()
    )
    conn.commit()


def load_queries() -> dict[str, str]:
    """Разбирает sql/reports.sql на именованные запросы по маркеру `-- name: xxx`."""
    text = (SQL_DIR / "reports.sql").read_text(encoding="utf-8")
    parts = re.split(r"^-- name:\s*(\w+)\s*$", text, flags=re.M)
    return {parts[i]: parts[i + 1].strip().rstrip(";") for i in range(1, len(parts), 2)}


QUERIES = load_queries()


def reset(conn: sqlite3.Connection) -> None:
    """Полностью очищает БД и загружает тестовые данные из задания."""
    tables = [
        "fifo_allocations", "return_cost", "inventory_layers", "expenses", "returns",
        "sales", "purchases", "raw_api_events", "sync_runs", "marketplace_listings", "products",
    ]
    for t in tables:
        conn.execute(f"DELETE FROM {t}")
    conn.commit()
    seed(conn)


def seed(conn: sqlite3.Connection) -> None:
    from . import fifo
    from .integrations import sync_marketplace

    products = json.loads((DATA_DIR / "products.json").read_text(encoding="utf-8"))["products"]
    for p in products:
        cur = conn.execute("INSERT INTO products(sku, name) VALUES (?, ?)", (p["sku"], p["name"]))
        for mp, ext in p["listings"].items():
            conn.execute(
                "INSERT INTO marketplace_listings(product_id, marketplace, external_sku) VALUES (?,?,?)",
                (cur.lastrowid, mp, ext),
            )

    purchases = json.loads((DATA_DIR / "purchases.json").read_text(encoding="utf-8"))["purchases"]
    for row in purchases:
        pid = conn.execute("SELECT id FROM products WHERE sku = ?", (row["sku"],)).fetchone()["id"]
        conn.execute(
            "INSERT INTO purchases(date, product_id, qty, unit_cost, source, external_id) "
            "VALUES (?,?,?,?, 'seed', ?)",
            (row["date"], pid, row["qty"], rub_to_kop(row["unit_cost"]), row["external_id"]),
        )
    conn.commit()
    fifo.rebuild(conn)
    conn.commit()

    for mp in MARKETPLACES:
        sync_marketplace(conn, mp)


def ensure_db(conn: sqlite3.Connection) -> None:
    init_schema(conn)
    if conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
        seed(conn)
