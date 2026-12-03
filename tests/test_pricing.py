from dataclasses import replace
from decimal import Decimal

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
