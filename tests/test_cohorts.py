from datetime import date

import pandas as pd
import pytest

from pnl.cohorts import weekly_cohorts
from pnl.engine import Data


def _data(orders, ledger):
    orders = pd.DataFrame(orders, columns=["date", "posting", "sku", "qty", "status"]).assign(cabinet_id=1)
    orders["cancelled"] = orders["status"].eq("cancelled")
    ledger = pd.DataFrame(ledger, columns=["date", "posting", "sku", "category", "qty", "amount"])
    ledger = ledger.assign(cabinet_id=1)
    products = pd.DataFrame([(1, "A", "A")], columns=["cabinet_id", "sku", "article"])
    costs = pd.DataFrame([("A", 1, date(2026, 1, 1), 60)], columns=["article", "cabinet_id", "valid_from", "cost"])
    empty = pd.DataFrame()
    return Data(empty, empty, empty, ledger, empty, empty, orders, products, costs, empty)


def test_orders_keep_later_sales_returns_and_attached_costs_without_forecasting_twice():
    d = _data([
        (date(2026, 11, 5), "old", "A", 10, "delivered"),
        (date(2026, 12, 3), "partial", "A", 2, "delivered"),
        (date(2026, 12, 4), "transit", "A", 3, "delivering"),
        (date(2026, 12, 4), "cancelled", "A", 1, "cancelled"),
        (date(2026, 12, 4), "other-cab", "A", 1, "delivered"),
    ], [
        (date(2026, 11, 10), "old", "A", "sale", 8, 3200),
        (date(2026, 11, 13), "old", "A", "return", -2, -800),
        (date(2026, 12, 8), "partial", "A", "sale", 1, 200),
        (date(2026, 12, 9), "partial", "A", "return", -1, -200),
        (date(2026, 12, 8), "partial", "A", "logistics", 0, -40),
        (date(2026, 12, 8), "partial", "A", "service_discount", 0, 20),
        (date(2026, 12, 4), "campaign", None, "ads_mp", 0, -25),
        (date(2026, 12, 8), "partial", "A", "ads_mp", 0, -15),
        (date(2026, 12, 8), "other-cab", "A", "sale", 1, 999),
    ])
    d.ledger.loc[d.ledger["posting"] == "other-cab", "cabinet_id"] = 2
    week = weekly_cohorts(d, 1, date(2026, 12, 1), date(2026, 12, 6), date(2026, 12, 13),
                          forecast_available=True).iloc[0]
    assert week["ordered"] == 7
    assert week["sold"] == week["returned"] == 1
    assert week["delivered_pending"] == 2
    assert week["cancelled_qty"] == 1
    assert week["forecast"] == pytest.approx((2 + 3 * .6) * 200)
    assert week["revenue"] == 0
    assert week["ads"] == -40
    assert week["result"] == -60
    assert week["is_open"]

    next_sale = pd.DataFrame([dict(date=date(2026, 12, 14), posting="partial", sku="A",
                                   category="sale", qty=1, amount=200, cabinet_id=1)])
    d.ledger = pd.concat([d.ledger, next_sale], ignore_index=True)
    later = weekly_cohorts(d, 1, date(2026, 12, 1), date(2026, 12, 6), date(2026, 12, 14),
                           forecast_available=True).iloc[0]
    assert later["forecast"] == pytest.approx(week["forecast"] - 200)
    assert later["projected_revenue"] == pytest.approx(week["projected_revenue"])


def test_unknown_projection_is_not_zero_and_ads_without_orders_remain_visible():
    d = _data(
        [(date(2026, 12, 10), "pending", "A", 2, "delivered")],
        [(date(2026, 12, 1), "campaign", None, "ads_mp", 0, -50)],
    )
    weeks = weekly_cohorts(d, 1, date(2026, 12, 1), date(2026, 12, 13), date(2026, 12, 13),
                           forecast_available=True).set_index("week")
    pending = weeks.loc[date(2026, 12, 7)]
    assert pending["unestimated_qty"] == 2
    assert pd.isna(pending["forecast"])
    assert pd.isna(pending["drr"])
    assert weeks.at[date(2026, 11, 30), "ads"] == -50
    assert weeks.at[date(2026, 11, 30), "ordered"] == 0


def test_partial_forecast_does_not_show_a_weekly_total_or_drr():
    d = _data(
        [(date(2026, 12, 10), "pending", "A", 2, "delivered"),
         (date(2026, 12, 11), "new-sku", "B", 1, "delivered")],
        [(date(2026, 12, 9), "previous-order", "A", "sale", 1, 150)],
    )
    week = weekly_cohorts(d, 1, date(2026, 12, 1), date(2026, 12, 13), date(2026, 12, 13),
                          forecast_available=True).iloc[0]
    assert week["forecast"] == 300
    assert week["unestimated_qty"] == 1
    assert pd.isna(week["projected_revenue"])
    assert pd.isna(week["drr"])


def test_forecast_suppressed_when_finance_incomplete_and_missing_cost_suppresses_result():
    d = _data(
        [(date(2026, 12, 3), "sold", "missing", 1, "delivered")],
        [(date(2026, 12, 4), "sold", "missing", "sale", 1, 150)],
    )
    week = weekly_cohorts(d, 1, date(2026, 12, 1), date(2026, 12, 6), date(2026, 12, 13),
                          forecast_available=False).iloc[0]
    assert week["revenue"] == 150
    assert week["missing_cost"] == 1
    assert pd.isna(week["forecast"])
    assert pd.isna(week["result"])
