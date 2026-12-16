"""Общая часть интеграций: канонические записи и идемпотентная загрузка в БД.

Каждый маркетплейс — отдельный адаптер, который превращает свой формат API
в канонические записи. Всё, что дальше (сопоставление товаров, upsert, пересчёт
FIFO, журнал загрузок), одинаково для любых площадок. Новая площадка
(Яндекс Маркет, собственный сайт) = новый адаптер, ядро не меняется.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field


@dataclass
class SaleRec:
    external_id: str
    date: str
    external_sku: str
    qty: int
    unit_price: int  # копейки


@dataclass
class ExpenseRec:
    external_id: str
    date: str
    external_sku: str
    type: str
    amount: int  # копейки, > 0
    sale_external_id: str | None = None


@dataclass
class ReturnRec:
    external_id: str
    date: str
    sale_external_id: str
    qty: int


@dataclass
class Batch:
    sales: list[SaleRec] = field(default_factory=list)
    expenses: list[ExpenseRec] = field(default_factory=list)
    returns: list[ReturnRec] = field(default_factory=list)
    raw: list[tuple[str, dict]] = field(default_factory=list)  # (external_id, payload)


class Adapter:
    code: str = ""

    def fetch(self) -> dict:
        """В проде — HTTP-запрос к API с пагинацией и ретраями. В прототипе — мок-файл."""
        raise NotImplementedError

    def parse(self, payload: dict) -> Batch:
        raise NotImplementedError


class UnknownSku(ValueError):
    pass


def load_batch(conn: sqlite3.Connection, marketplace: str, batch: Batch) -> dict:
    """Идемпотентно записывает пачку: повторная загрузка тех же операций ничего не дублирует,
    а изменённые маркетплейсом операции обновляются. Затем пересчитывается FIFO
    только по затронутым товарам. Всё в одной транзакции."""
    from .. import fifo

    stats = {"received": len(batch.sales) + len(batch.expenses) + len(batch.returns),
             "inserted": 0, "updated": 0, "unchanged": 0}
    dates = [r.date for r in (*batch.sales, *batch.expenses, *batch.returns)]
    run_id = conn.execute(
        "INSERT INTO sync_runs(marketplace, period_from, period_to, status) VALUES (?,?,?, 'running')",
        (marketplace, min(dates, default=None), max(dates, default=None)),
    ).lastrowid
    touched: set[int] = set()

    def product_for(ext_sku: str) -> int:
        row = conn.execute(
            "SELECT product_id FROM marketplace_listings WHERE marketplace = ? AND external_sku = ?",
            (marketplace, str(ext_sku)),
        ).fetchone()
        if not row:
            raise UnknownSku(f"{marketplace}: товар с внешним SKU {ext_sku} не сопоставлен с каталогом")
        return row[0]

    def sale_id_for(ext_id: str | None) -> int | None:
        if not ext_id:
            return None
        row = conn.execute(
            "SELECT id FROM sales WHERE marketplace = ? AND external_id = ?", (marketplace, ext_id)
        ).fetchone()
        return row[0] if row else None

    def count(changed: int, existed: bool):
        if not existed:
            stats["inserted"] += 1
        elif changed:
            stats["updated"] += 1
        else:
            stats["unchanged"] += 1

    try:
        for ext_id, payload in batch.raw:
            conn.execute(
                "INSERT INTO raw_api_events(sync_run_id, marketplace, external_id, payload) VALUES (?,?,?,?)",
                (run_id, marketplace, ext_id, json.dumps(payload, ensure_ascii=False)),
            )

        for s in batch.sales:
            pid = product_for(s.external_sku)
            old = conn.execute(
                "SELECT product_id, date, qty, unit_price FROM sales WHERE marketplace = ? AND external_id = ?",
                (marketplace, s.external_id),
            ).fetchone()
            new = (pid, s.date, s.qty, s.unit_price)
            if old is None:
                conn.execute(
                    "INSERT INTO sales(date, marketplace, product_id, qty, unit_price, external_id, source) "
                    "VALUES (?,?,?,?,?,?, 'api')",
                    (s.date, marketplace, pid, s.qty, s.unit_price, s.external_id),
                )
            elif tuple(old) != new:
                conn.execute(
                    "UPDATE sales SET product_id=?, date=?, qty=?, unit_price=?, updated_at=CURRENT_TIMESTAMP "
                    "WHERE marketplace = ? AND external_id = ?",
                    (*new, marketplace, s.external_id),
                )
                touched.add(old["product_id"])
            count(old is None or tuple(old) != new, old is not None)
            touched.add(pid)

        for e in batch.expenses:
            pid = product_for(e.external_sku)
            sid = sale_id_for(e.sale_external_id)
            old = conn.execute(
                "SELECT date, product_id, sale_id, type, amount FROM expenses WHERE marketplace = ? AND external_id = ?",
                (marketplace, e.external_id),
            ).fetchone()
            new = (e.date, pid, sid, e.type, e.amount)
            conn.execute(
                "INSERT INTO expenses(date, marketplace, product_id, sale_id, type, amount, external_id, source) "
                "VALUES (?,?,?,?,?,?,?, 'api') "
                "ON CONFLICT(marketplace, external_id) DO UPDATE SET "
                "date=excluded.date, product_id=excluded.product_id, sale_id=excluded.sale_id, "
                "type=excluded.type, amount=excluded.amount",
                (e.date, marketplace, pid, sid, e.type, e.amount, e.external_id),
            )
            count(old is None or tuple(old) != new, old is not None)

        for r in batch.returns:
            sid = sale_id_for(r.sale_external_id)
            if sid is None:
                raise ValueError(f"{marketplace}: возврат {r.external_id} ссылается на неизвестную продажу")
            old = conn.execute(
                "SELECT date, sale_id, qty FROM returns WHERE source = ? AND external_id = ?",
                (f"api:{marketplace}", r.external_id),
            ).fetchone()
            conn.execute(
                "INSERT INTO returns(date, sale_id, qty, external_id, source) VALUES (?,?,?,?,?) "
                "ON CONFLICT(source, external_id) DO UPDATE SET date=excluded.date, sale_id=excluded.sale_id, qty=excluded.qty",
                (r.date, sid, r.qty, r.external_id, f"api:{marketplace}"),
            )
            count(old is None or tuple(old) != (r.date, sid, r.qty), old is not None)
            touched.add(conn.execute("SELECT product_id FROM sales WHERE id = ?", (sid,)).fetchone()[0])

        fifo.rebuild(conn, sorted(touched))
        conn.execute(
            "UPDATE sync_runs SET status='ok', received=?, inserted=?, updated=?, message=? WHERE id=?",
            (stats["received"], stats["inserted"], stats["updated"], f"без изменений: {stats['unchanged']}", run_id),
        )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        conn.execute(
            "INSERT INTO sync_runs(marketplace, status, message) VALUES (?, 'error', ?)", (marketplace, str(exc))
        )
        conn.commit()
        raise
    return stats
