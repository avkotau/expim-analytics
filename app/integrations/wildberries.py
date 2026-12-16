"""Адаптер Wildberries (отчёт реализации + реклама). В прототипе читает data/mock_wb.json."""
import json

from ..db import DATA_DIR, rub_to_kop
from .base import Adapter, Batch, ExpenseRec, ReturnRec, SaleRec


class WildberriesAdapter(Adapter):
    code = "wb"

    def fetch(self) -> dict:
        # Прод: GET https://statistics-api.wildberries.ru/api/v5/supplier/reportDetailByPeriod
        # (пагинация по rrdid) + API рекламы.
        return json.loads((DATA_DIR / "mock_wb.json").read_text(encoding="utf-8"))

    def parse(self, payload: dict) -> Batch:
        b = Batch()
        for row in payload.get("report", []):
            rrd = str(row["rrd_id"])
            date = row["sale_dt"][:10]
            sku = str(row["nm_id"])
            srid = row["srid"]
            qty = int(row["quantity"])
            b.raw.append((rrd, row))
            if row["doc_type_name"] == "Продажа":
                b.sales.append(SaleRec(srid, date, sku, qty, rub_to_kop(row["retail_price_withdisc_rub"])))
                if row.get("ppvz_sales_commission"):
                    b.expenses.append(ExpenseRec(f"{rrd}:commission", date, sku, "commission",
                                                 rub_to_kop(row["ppvz_sales_commission"]), srid))
                if row.get("delivery_rub"):
                    b.expenses.append(ExpenseRec(f"{rrd}:logistics", date, sku, "logistics",
                                                 rub_to_kop(row["delivery_rub"]), srid))
            elif row["doc_type_name"] == "Возврат":
                # у возврата WB тот же srid, что у исходной продажи
                b.returns.append(ReturnRec(rrd, date, srid, qty))
        for adv in payload.get("advertising", []):
            b.raw.append((adv["adv_id"], adv))
            b.expenses.append(ExpenseRec(adv["adv_id"], adv["date"], str(adv["nm_id"]), "advertising",
                                         rub_to_kop(adv["sum"]), adv.get("srid")))
        return b
