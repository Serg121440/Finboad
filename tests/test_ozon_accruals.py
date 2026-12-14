import pandas as pd
import pytest

from pnl import ozon
from pnl.categories import line_of


@pytest.mark.parametrize("sign", [1, -1])
def test_service_recalculation_reconciles_api_posting_with_report(sign):
    def money(amount):
        return {"amount": str(sign * amount), "currency": "RUB"}

    posting = {
        "date": "2026-12-11",
        "accrual_id": 1,
        "total_amount": money(285),
        "posting": {"products": [{
            "sku": 123,
            "quantity": 2,
            "commission": {
                "sale_price": money(246),
                "coinvestment": money(4),
                "sale_amount": money(250),
                "sale_commission": None,
                "commission": money(-15),
                "bonus": money(50),
            },
        }]},
    }
    group = "Продажи" if sign > 0 else "Возвраты"
    proceeds = "Сумма реализации" if sign > 0 else "Возврат суммы реализации"
    commission = "Вознаграждение за продажу" if sign > 0 else "Возврат вознаграждения"
    report = pd.DataFrame([
        [1, "2026-12-11", group, proceeds, 123, 2, sign * 246],
        [1, "2026-12-11", group, "Программы партнёров", 123, 2, sign * 4],
        [1, "2026-12-11", "Услуги маркетплейса и штрафы", commission, 123, 2, sign * -15],
        [1, "2026-12-11", "Услуги маркетплейса и штрафы", "Пересчёт стоимости услуг", 123, 2, sign * 50],
    ], columns=ozon.REPORT_COLUMNS.values())
    for rows in (ozon.accruals_to_ledger([posting], {}), ozon.report_to_ledger(report)):
        assert sum(row["amount"] for row in rows) == sign * 285
        assert sum(row["qty"] for row in rows) == sign * 2
        assert sum(row["amount"] for row in rows if line_of(row["category"]) == "revenue") == sign * 250
        [adjustment] = (row for row in rows if row["category"] == "service_discount")
        assert (adjustment["sku"], adjustment["amount"], adjustment["qty"]) == ("123", sign * 50, 0)

    # Old-scheme postings already include discount points in sale_amount.
    posting["posting"]["products"][0]["commission"].update(sale_commission=money(-15), sale_amount=money(300))
    legacy = ozon.accruals_to_ledger([posting], {})
    assert sum(row["amount"] for row in legacy) == sign * 285
    assert all(row["category"] != "service_discount" for row in legacy)
