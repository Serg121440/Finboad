from datetime import date

import pandas as pd
import pytest

from pnl.cohorts import cohort_report, order_reconciliation, weekly_cohorts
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

    full = weekly_cohorts(d, 1, date(2026, 12, 1), date(2026, 12, 6), date(2026, 12, 13),
                          forecast_available=True, assume_all_kept=True).iloc[0]
    assert full["forecast"] == (2 + 3) * 200
    assert full["revenue"] == week["revenue"]
    assert full["result"] == week["result"]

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
    assert pd.isna(week["forecast_result"])


def test_profit_estimate_subtracts_only_unbooked_costs():
    d0, d1 = date(2026, 12, 7), date(2026, 12, 13)
    sample_orders = [(date(2026, 12, 1), f"history{i}", "A", 1, "delivered") for i in range(3)]
    sample_ledger = [
        (date(2026, 12, 5), f"history{i}", "A", category, qty, amount)
        for i in range(3)
        for category, qty, amount in (
            ("sale", 1, 200), ("commission", 0, -50), ("acquiring", 0, -5),
            ("logistics", 0, -20), ("service_discount", 0, 10),
        )
    ]
    d = _data(sample_orders + [(date(2026, 12, 10), "pending", "A", 2, "delivered")], sample_ledger + [
        (date(2026, 12, 10), "pending", "A", "acquiring", 0, -10),
        (date(2026, 12, 11), "pending", "A", "logistics", 0, -25),
        (date(2026, 12, 12), "pending", "A", "service_discount", 0, 10),
    ])
    before = weekly_cohorts(d, 1, d0, d1, d1, forecast_available=True).iloc[0]
    assert before["result"] == -25
    assert before["profit_forecast_revenue"] == 400
    assert before["forecast_services"] == -105
    assert before["forecast_cogs"] == -120
    assert before["forecast_result"] == 150
    assert before["profit_unestimated_qty"] == 0

    d.orders.loc[d.orders["posting"] == "pending", "status"] = "delivering"
    full = weekly_cohorts(d, 1, d0, d1, d1, forecast_available=True, assume_all_kept=True).iloc[0]
    assert full["result"] == before["result"]
    assert full["forecast_result"] == before["forecast_result"]
    assert full["forecast_expenses"] == 225

    next_day = date(2026, 12, 14)
    new_accruals = pd.DataFrame([
        (next_day, "pending", "A", "sale", 2, 400, 1),
        (next_day, "pending", "A", "commission", 0, -100, 1),
        (next_day, "pending", "A", "logistics", 0, -15, 1),
        (next_day, "pending", "A", "service_discount", 0, 10, 1),
    ], columns=d.ledger.columns)
    d.ledger = pd.concat([d.ledger, new_accruals], ignore_index=True)
    after = weekly_cohorts(d, 1, d0, d1, next_day, forecast_available=True).iloc[0]
    assert after["forecast_expenses"] == 0
    assert after["profit_forecast_revenue"] == 0
    assert after["result"] == after["forecast_result"] == before["forecast_result"]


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


def test_reconcile_buyer_orders_to_booked_and_pending_without_double_counting_returns():
    day = date(2026, 12, 12)
    d = _data([
        (day, "multi", "A", 3, "delivered"),
        (day, "reversal", "A", 1, "cancelled"),
        (day, "cancel", "C", 1, "cancelled"),
        (day, "new", "B", 1, "delivering"),
    ], [
        (day, "multi", "A", "sale", 2, 202),
        (day, "reversal", "A", "sale", 1, 150),
        (day, "reversal", "A", "return", -1, -150),
    ])
    d.orders["buyer_amount"] = [300, 150, 500, 60]
    d.orders["amount"] = [900, 600, 1500, 180]
    weeks = weekly_cohorts(d, 1, day, day, day, forecast_available=True, assume_all_kept=True)
    row = weeks.iloc[0]
    assert row["ordered"] == 6 and row["sold"] == 3 and row["returned"] == 1
    assert row["cancelled_qty"] == 1 and row["cancelled_amount"] == 500
    assert row["priced_qty"] == row["pending_qty"] == 2
    assert row["unestimated_qty"] == 0 and row["profit_unestimated_qty"] == 2
    assert row["revenue"] == 202 and row["forecast"] == 160
    assert row["projected_revenue"] == 362 and pd.isna(row["forecast_result"])
    bridge = order_reconciliation(weeks, 1020)
    assert bridge["Сумма, ₽"].tolist() == [1020, 1010, 510, 350, 352, 202, 362]
    assert bridge["Изменение, ₽"].sum() + 1020 == 362
    assert d.orders["amount"].sum() == 3180

    historical = weekly_cohorts(d, 1, day, day, day, forecast_available=True)
    assert historical.iloc[0]["forecast"] == 100
    assert historical.iloc[0]["unestimated_qty"] == 1
    assert order_reconciliation(historical, None).iloc[-1, 2] == 302
    blocked = weekly_cohorts(d, 1, day, day, day, forecast_available=False)
    assert pd.isna(blocked.iloc[0]["forecast"])
    assert order_reconciliation(blocked, None).iloc[-1, 2] == 202


def test_buyer_price_uses_historical_probability_only_for_open_units_and_falls_back_to_sales():
    day = date(2026, 12, 20)
    old = date(2026, 11, 14)
    d = _data([
        (old, "history", "A", 10, "delivered"),
        (day, "today", "A", 2, "delivering"),
        (day, "no-price", "A", 1, "delivered"),
    ], [(old, "history", "A", "sale", 8, 3200),
        (day, "previous", "A", "sale", 1, 145)])
    d.orders["buyer_amount"] = [2200, 180, None]
    weeks = weekly_cohorts(d, 1, day, day, day, forecast_available=True)
    assert weeks.iloc[0]["forecast"] == pytest.approx(180 * .8 + 145)
    assert weeks.iloc[0]["unpriced_qty"] == 1
    assert pd.isna(weeks.iloc[0]["buyer_amount"])
    assert order_reconciliation(weeks, 400).empty


def test_quantity_control_checks_each_day_and_only_selected_cabinet():
    from dashboard.views.cohorts import _quantity_check

    a, b = date(2026, 12, 18), date(2026, 12, 19)
    orders = pd.DataFrame([(1, a, 139), (1, b, 143), (2, a, 1)], columns=["cabinet_id", "date", "qty"])
    assert _quantity_check(orders, 1, a, b, {a: 140, b: 142}) == (282, [(a, 140, 139), (b, 142, 143)])
    assert _quantity_check(orders, 1, a, b, {a: 139}) == (None, [])


def _rare_product(category):
    old, booked, day = date(2026, 12, 1), date(2026, 12, 4), date(2026, 12, 23)
    d = _data([
        (old, "kept", "A", 8, "delivered"),
        (old, "cancel", "A", 2, "cancelled"),
        (day, "new", "B", 2, "delivering"),
    ], [
        (booked, "kept", "A", "sale", 8, 800),
        (booked, "kept", "A", "commission", 0, -80),
        (booked, "kept", "A", "logistics", 0, -64),
        (booked, "kept", "A", "acquiring", 0, -16),
        (booked, "kept", "A", "service_discount", 0, 40),
        (day, "new", "B", "logistics", 0, -6),
        (day, "new", "B", "acquiring", 0, -8),
        (day, "new", "B", "ads_mp", 0, -25),
        (day, "campaign", None, "ads_mp", 0, -75),
    ])
    d.orders["buyer_amount"] = [800, 200, 400]
    d.products["category"] = "sport"
    d.products.loc[1] = [1, "B", "B", category]
    d.cogs.loc[1] = ["B", 1, old, 90]
    return d, day


@pytest.mark.parametrize("category,level", [("sport", "category"), ("toy", "cabinet_id"), ("", "cabinet_id")])
def test_rare_products_scale_fees_use_own_cost_and_never_repeat_ads(category, level):
    from dashboard.views.cohorts import _estimate_details, _profit_bridge, _week_comparison, _week_result_note

    d, day = _rare_product(category)
    for full, expected in [(False, 1.6), (True, 2)]:
        weeks, lines = cohort_report(d, 1, day, day, day, forecast_available=True, assume_all_kept=full)
        row, item = weeks.iloc[0], lines.iloc[0]
        assert item["buyout_source"] == ("full" if full else level)
        assert item["service_source"] == level
        assert item["future_commission"] == pytest.approx(-20 * expected)
        assert item["future_adjustment"] == pytest.approx(10 * expected)
        assert item["future_delivery"] == -10
        assert item["future_acquiring"] == 0
        assert row["ads"] == -100 and row["result"] == -114
        assert row["profit_unestimated_qty"] == row["unestimated_qty"] == 0
        assert row["forecast_cogs"] == pytest.approx(-90 * expected)
        assert row["forecast_result"] == pytest.approx(-114 + expected * 100 - 10)
        bridge = _profit_bridge(weeks).set_index("Показатель")
        assert bridge.loc["Реклама"].tolist() == [-100, 0, -100]
        assert bridge.at["Результат", "С прогнозом, ₽"] == pytest.approx(row["forecast_result"])
        comparison, changes = _week_comparison(weeks)
        assert changes["Реклама"] == 0
        assert comparison.columns.tolist() == ["Сейчас", "Итого с прогнозом"]
        assert comparison.loc["Реклама"].tolist() == ["-100 ₽", "-100 ₽"]
        assert comparison.loc["Результат"].tolist() == ["-114 ₽", "76 ₽" if full else "36 ₽"]
        assert ("+ 190 ₽" if full else "+ 150 ₽") in _week_result_note(row)
        detail = _estimate_details(lines).iloc[0]
        assert detail["Артикул"] == "B" and detail["Открыто, шт"] == 2
        assert detail["Выкуп, %"] == (100 if full else 80)
        assert detail["Изменение результата, ₽"] == pytest.approx(row["forecast_result"] - row["result"])


def test_week_comparison_keeps_actual_ads_but_does_not_invent_a_missing_forecast():
    from dashboard.views.cohorts import _week_comparison, _week_result_note

    d, day = _rare_product("sport")
    weeks, _ = cohort_report(d, 1, day, day, day, forecast_available=False)
    comparison, changes = _week_comparison(weeks)
    assert changes.isna().all()
    assert comparison.loc["Реклама"].tolist() == ["-100 ₽", "—"]
    assert comparison.loc["Результат"].tolist() == ["-114 ₽", "—"]
    assert not _week_result_note(weeks.iloc[0])


def test_week_change_can_be_a_loss_and_is_only_shown_for_open_orders():
    from dashboard.views.cohorts import _week_result_note

    row = pd.Series(dict(result=10, forecast_result=-5, pending_qty=1))
    assert "10 ₽ сейчас − 15 ₽ от открытых заказов = **-5 ₽" in _week_result_note(row)
    row["pending_qty"] = 0
    assert not _week_result_note(row)


def _week_with_amounts(current, future):
    revenue, services, cogs, ads = current
    expected, fees, costs = future
    return pd.DataFrame([dict(
        revenue=revenue, services=services, cogs=cogs, ads=ads, missing_cost=0,
        profit_forecast_revenue=expected, forecast_services=fees, forecast_cogs=costs,
        result=sum(current), forecast_result=sum(current) + sum(future), pending_qty=1,
    )])


def test_week_rubles_reconcile_displayed_lines_without_changing_source_or_ads():
    from dashboard.views.cohorts import _profit_bridge, _week_comparison, _week_result_note

    week = _week_with_amounts((1299.93, -113.84, -1000, -416.03),
                              (5100.0207, -552.55, -3560.135))
    before = week.copy()
    bridge = _profit_bridge(week)
    comparison, changes = _week_comparison(week)
    assert comparison["Сейчас"].tolist() == [
        "1 300 ₽", "-114 ₽", "-1 000 ₽", "-416 ₽", "-230 ₽"
    ]
    assert comparison["Итого с прогнозом"].tolist() == [
        "6 400 ₽", "-667 ₽", "-4 560 ₽", "-416 ₽", "757 ₽"
    ]
    assert changes.tolist() == [5100, -553, -3560, 0, 987]
    assert "+ 987 ₽ от открытых заказов = **757 ₽" in _week_result_note(week.iloc[0])
    assert week.equals(before) and _profit_bridge(week).equals(bridge)


@pytest.mark.parametrize("current,future", [
    ((10.49, -2.51, -2.51, -1.51), (2.02, -0.98, -0.98)),  # two rubles, then the opposite direction
    ((10.51, -2.49, -2.49, -1.49), (0, 0, 0)),
    ((0, 0, 0, -0.5), (1, 0, 0)),  # half-ruble tie, no fractional non-ad component
    ((0.4, 0, 0, 0), (0.4, 0, 0)),  # rounded change differs from the difference of totals
    ((2.17, 0.48, -9.32, -1.45), (8.95, 1.17, -2.19)),
])
def test_week_rubles_balance_both_columns_and_the_note(current, future):
    from dashboard.common import rub
    from dashboard.views.cohorts import _week_rubles, _week_result_note

    week = _week_with_amounts(current, future)
    display = _week_rubles(week)
    now, projected = round(sum(current)), round(sum(current) + sum(future))
    assert display.loc["Реклама"].tolist() == [round(current[-1])] * 2
    assert display.loc["Результат"].tolist() == [now, projected]
    assert display.iloc[:-1].sum().tolist() == [now, projected]
    note = _week_result_note(week.iloc[0])
    assert f"{rub(abs(projected - now))} от открытых заказов = **{rub(projected)}" in note


def test_week_rubles_do_not_mask_a_real_difference_or_missing_cost():
    from dashboard.views.cohorts import _week_rubles

    week = _week_with_amounts((103.4, -5.4, -10, -3), (0, 0, 0))
    week.loc[0, "result"] += 1
    displayed = _week_rubles(week)
    assert displayed["Сейчас"].tolist() == [103, -5, -10, -3, 86]
    week.loc[0, "missing_cost"] = 1
    week.loc[0, ["result", "forecast_result"]] = float("nan")
    displayed = _week_rubles(week)
    assert pd.isna(displayed.at["Себестоимость", "Сейчас"])
    assert displayed["Итого с прогнозом"].isna().all()


def test_category_precedes_cabinet_and_sku_precedes_category():
    d, day = _rare_product("sport")
    d.products.loc[2] = [1, "C", "C", "toy"]
    d.orders.loc[3] = [date(2026, 12, 1), "different", "C", 10, "delivered", 1, False, 1000]
    d.ledger.loc[10] = [date(2026, 12, 4), "different", "C", "sale", 10, 1000, 1]
    d.ledger.loc[11] = [date(2026, 12, 4), "different", "C", "commission", 0, -500, 1]
    _, lines = cohort_report(d, 1, day, day, day, forecast_available=True)
    assert lines.iloc[0]["forecast"] == pytest.approx(320)
    assert lines.iloc[0]["future_commission"] == pytest.approx(-32)
    d.products.loc[2, "category"] = "sport"
    d.orders.loc[2, "sku"] = "A"
    _, lines = cohort_report(d, 1, day, day, day, forecast_available=True)
    assert lines.iloc[0]["service_source"] == lines.iloc[0]["buyout_source"] == "sku"
    assert lines.iloc[0]["future_commission"] == pytest.approx(-16)


def test_never_borrow_other_cabinet_or_tariff_period_or_invent_cost():
    from dashboard.views.cohorts import _estimate_details

    d, day = _rare_product("sport")
    d.orders.loc[:1, "cabinet_id"] = 2
    d.ledger.loc[:4, "cabinet_id"] = 2
    w, _ = cohort_report(d, 1, day, day, day, forecast_available=True)
    assert w.iloc[0]["unestimated_qty"] == 2 and pd.isna(w.iloc[0]["forecast_result"])
    d, day = _rare_product("sport")
    d.orders.loc[:1, "date"] = date(2026, 11, 30)
    w, lines = cohort_report(d, 1, day, day, day, forecast_available=True)
    assert w.iloc[0]["profit_unestimated_qty"] == 2 and pd.isna(w.iloc[0]["forecast_result"])
    assert _estimate_details(lines).iloc[0]["В прогнозе прибыли"] == "Нет истории услуг"
    d, day = _rare_product("sport")
    d.cogs.loc[1, "cabinet_id"] = 2
    w, lines = cohort_report(d, 1, day, day, day, forecast_available=True)
    assert w.iloc[0]["forecast"] == 320 and pd.isna(w.iloc[0]["forecast_result"])
    assert _estimate_details(lines).iloc[0]["В прогнозе прибыли"] == "Нет себестоимости"
    w, lines = cohort_report(d, 1, day, day, day, forecast_available=False)
    assert lines.empty and pd.isna(w.iloc[0]["forecast_result"])
