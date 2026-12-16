"""Адаптер Ozon Seller API (финансовые операции). В прототипе читает мок-ответ из data/mock_ozon.json."""
import json

from ..db import DATA_DIR, rub_to_kop
from .base import Adapter, Batch, ExpenseRec, ReturnRec, SaleRec

SERVICE_TYPES = {
    "MarketplaceServiceItemDirectFlowLogistic": "logistics",
    "MarketplaceServiceItemReturnFlowLogistic": "logistics",
    "MarketplaceServiceItemDelivToCustomer": "logistics",
    "MarketplaceServiceStorage": "storage",
}


class OzonAdapter(Adapter):
    code = "ozon"

    def fetch(self) -> dict:
        # Прод: POST https://api-seller.ozon.ru/v3/finance/transaction/list
        # c Client-Id/Api-Key, окном дат и постраничной загрузкой.
        return json.loads((DATA_DIR / "mock_ozon.json").read_text(encoding="utf-8"))

    def parse(self, payload: dict) -> Batch:
        b = Batch()
        for op in payload["result"]["operations"]:
            op_id = str(op["operation_id"])
            date = op["operation_date"][:10]
            posting = op.get("posting", {}).get("posting_number")
            item = op["items"][0]
            sku = str(item["sku"])
            b.raw.append((op_id, op))
            kind = op["operation_type"]

            if kind == "OperationAgentDeliveredToCustomer":
                qty = int(item.get("quantity", 1))
                b.sales.append(SaleRec(posting, date, sku, qty, rub_to_kop(op["accruals_for_sale"]) // qty))
                if op.get("sale_commission"):
                    b.expenses.append(ExpenseRec(f"{op_id}:commission", date, sku, "commission",
                                                 -rub_to_kop(op["sale_commission"]), posting))
                for svc in op.get("services", []):
                    b.expenses.append(ExpenseRec(f"{op_id}:{svc['name']}", date, sku,
                                                 SERVICE_TYPES.get(svc["name"], "other"),
                                                 -rub_to_kop(svc["price"]), posting))
            elif kind == "OperationMarketplacePromotion":
                b.expenses.append(ExpenseRec(op_id, date, sku, "advertising", -rub_to_kop(op["amount"]), posting))
            elif kind == "ClientReturnAgentOperation":
                b.returns.append(ReturnRec(op_id, date, posting, int(item.get("quantity", 1))))
            # прочие типы операций в проде пишутся в raw_api_events и попадают в отчёт «нераспознанные»
        return b
