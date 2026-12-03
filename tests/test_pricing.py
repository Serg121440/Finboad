from dataclasses import replace
from decimal import Decimal
from io import BytesIO

import pandas as pd
from openpyxl import load_workbook

from dashboard.views.pricing import _excel_unit_report
from pnl.pricing import PriceScenario


SCENARIO = PriceScenario(
    commission_rate=Decimal("0.20"),
    tax_rate=Decimal("0.05"),
    drr=Decimal("0.10"),
    unit_cost=Decimal(550),
    logistics_per_buyout=Decimal(100),
    other_per_buyout=Decimal(10),
    historical_buyout=Decimal("0.80"),
    buyout=Decimal("0.80"),
)


def test_prices_are_the_smallest_whole_rubles_meeting_targets():
    for target, expected_price in [(Decimal(0), 1016), (Decimal("0.15"), 1320)]:
        price = SCENARIO.minimum_price(target)
        assert price == expected_price
        assert sum(SCENARIO.breakdown(Decimal(price)).values()) / price >= target
        assert sum(SCENARIO.breakdown(Decimal(price - 1)).values()) / (price - 1) < target


def test_lower_buyout_increases_logistics_without_double_counting_the_historical_cost():
    assert SCENARIO.logistics == 100
    lower = replace(SCENARIO, buyout=Decimal("0.40"))
    assert lower.logistics == 200
    assert lower.minimum_price() > SCENARIO.minimum_price()


def test_impossible_margin_and_break_even():
    assert SCENARIO.minimum_price(Decimal("0.65")) is None
    assert replace(SCENARIO, drr=Decimal("0.75")).minimum_price() is None


def test_acquiring_is_charged_once_for_any_commission_source():
    scenario = replace(SCENARIO, commission_rate=Decimal("0.18"), acquiring_rate=Decimal("0.02"))
    assert scenario.minimum_price() == SCENARIO.minimum_price()
    lines = scenario.breakdown(Decimal(1000))
    assert lines["Комиссия площадки"] == -180
    assert lines["Эквайринг"] == -20


def test_drr_limit_matches_target_margin_and_flags_when_zero_is_insufficient():
    target = Decimal("0.15")
    assert SCENARIO.drr_limit(Decimal(1000), target) == Decimal("-0.06")
    limit = SCENARIO.drr_limit(Decimal(1320), target)
    assert limit == Decimal("0.10")
    at_limit = replace(SCENARIO, drr=limit)
    assert sum(at_limit.breakdown(Decimal(1320)).values()) / 1320 == target


def test_unit_excel_prices_and_statuses_for_every_product():
    choices = pd.DataFrame({"article": ["001", "002", "003", "004"], "name": ["A", "B", "C", "D"]},
                           index=["a", "b", "c", "d"])
    sales = {"net_qty": 10, "revenue": 10000, "buyout_pct": 80, "drr_rev": 7, "commission": -2000,
             "acquiring": -100, "logistics": -1000, "storage": -100, "penalties": 0, "services": 0,
             "other": 0, "other_common": 0}
    history = pd.DataFrame([sales, sales, sales], index=["a", "b", "c"])
    costs = pd.Series({"a": 550.0, "b": 550.0, "c": float("nan"), "d": 550.0})
    taxes = pd.Series({"b": 0.08})

    def workbook(fallback):
        return load_workbook(BytesIO(_excel_unit_report(choices, history, costs, taxes, Decimal("0.15"),
                                                        Decimal("0.10"), fallback, [])))

    def rows(sheet):
        columns, *data = sheet.values
        return [dict(zip(columns, values)) for values in data]

    assert rows(workbook(None)["Цены и маржа"])[0]["Статус"] == "Нет ставки налога"
    report = workbook(Decimal("0.05"))
    a, b, c, d = rows(report["Цены и маржа"])
    assert a["Артикул"] == "001"
    assert a["Цена безубыточности, ₽"] == 1016
    assert a["Целевая цена, ₽"] == 1320
    assert b["Налоги и НДС, %"] == 0.08
    assert c["Статус"] == "Нет себестоимости"
    assert d["Целевая цена, ₽"] is None
    assert "выкупы" in d["Статус"]
    breakdown = rows(report["Расходы на выкуп"])
    assert len(breakdown) == 6
    assert breakdown[0]["Цена продавца, ₽"] == 1000
    assert breakdown[0]["Комиссия площадки, ₽"] == -190
    assert breakdown[0]["Эквайринг, ₽"] == -10
    assert breakdown[0]["Прибыль до постоянных расходов, ₽"] == -10
