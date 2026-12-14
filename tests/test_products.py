import pandas as pd
import pytest

from datetime import date

from dashboard.quality import find_issues, month_label
from dashboard.views.products import allocate_common, buyout_rate, status_of, unit_economics
from pnl.engine import NO_SKU


def _row(**kw):
    base = dict(sku="1", revenue=0.0, commission=0.0, acquiring=0.0, logistics=0.0, ads=0.0, cogs=0.0,
                profit=0.0, sold=0, returned=0, net_qty=0, sales_gross=0.0, cost_missing_qty=0,
                ordered_qty=0, ordered_sum=0.0, cancelled_qty=0, cancelled_sum=0.0, delivered_qty=0,
                transit_qty=0, unknown_qty=0)
    return pd.DataFrame([{**base, **kw}])


def test_order_base_scales_sale_unit_by_kept_orders():
    # 10 sold for 10 000, profit 2 000 → 200 per sale; 4 of 20 orders cancelled → 160 per order
    g = _row(revenue=10000, profit=2000, ads=-400, sold=10, net_qty=10, sales_gross=10000,
             ordered_qty=20, ordered_sum=21000, cancelled_qty=4, unknown_qty=16)
    u = unit_economics(g, "Заказы").iloc[0]
    assert u["price"] == 1050
    assert u["ads"] == -20                      # ads go straight to orders
    assert u["profit"] == pytest.approx((2000 + 400) / 10 * 0.8 - 20)
    assert u["drr"] == pytest.approx(400 / 21000)


def test_bases_differ_in_units_not_in_money():
    g = _row(revenue=7374 * 2, commission=-8805, acquiring=-1136, profit=-3000, sold=2, net_qty=2,
             sales_gross=7374 * 2, ordered_qty=28, ordered_sum=200000, cancelled_qty=0)
    buy = unit_economics(g, "Выкупы").iloc[0]
    assert buy["commission"] == pytest.approx((-8805 + 1136) / 2)
    assert buy["acquiring"] == pytest.approx(-1136 / 2)
    deals = unit_economics(g, "Сделки").iloc[0]
    assert deals["profit"] == -1500


def test_no_margin_when_returns_outweigh_sales():
    # 1 sold for 100, a return of an earlier 3 000 sale: revenue −2 900, a loss of 3 500 —
    # profit / revenue would read as a +120 % margin
    g = _row(revenue=-2900, profit=-3500, ads=-50, sold=1, returned=1, net_qty=0, sales_gross=100,
             ordered_qty=2, ordered_sum=-10, cancelled_qty=0, delivered_qty=1, cancelled_sum=-200)
    for base in ("Выкупы", "Заказы", "Сделки"):
        u = unit_economics(g, base).iloc[0]
        assert pd.isna(u["margin"]) and pd.isna(u["drr"]), base


def test_returns_only_is_not_a_loss():
    g = pd.concat([_row(sku="1", revenue=-7448, profit=-750, returned=2, net_qty=-2),
                   _row(sku="2", revenue=100, profit=-5, sold=1, net_qty=1),
                   _row(sku=NO_SKU, profit=-10)], ignore_index=True)
    assert list(status_of(g)) == ["только возвраты", "убыток", "общие расходы"]
    # no per-unit numbers from negative units
    assert unit_economics(g, "Выкупы")["profit"].isna().iloc[0]


def test_wb_acquiring_split_keeps_total():
    from pnl.wb import rows_to_ledger
    rows = [{"rr_dt": "2026-10-01", "nm_id": 1, "supplier_oper_name": "Продажа", "quantity": 1,
             "retail_price_withdisc_rub": 1000, "ppvz_for_pay": 700, "acquiring_fee": 15},
            {"rr_dt": "2026-10-02", "nm_id": 1, "supplier_oper_name": "Возврат", "quantity": 1,
             "retail_price_withdisc_rub": 1000, "ppvz_for_pay": 700, "acquiring_fee": 15}]
    led = pd.DataFrame(rows_to_ledger(rows)).astype({"date": str})
    by = led.groupby(["date", "category"])["amount"].sum()
    assert by[("2026-10-01", "acquiring")] == -15
    assert by[("2026-10-01", "commission")] == -285
    assert by[("2026-10-02", "acquiring")] == 15
    assert led["amount"].sum() == 0


def test_buyout_from_outcomes_ignores_orders_in_transit():
    g = _row(ordered_qty=10, delivered_qty=6, cancelled_qty=2, transit_qty=2)
    assert buyout_rate(g).iloc[0] == 0.75
    # cancellations and transit only: nothing bought out yet, not «share not cancelled»
    assert buyout_rate(_row(ordered_qty=10, cancelled_qty=2, transit_qty=8)).iloc[0] == 0
    assert pd.isna(buyout_rate(_row(ordered_qty=3, transit_qty=3)).iloc[0])
    # no statuses stored yet: share not cancelled
    assert buyout_rate(_row(ordered_qty=10, cancelled_qty=2, unknown_qty=8)).iloc[0] == 0.8


def test_no_sales_status():
    g = pd.concat([_row(sku="1", profit=100, sold=1, net_qty=1), _row(sku="2", profit=-30, ordered_qty=3),
                   _row(sku=NO_SKU, profit=-50)], ignore_index=True)
    assert list(status_of(g)) == ["прибыль", "нет продаж", "общие расходы"]


def test_common_expenses_spread_over_products():
    # «все товары» ads 90 by ordered sum (1:2), other common 10 by revenue (3:1)
    g = pd.concat([_row(sku="1", revenue=300, profit=100, ordered_sum=100, cabinet_id=1),
                   _row(sku="2", revenue=100, profit=50, ordered_sum=200, cabinet_id=1),
                   _row(sku=NO_SKU, ads=-90, logistics=-10, profit=-100, cabinet_id=1)], ignore_index=True)
    a = allocate_common(g)
    assert list(a["sku"]) == ["1", "2"]
    assert list(a["ads_common"]) == [-30, -60]
    assert list(a["other_common"]) == [-7.5, -2.5]
    assert list(a["profit"]) == [62.5, -12.5]
    assert a["profit"].sum() == g["profit"].sum()
    # nothing to spread over: the common row stays
    lone = _row(sku=NO_SKU, ads=-5, profit=-5, cabinet_id=2)
    assert list(allocate_common(lone)["sku"]) == [NO_SKU]


def test_quality_issues_mark_result_preliminary():
    facts = pd.DataFrame({"sku": ["1", "2"], "cost_missing_qty": [0, 5]})
    cabs = pd.DataFrame({"id": [1], "name": ["Перфетто"], "entity_id": [None]})
    taxes = pd.DataFrame(columns=["entity_id", "month", "note"])
    issues = find_issues(facts, taxes, cabs, date(2026, 10, 1), date(2026, 10, 28), set(), {"Ozon · Перфетто": 0})
    texts = " | ".join(i.text for i in issues)
    assert "Нет себестоимости: 5 шт., 1 товаров" in texts
    assert "Налог не считается: Перфетто" in texts
    assert "Постоянные расходы не заполнены: 10.2026" in texts
    assert "Октябрь 2026 · 1–28 · неполный" in texts
    filled = find_issues(facts.iloc[:1], taxes.assign(entity_id=[]), cabs.assign(entity_id=[7]),
                         date(2026, 9, 1), date(2026, 9, 30), {date(2026, 9, 1)}, {})
    assert [i.text for i in filled if i.blocking] == ["Налог не считается: Перфетто — нет юрлица или "
                                                       "налогового режима"]
    assert month_label(date(2026, 9, 1), date(2026, 9, 1), date(2026, 9, 30)) == "Сентябрь 2026"


def test_wb_ads_gap_keeps_result_preliminary():
    facts = pd.DataFrame({"sku": ["1"], "cost_missing_qty": [0]})
    cabs = pd.DataFrame({"id": [2], "name": ["ВБ"], "entity_id": [7]})
    taxes = pd.DataFrame({"entity_id": [7], "month": [date(2026, 9, 1)], "note": [""]})
    issues = find_issues(facts, taxes, cabs, date(2026, 9, 1), date(2026, 9, 30), {date(2026, 9, 1)},
                         {"Wildberries · ВБ": 0}, {"Wildberries · ВБ": 30})
    assert [i.text for i in issues if i.blocking] == ["Wildberries · ВБ: реклама не загружена за дней — 30, "
                                                       "расходы занижены"]


def test_wb_days_after_last_weekly_report_are_flagged():
    facts = pd.DataFrame({"sku": ["1"], "cost_missing_qty": [0]})
    cabs = pd.DataFrame({"id": [2], "name": ["ВБ"], "entity_id": [7]})
    taxes = pd.DataFrame({"entity_id": [7], "month": [date(2026, 10, 1)], "note": [""]})
    args = (facts, taxes, cabs, date(2026, 10, 24), date(2026, 10, 31), {date(2026, 10, 1)}, {})
    # the last report ends 25.10, today is 31.10: 26–30.10 have no WB sales yet
    late = find_issues(*args, None, {"Wildberries · ВБ": date(2026, 10, 25)}, date(2026, 10, 30))
    assert [i.text for i in late if i.blocking] == [
        "Wildberries · ВБ: отчёта WB о реализации за 26.10–30.10 ещё нет — продажи, комиссия и логистика "
        "WB за эти дни не учтены"]
    none = find_issues(*args, None, {"Wildberries · ВБ": None}, date(2026, 10, 30))
    assert "за 24.10–30.10 ещё нет" in none[0].text
    covered = find_issues(*args, None, {"Wildberries · ВБ": date(2026, 11, 1)}, date(2026, 10, 30))
    assert not [i for i in covered if i.blocking]


def test_month_without_tax_setting_is_blocking():
    facts = pd.DataFrame({"sku": ["1"], "cost_missing_qty": [0]})
    cabs = pd.DataFrame({"id": [1], "name": ["A"], "entity_id": [7]})
    taxes = pd.DataFrame({"entity_id": [7, 7], "month": [date(2026, 9, 1), date(2026, 10, 1)],
                          "note": ["налог не считается", ""]})
    issues = find_issues(facts, taxes, cabs, date(2026, 9, 1), date(2026, 10, 31),
                         {date(2026, 9, 1), date(2026, 10, 1)}, {})
    assert [i.text for i in issues if i.blocking] == ["Налоги, 09.2026: налог не считается"]


def _g(**kw):
    """A row after allocate_common: product_table adds status and drr_rev."""
    r = _row(**{"storage": 0.0, "penalties": 0.0, "services": 0.0, "other": 0.0, "vat": 0.0, "tax": 0.0,
                "ads_common": 0.0, "other_common": 0.0, **kw})
    r["status"] = status_of(r)
    r["drr_rev"] = -r["ads"] / r["revenue"].where(r["revenue"] > 0) * 100
    return r


def test_quick_selections():
    from dashboard.views.products import attention_counts, quick_mask
    g = pd.concat([_g(sku="1", revenue=1000, ads=-200, profit=-50, sold=1, net_qty=1),        # loss, DRR 20 %
                   _g(sku="2", revenue=1000, ads=-50, profit=100, sold=1, net_qty=1, cost_missing_qty=1),
                   _g(sku="3", revenue=-500, profit=-40, returned=1, net_qty=-1),            # returns only
                   _g(sku=NO_SKU, profit=-10)], ignore_index=True)
    assert list(quick_mask(g, "Убыточные", 10)) == [True, False, False, False]
    assert list(quick_mask(g, "Высокий ДРР", 10)) == [True, False, False, False]
    assert list(quick_mask(g, "Высокий ДРР", 4)) == [True, True, False, False]
    assert list(quick_mask(g, "Нет себестоимости", 10)) == [False, True, False, False]
    assert list(quick_mask(g, "Без продаж", 10)) == [False, False, True, False]
    assert attention_counts(g, 10)["loss"] == 1 and attention_counts(g, 10)["high_drr"] == 1


def test_card_lines_add_up_to_profit():
    from dashboard.views.products import card_costs
    r = _g(revenue=10000, commission=-3000, acquiring=-150, logistics=-800, ads=-700, ads_common=-200,
           other_common=-100, cogs=-4000, tax=-600, profit=10000 - 3000 - 800 - 700 - 100 - 4000 - 600).iloc[0]
    c = card_costs(r).set_index("Статья")["₽"]
    assert c.drop(["Выручка", "Прибыль"]).sum() + c["Выручка"] == pytest.approx(c["Прибыль"])
    assert c["Реклама по товару"] == -500 and c["Реклама «все товары»"] == -200


def test_card_unit_table_has_three_bases():
    from dashboard.views.products import card_unit_table
    r = _g(revenue=10000, profit=2000, ads=-400, sold=10, net_qty=10, sales_gross=10000, ordered_qty=20,
           ordered_sum=21000, cancelled_qty=4, unknown_qty=16).iloc[0]
    t = card_unit_table(r).set_index("Показатель")
    assert list(t.columns) == ["на 1 выкуп", "на 1 заказ", "на 1 сделку"]
    assert t.loc["Прибыль", "на 1 выкуп"] == "200 ₽"


def test_daily_adds_up_to_the_month():
    from tests.test_details import _data
    from pnl.engine import compute, daily, summarize
    led = [{"cabinet_id": 1, "date": date(2026, 10, 25), "sku": "7", "category": "sale", "amount": 1000.0,
            "qty": 1, "posting": "p1", "raw_type": "Выручка"},
           {"cabinet_id": 1, "date": date(2026, 10, 27), "sku": "7", "category": "commission", "amount": -300.0,
            "qty": 0, "posting": "p1", "raw_type": "Вознаграждение"},
           {"cabinet_id": 1, "date": date(2026, 10, 27), "sku": "8", "category": "sale", "amount": 500.0,
            "qty": 1, "posting": "p2", "raw_type": "Выручка"}]
    d = daily(_data(led), 1, "7")
    assert len(d) == 7 and d["revenue"].sum() == 1000 and d["result"].sum() == 700
    assert d.set_index("date").loc[date(2026, 10, 27), "commission"] == -300
    month = summarize(compute(_data(led)).facts, ["sku"]).set_index("sku")
    assert month.loc["7", "revenue"] == d["revenue"].sum()


def test_incomplete_days_are_gaps_and_tail():
    from dashboard.views.products import incomplete_runs
    runs = incomplete_runs(date(2026, 10, 1), date(2026, 10, 31),
                           [(date(2026, 10, 1), date(2026, 10, 10)), (date(2026, 10, 13), date(2026, 10, 31))],
                           complete_to=date(2026, 10, 28))
    assert runs == [(date(2026, 10, 11), date(2026, 10, 12)), (date(2026, 10, 29), date(2026, 10, 31))]


def test_daily_ads_use_the_period_click_shares():
    # clicks on 24.10, the cabinet charge for them on 25.10: the day has no click statistics
    from tests.test_details import _data
    from pnl.engine import compute, daily, summarize
    led = [{"cabinet_id": 1, "date": date(2026, 10, 25), "sku": None, "category": "ads_mp", "amount": -400.0,
            "qty": 0, "posting": "", "raw_type": "Оплата за клик"}]
    d = _data(led)
    d.ads = pd.DataFrame([{"cabinet_id": 1, "date": date(2026, 10, 24), "sku": s, "amount": a,
                           "kind": "alloc_cpc", "campaign_id": "c1"} for s, a in (("7", 30.0), ("8", 10.0))])
    day = daily(d, 1, "7")
    assert day.set_index("date").loc[date(2026, 10, 25), "ads"] == pytest.approx(-300.0)
    month = summarize(compute(d).facts, ["sku"]).set_index("sku")
    assert month.loc["7", "ads"] == pytest.approx(day["ads"].sum())


def test_product_group():
    from dashboard.views.products_overview import product_group
    assert product_group("Шведская стенка, детский спортивный комплекс") == "Шведская стенка"
    assert product_group("Беговая дорожка Perfetto sport") == "Беговая дорожка"
    assert product_group("Батут Perfetto sport детский") == "Батут"
    assert product_group("") == "—"


def test_previous_period():
    from datetime import date
    from dashboard.views.products_overview import previous_period
    assert previous_period(date(2026, 10, 1), date(2026, 10, 31))[:2] == (date(2026, 9, 1), date(2026, 9, 30))
    assert previous_period(date(2026, 10, 10), date(2026, 10, 16))[:2] == (date(2026, 10, 3), date(2026, 10, 9))


def test_per100_closes_to_result():
    from dashboard.views.report_charts import per100
    f = pd.DataFrame([dict(revenue=1000.0, commission=-400.0, cogs=-300.0, logistics=-100.0, ads=-90.0, vat=0.0,
                           tax=-20.0, storage=-10.0, penalties=0.0, services=0.0, other=5.0, profit=85.0)])
    s = per100(f)
    assert s["Комиссия МП"] == 40 and s["Налоги"] == 2
    assert s.sum() == pytest.approx(100 - 8.5)


def test_week_comparison_skips_cut_weeks():
    from dashboard.views.report_charts import _comparable, _weeks
    days = pd.date_range("2026-10-01", "2026-10-28").date       # Thu 01.10 … Wed 28.10
    w = _weeks(pd.DataFrame({"date": days, "revenue": 1.0, "ads": 0.0, "result": 0.0}))
    assert list(w["days"]) == [4, 7, 7, 7, 3]
    assert w["label"].iloc[0] == "28.09 (4 дн.)"
    assert list(_comparable(w)["days"]) == [7, 7, 7]


def test_ozon_report_columns_by_start():
    from sources.ozon_api import _col
    row = {"Показы": "1 200", "Клики": "30", "CTR (%)": "2,5", "Ср. цена клика, ₽": "17"}
    assert _col(row, "Показы") == "1 200" and _col(row, "Клики") == "30" and _col(row, "Заказы") is None


def test_click_kpis_from_daily():
    from dashboard.views.report_charts import _clicks
    d = pd.DataFrame({"views": [1000.0, 0.0], "clicks": [25.0, 0.0], "click_money": [500.0, 0.0]})
    ctr, cpc = _clicks(d)
    assert ctr == pytest.approx(0.025) and cpc == pytest.approx(20)
    assert pd.isna(_clicks(d.iloc[1:])[0])


def test_cpc_shows_campaign_spend_and_clicks_even_with_a_period_comparison():
    from types import SimpleNamespace
    from dashboard.views.report_charts import traffic_html

    res = SimpleNamespace(facts=pd.DataFrame({"sku": ["a", NO_SKU], "ads": [-966_008, -1_153_161],
                                             "revenue": [3_000_000, 0]}), orders=pd.DataFrame())
    daily = pd.DataFrame({"views": [3_000_000], "clicks": [69_913], "click_money": [965_000]})
    prev = daily.assign(click_money=699_130)
    html = traffic_html(res, daily, prev, "к прошлому периоду")

    assert "Цена клика (CPC)" in html
    assert "13,8 ₽" in html
    assert "По статистике кампаний<br>965 000 ₽ ÷ 69\xa0913 кликов" in html
    assert "▲ 3,8 ₽ к прошлому периоду" in html


def test_cost_per_click_ignores_rows_without_statistics():
    from datetime import date as _d
    from pnl.engine import Data, ads_daily
    empty = lambda cols: pd.DataFrame(columns=cols)
    ads = pd.DataFrame([
        dict(cabinet_id=1, date=_d(2026, 10, 1), sku="1", amount=500.0, kind="spend", campaign_id="7",
             views=None, clicks=None),
        dict(cabinet_id=1, date=_d(2026, 10, 2), sku="1", amount=500.0, kind="spend", campaign_id="7",
             views=1000, clicks=25)])
    d = Data(cabinets=pd.DataFrame({"id": [1], "marketplace": ["wb"], "name": ["x"], "entity_id": [None]}),
             entities=empty(["id"]), tax_settings=empty(["entity_id"]),
             ledger=empty(["cabinet_id", "date", "sku", "category", "amount", "qty", "posting", "raw_type"]),
             ads=ads, campaigns=empty(["cabinet_id", "campaign_id", "type"]),
             orders=empty(["cabinet_id", "date", "sku", "qty", "amount", "cancelled", "status"]),
             products=empty(["cabinet_id", "sku", "article", "name"]), cogs=empty(["article"]),
             fixed=empty(["entity_id"]), date_from=_d(2026, 10, 1), date_to=_d(2026, 10, 31))
    a = ads_daily(d)
    assert a["ads"].sum() == 1000
    assert a["click_money"].sum() / a["clicks"].sum() == 20


def test_heatmap_days_reach_the_last_impressions():
    from datetime import date as _d
    from dashboard.views.report_charts import _days
    daily = pd.DataFrame({"date": [_d(2026, 10, 1), _d(2026, 10, 2), _d(2026, 10, 3)],
                          "ads": [10.0, 0.0, 0.0], "ordered_sum": [0.0, 0.0, 0.0], "views": [100.0, 80.0, 0.0]})
    assert _days(daily) == [_d(2026, 10, 1), _d(2026, 10, 2)]


def test_zero_spend_statistics_do_not_split_ad_money():
    from datetime import date as _d
    from pnl.engine import Data, ads_daily
    empty = lambda cols: pd.DataFrame(columns=cols)
    day = _d(2026, 10, 5)
    ledger = pd.DataFrame([dict(cabinet_id=1, date=day, sku=None, category="ads_mp", amount=-500.0, qty=0,
                                posting="", raw_type="Оплата за клик")])
    ads = pd.DataFrame([dict(cabinet_id=1, date=day, sku=s, amount=0.0, kind="alloc_cpc", campaign_id="7",
                             views=100, clicks=2) for s in ("1", "2")])
    d = Data(cabinets=pd.DataFrame({"id": [1], "marketplace": ["ozon"], "name": ["x"], "entity_id": [None]}),
             entities=empty(["id"]), tax_settings=empty(["entity_id"]), ledger=ledger, ads=ads,
             campaigns=empty(["cabinet_id", "campaign_id", "type"]),
             orders=empty(["cabinet_id", "date", "sku", "qty", "amount", "cancelled", "status"]),
             products=empty(["cabinet_id", "sku", "article", "name"]), cogs=empty(["article"]),
             fixed=empty(["entity_id"]), date_from=_d(2026, 10, 1), date_to=_d(2026, 10, 31))
    a = ads_daily(d)
    assert a["ads"].sum() == 500
    assert a["views"].sum() == 200


def test_ctr_tooltip_keeps_decimal_comma():
    from dashboard.views.report_charts import _int, _pct
    assert _pct(1.3) == "1,3" and _int(17347) == "17 347"


def test_anomalies_relative_to_other_products_and_drr_by_limit():
    from dashboard.views.products import anomalies
    n = 12
    t = pd.DataFrame({"Статус": ["прибыль"] * n + ["нет продаж"],
                      "Маржа к выручке, %": [10.0] * (n - 2) + [40.0, -30.0] + [-99.0],
                      "Логистика, % выручки": [5.0] * (n - 1) + [55.0] + [80.0],
                      "ДРР к выручке, %": [3.0] * (n - 1) + [25.0] + [0.0]})
    ref = t.iloc[:n]
    m = anomalies(t, ref, "ДРР к выручке, %", pd.Series([False] * (n - 1) + [True, False]))
    assert m.loc[n - 2, "Маржа к выручке, %"] == "good" and m.loc[n - 1, "Маржа к выручке, %"] == "bad"
    assert m.loc[n - 1, "Логистика, % выручки"] == "bad"        # higher cost share is worse
    assert m.loc[n - 1, "ДРР к выручке, %"] == "bad"
    assert (m.loc[: n - 3] == "").all().all()
    assert (m.loc[n] == "").all()                               # products without sales are not judged


def test_anomalies_need_enough_products():
    from dashboard.views.products import anomalies
    t = pd.DataFrame({"Статус": ["прибыль"] * 4, "Маржа к выручке, %": [10.0, 11.0, 9.0, 90.0]})
    assert (anomalies(t, t) == "").all().all()


def test_short_labels():
    from dashboard.views.products import short_label
    assert short_label("Прибыль на 1 сделку, ₽", "на 1 сделку") == "Прибыль/сделку, ₽"
    assert short_label("Маржа к выручке, %", "на 1 выкуп") == "Маржа, %"
    assert short_label("Реклама «все товары», ₽", "на 1 выкуп") == "Рекл. общая, ₽"
    assert short_label("Выручка, ₽", "на 1 выкуп") == "Выручка, ₽"


# ── «Финансовый результат»: верх страницы ────────────────────────────────────

def _hero_facts():
    import pandas as pd
    return pd.DataFrame({
        "cabinet_id": [1, 2], "revenue": [1000.0, 500.0], "commission": [-400.0, -200.0],
        "logistics": [-100.0, -150.0], "storage": [0.0, 0.0], "penalties": [0.0, 0.0], "services": [0.0, 0.0],
        "other": [0.0, 0.0], "ads": [-50.0, -100.0], "cogs": [-300.0, -150.0], "vat": [0.0, 0.0],
        "tax": [0.0, 0.0], "profit": [150.0, -100.0]})


def _hero_cabinets():
    import pandas as pd
    return pd.DataFrame({"id": [1, 2], "name": ["Альфа", "Бета"], "marketplace": ["ozon", "wb"]})


def test_cabinet_rows_per_100_and_order():
    from dashboard.views.summary_hero import cabinet_rows
    rows = cabinet_rows(_hero_facts(), _hero_cabinets())
    assert [r["id"] for r in rows] == [1, 2]                       # biggest revenue first
    assert round(rows[0]["per"], 1) == 15.0 and round(rows[1]["per"], 1) == -20.0
    assert round(rows[1]["parts"]["Логистика"], 1) == 30.0
    assert round(rows[0]["parts"].sum() + rows[0]["per"], 6) == 100   # 100 ₽ = costs + what is left


def test_insights_name_the_losing_and_the_earning_cabinet():
    from dashboard.quality import Issue
    from dashboard.views.summary_hero import cabinet_rows, insights
    rows = cabinet_rows(_hero_facts(), _hero_cabinets())
    issues = [Issue("Неполный месяц", blocking=False),
              Issue("Нет себестоимости: 5 шт., 4 товаров — прибыль завышена", link="products:Нет себестоимости",
                    button="Товары без себестоимости")]
    out = insights(rows, issues)
    assert [i["tone"] for i in out] == ["neg", "neg", "pos"]
    assert "Бета" in out[0]["title"] and "20,0 ₽" in out[0]["title"]
    assert out[1]["title"] == "Нет себестоимости: 5 шт., 4 товаров" and out[1]["text"] == "Прибыль завышена."
    assert out[1]["link"] == "products:Нет себестоимости"
    assert "единственный прибыльный" in out[2]["title"] and "+150 ₽" in out[2]["title"]
    assert insights(rows[:1], []) == []                               # one cabinet, nothing open — no cards


def test_pace_compares_the_same_number_of_days():
    from datetime import date
    import pandas as pd
    from dashboard.views.summary_hero import pace, pace_svg
    cur = pd.DataFrame({"date": [date(2026, 11, 1), date(2026, 11, 2)], "revenue": [100.0, 50.0]})
    prev = pd.DataFrame({"date": [date(2026, 10, 30), date(2026, 10, 31), date(2026, 10, 29)],
                         "revenue": [60.0, 500.0, 40.0]})
    days, before, change = pace(cur, prev, date(2026, 11, 1), date(2026, 11, 3), date(2026, 10, 29), date(2026, 10, 31),
                                today=date(2026, 11, 3))
    assert len(days) == 2                                             # the third day is not loaded yet
    assert round(change, 2) == 0.5                                    # 150 against 40 + 60
    svg = pace_svg(days, before, 3, "29.10–31.10")
    assert svg.startswith("<svg") and "29.10–31.10" in svg
    assert pace_svg(days.iloc[:1], before, 3, "x") == ""


def test_hero_hides_roi_for_a_viewer_without_cost_prices():
    from dashboard.views.summary_hero import hero_html
    total = {"net": -100.0, "margin": -0.05, "roi": -0.1, "fixed": 0, "revenue": 2000.0}
    assert "ROI" in hero_html(total, "", None, "", "")
    html = hero_html(total, " (предварительно)", -0.05, "к прошлому месяцу", "", hide_cogs=True)
    assert "ROI" not in html and "−100 ₽" in html and "предварительно" in html and "▼ 5 %" in html


def test_cabinet_bars_share_one_scale_with_the_100_mark():
    from dashboard.views.summary_hero import CAB_SCALE, cabinet_rows, cabinet_scale, cabinets_html
    f = _hero_facts()
    assert cabinet_scale(cabinet_rows(f, _hero_cabinets())[:1]) == CAB_SCALE   # 85 ₽ of costs: the default width
    assert round(cabinet_scale(cabinet_rows(f, _hero_cabinets()))) == 120
    f.loc[1, ["logistics", "profit"]] = [-650.0, -600.0]              # costs of 220 ₽ per 100 ₽
    rows = cabinet_rows(f, _hero_cabinets())
    assert round(cabinet_scale(rows)) == 220
    assert 'left:45.45%' in cabinets_html(rows)                       # the mark moves with the scale


def test_pace_compares_a_whole_month_with_the_whole_previous_one():
    from datetime import date
    import pandas as pd
    from dashboard.views.summary_hero import pace
    cur = pd.DataFrame({"date": pd.date_range("2026-09-01", "2026-09-30").date, "revenue": 1000 / 30})
    prev = pd.DataFrame({"date": pd.date_range("2026-08-01", "2026-08-31").date, "revenue": 0.0})
    prev.loc[[0, 30], "revenue"] = 1000.0                             # half of August is its last day
    _, _, change = pace(cur, prev, date(2026, 9, 1), date(2026, 9, 30), date(2026, 8, 1), date(2026, 8, 31))
    assert round(change, 2) == -0.5


# ── Реклама ──────────────────────────────────────────────────────────────────

def _ads_named():
    import pandas as pd
    return pd.DataFrame({
        "cabinet_id": [1, 1, 1, 1], "sku": ["", "a", "b", "c"], "name": ["", "Альфа", "Бета", "Гамма"],
        "article": ["", "A", "B", "C"], "marketplace": ["ozon"] * 4, "cabinet": ["Перфетто"] * 4,
        "ads": [-500.0, -100.0, -300.0, -50.0], "revenue": [0.0, 2000.0, 1000.0, 0.0], "profit": [0.0, 300.0, -200.0, -50.0]})


def _ads_daily():
    import pandas as pd
    return pd.DataFrame({"cabinet_id": [1, 1, 1], "sku": ["a", "b", "c"], "ordered_sum": [2500.0, 1500.0, 0.0],
                         "views": [10000, 10000, 200], "clicks": [400, 100, 2], "ads": [100.0, 300.0, 50.0]})


def test_ads_product_rows_and_selections():
    from dashboard.views.ads import picks, product_rows
    g = product_rows(_ads_named(), _ads_daily())
    assert list(g["sku"]) == ["b", "a", "c"]                          # common ad money is not a product
    assert round(g.loc[0, "drr_orders"], 1) == 20.0 and round(g.loc[0, "drr"], 1) == 30.0
    m = picks(g, 10.0)
    assert list(g.loc[m["Выше цели"], "sku"]) == ["b"]
    assert list(g.loc[m["Расход без заказов"], "sku"]) == ["c"]
    assert list(g.loc[m["Плохой CTR и дорого"], "sku"]) == ["b"]       # CTR 1 % against the average 2,5 %


def test_ads_signals_name_the_selection_and_its_money():
    from dashboard.quality import Issue
    from dashboard.views.ads import picks, product_rows, signals
    g = product_rows(_ads_named(), _ads_daily())
    issues = [Issue("Ozon · Перфетто: не загружено дней в периоде — 3", "кнопка «Обновить данные» выше"),
              Issue("Неполный месяц", blocking=False)]
    out = signals(g, 10.0, issues, picks(g, 10.0))
    assert [s["pick"] for s in out] == ["Выше цели", "Расход без заказов", "Плохой CTR и дорого", ""]
    assert out[0]["title"] == "Выше цели: 1 товар" and "300 ₽" in out[0]["text"]
    assert out[-1]["title"] == "Ozon · Перфетто: не загружено дней в периоде"


def test_ads_chart_uses_the_same_counts_as_signals_and_table(monkeypatch):
    from dashboard.views import report_charts
    from dashboard.views.ads import picks, product_rows, signals

    # One ordered product has 2% CTR, above the average of all products but below the average
    # of the old scatter's high-impression products with orders. Six other products have no
    # orders and fewer than 350 impressions.
    daily = pd.DataFrame({
        "cabinet_id": 1, "sku": [str(i) for i in range(38)], "ads": 100.0,
        "views": [1000] * 21 + [100] + [1000] * 10 + [100] * 6,
        "clicks": [10] * 19 + [20, 250, 5] + [0] * 16,
        "ordered_sum": [500.0] * 20 + [1500.0] * 2 + [0.0] * 16,
    })
    named = daily[["cabinet_id", "sku"]].assign(name=daily["sku"], ads=-100.0, revenue=500.0)
    g = product_rows(named, daily)
    masks = picks(g, 10.0)
    items = signals(g, 10.0, [], masks)
    assert [item["title"] for item in items[1:]] == ["Расход без заказов: 16 товаров", "Плохой CTR и дорого: 19 товаров"]

    headings, notes, charts = [], [], []
    monkeypatch.setattr(report_charts.st, "markdown", headings.append)
    monkeypatch.setattr(report_charts.st, "caption", notes.append)
    monkeypatch.setattr(report_charts.st, "plotly_chart", lambda fig, **kwargs: charts.append(fig))
    assert report_charts.ctr_vs_drr(g, 10.0, masks)
    assert "«Плохой CTR и дорого» — 19 товаров" in headings[0]
    assert "«Расход без заказов» — 16 товаров" in notes[-1]
    points = charts[0].data[0]
    assert len(points.x) == 22
    assert list(points.marker.color).count(report_charts.DANGER) == 19


def test_short_name_keeps_whole_words():
    from dashboard.views.ads import short_name
    assert short_name("Гантели  разборные 20 кг") == "Гантели разборные 20 кг"
    s = short_name("Батут детский с защитной сеткой и лестницей, диаметр 183 см, синий", 30)
    assert s.endswith("…") and len(s) <= 31 and not s[:-1].endswith(" ")


def test_coverage_by_source_counts_wb_by_its_report():
    from datetime import date
    from dashboard.common import coverage
    runs = {"Начисления": {1: [(date(2026, 11, 16), date(2026, 11, 16))]},
            "Заказы": {1: [(date(2026, 11, 1), date(2026, 11, 15))], 2: [(date(2026, 11, 1), date(2026, 11, 15))]},
            "Реклама": {1: [(date(2026, 11, 1), date(2026, 11, 12))], 2: [(date(2026, 11, 1), date(2026, 11, 15))]}}
    cov = coverage(date(2026, 11, 1), date(2026, 11, 15), runs, [(1, "Ozon · A", "ozon"), (2, "WB · B", "wb")],
                   {2: date(2026, 11, 9)})
    assert cov[0]["Начисления"] == 15 and cov[0]["Заказы"] == 0 and cov[0]["Реклама"] == 3
    assert cov[1]["Начисления"] == 6                                  # report up to 09.11


def test_ad_page_issues_leave_out_profit_only_ones():
    from datetime import date
    import pandas as pd
    from dashboard.quality import find_issues
    facts = pd.DataFrame({"cost_missing_qty": [3], "sku": ["a"]})
    cabs = pd.DataFrame({"name": ["A"], "entity_id": [None]})
    out = find_issues(facts, pd.DataFrame(), cabs, date(2026, 11, 1), date(2026, 11, 15), set(), {"A": 2}, {"A": 1})
    assert {i.scope for i in out if "себестоимости" in i.text or "Налог" in i.text or "Постоянные" in i.text} \
        == {"profit"}
    assert {i.scope for i in out if "не загружено" in i.text} == {"data"}
    assert {i.scope for i in out if "реклама не загружена" in i.text} == {"ads"}


def test_ads_product_rows_without_daily_statistics():
    import pandas as pd
    from dashboard.views.ads import picks, product_rows
    g = product_rows(_ads_named(), pd.DataFrame())
    assert list(g["sku"]) == ["b", "a", "c"] and g["ordered_sum"].sum() == 0
    assert picks(g, 10.0)["Расход без заказов"].sum() == 3
    assert product_rows(_ads_named().iloc[:1], pd.DataFrame()).empty


# ── выкуп WB по отчётам о реализации ─────────────────────────────────────────

def test_wb_orders_get_their_outcome_from_realization_sales():
    from datetime import date
    import pandas as pd
    from pnl.engine import Data, orders_table
    from dashboard.views.products import buyout_rate
    e = pd.DataFrame()
    orders = pd.DataFrame({"cabinet_id": [2] * 6, "date": [date(2026, 11, 3)] * 6, "sku": ["850"] * 6,
                           "qty": [1] * 6, "amount": [1000.0] * 6,
                           "cancelled": [False, False, False, False, True, False],
                           "status": ["", "", "", "", "cancelled", ""], "posting": ["s1", "s2", "s3", "s4", "s5", ""]})
    sales = pd.DataFrame({"cabinet_id": [2, 2, 2], "posting": ["s1", "s2", "s3"], "sold": [1, 1, 1],
                          "returned": [0, 0, 1]})
    cabs = pd.DataFrame({"id": [2], "marketplace": ["wb"], "name": ["WB"], "entity_id": [None]})
    d = Data(cabinets=cabs, entities=e, tax_settings=e, ledger=e, ads=e, campaigns=e, orders=orders, products=e,
             cogs=e, fixed=e, order_sales=sales)
    t = orders_table(d).iloc[0]
    assert (t["delivered_qty"], t["refused_qty"], t["cancelled_qty"], t["transit_qty"], t["unknown_qty"]) \
        == (2, 1, 1, 1, 1)
    assert round(buyout_rate(orders_table(d)).iloc[0], 2) == 0.83     # a line without srid: share not cancelled
    d.orders = orders.iloc[:5]
    assert round(buyout_rate(orders_table(d)).iloc[0], 2) == 0.5      # 2 of 4 with a known outcome


def test_pace_finished_period_keeps_its_last_zero_days():
    from datetime import date
    import pandas as pd
    from dashboard.views.summary_hero import pace
    cur = pd.DataFrame({"date": pd.date_range("2026-09-01", "2026-09-29").date, "revenue": 1000 / 29})
    prev = pd.DataFrame({"date": pd.date_range("2026-08-01", "2026-08-31").date, "revenue": 2000 / 31})
    _, _, change = pace(cur, prev, date(2026, 9, 1), date(2026, 9, 30), date(2026, 8, 1), date(2026, 8, 31),
                        today=date(2026, 10, 5))
    assert round(change, 2) == -0.5                                   # the whole of August, not 1–29


def test_cabinet_with_more_returns_than_sales_stays_visible():
    from dashboard.views.summary_hero import cabinet_rows, cabinets_html, insights
    f = _hero_facts()
    f.loc[1, ["revenue", "profit"]] = [-200.0, -300.0]
    rows = cabinet_rows(f, _hero_cabinets())
    assert [r["id"] for r in rows] == [1, 2] and rows[1]["per"] is None
    html = cabinets_html(rows)
    assert "Бета" in html and "возвратов больше продаж" in html and "−300 ₽" in html
    assert all("Бета" not in i["title"] for i in insights(rows, []))


def test_cabinets_table_with_no_positive_revenue():
    from dashboard.views.summary_hero import CAB_SCALE, cabinet_rows, cabinet_scale, cabinets_html
    f = _hero_facts()
    f["revenue"], f["profit"] = [-100.0, -50.0], [-120.0, -60.0]
    rows = cabinet_rows(f, _hero_cabinets())
    assert cabinet_scale(rows) == CAB_SCALE and "Альфа" in cabinets_html(rows)


def test_pace_chart_shows_negative_revenue_below_zero():
    from datetime import date
    import re
    import pandas as pd
    from dashboard.views.summary_hero import H, PAD_B, PAD_T, pace_svg
    days = pd.DataFrame({"date": [date(2026, 11, 1), date(2026, 11, 2)], "cum": [1000.0, -500.0]})
    svg = pace_svg(days, days.iloc[0:0], 2, "x")
    ys = [float(y) for y in re.search(r'<path d="M([^"V]+)" fill="none" stroke="#A9B6FF"', svg).group(1).split()[1::2]]
    assert ys[1] == H - PAD_B and ys[0] == PAD_T                      # −500 at the bottom, 1 000 at the top
    assert "−500" in svg or "-500" in svg


def test_cabinet_tag_names_marketplace_and_cabinet():
    import pandas as pd
    from dashboard.views.products import cabinet_tag
    v = pd.DataFrame({"marketplace": ["wb", "ozon"], "cabinet": ["Perfetto", "Перфетто"]})
    assert list(cabinet_tag(v)) == ["WB · Perfetto", "Ozon · Перфетто"]


def test_cost_queue_groups_by_cabinet_and_article_biggest_first():
    import pandas as pd
    from dashboard.views.cogs import queue_rows
    miss = pd.DataFrame({"cabinet_id": [1, 1, 2], "cabinet": ["A", "A", "B"], "article": ["X", "X", "Y"],
                         "name": ["Валик", "Валик для спины", "Гиря"], "cost_missing_qty": [1, 2, 1],
                         "revenue": [100.0, 200.0, 900.0]})
    q = queue_rows(miss)
    assert list(q["article"]) == ["Y", "X"]
    assert q.loc[1, "qty"] == 3 and q.loc[1, "revenue"] == 300 and q.loc[1, "name"] == "Валик для спины"
    assert queue_rows(miss.iloc[0:0]).empty


def test_cost_queue_rejects_two_prices_for_all_cabinets():
    import pandas as pd
    from dashboard.views.cogs import ALL, queue_prices
    add = pd.DataFrame({"Артикул": ["X", "X", "Y"], "Для": [ALL, ALL, "Этот кабинет"],
                        "Кабинет": ["Ozon · A", "WB · B", "WB · B"], "Себестоимость, ₽/шт": [100.0, 120.0, 50.0]})
    rows, clash = queue_prices(add)
    assert clash == ["X"]
    add.loc[1, "Себестоимость, ₽/шт"] = 100.0
    rows, clash = queue_prices(add)
    assert clash == [] and len(rows) == 2 and list(rows["Кабинет"]) == [ALL, "WB · B"]


def test_cost_queue_clash_uses_the_normalized_article():
    import pandas as pd
    from dashboard.views.cogs import ALL, queue_prices
    add = pd.DataFrame({"Артикул": ["00000002479", "2479"], "Для": [ALL, ALL], "Кабинет": ["Ozon · A", "WB · B"],
                        "Себестоимость, ₽/шт": [100.0, 120.0]})
    assert queue_prices(add)[1] == ["00000002479", "2479"]
    add.loc[1, "Себестоимость, ₽/шт"] = 100.0
    rows, clash = queue_prices(add)
    assert clash == [] and len(rows) == 1


def test_a_row_opens_its_window_once():
    import streamlit as st
    from dashboard.common import picked_now
    st.session_state.clear()
    assert picked_now("t", ("k", 3)) is True
    assert picked_now("t", ("k", 3)) is False          # any other rerun with the same selection
    assert picked_now("t", None) is False              # deselected
    assert picked_now("t", ("k", 3)) is True           # picked again


def test_plural_forms():
    from dashboard.common import plural
    assert [plural(n, "товар", "товара", "товаров") for n in (1, 2, 5, 11, 21, 104)] == \
        ["товар", "товара", "товаров", "товаров", "товар", "товара"]


def test_compare_frame_one_column_per_product():
    from dashboard.selection import compare_frame
    sel = pd.DataFrame({"Артикул": ["A1", "A1", "B2"], "Кабинет": ["Ozon · X", "WB · Y", "Ozon · X"],
                        "Выручка, ₽": [1234.4, 0.0, None], "Маржа, %": [12.345, None, -3.0]})
    t = compare_frame(sel)
    assert list(t.columns) == ["A1 · Ozon · X", "A1 · WB · Y", "B2 · Ozon · X"]
    assert list(t.index) == ["Кабинет", "Выручка, ₽", "Маржа, %"]
    assert t.loc["Выручка, ₽"].tolist() == ["1 234", "0", "—"]
    assert t.loc["Маржа, %"].tolist() == ["12,3", "—", "-3,0"]


def test_compare_frame_same_article_and_cabinet_kept_apart():
    from dashboard.selection import compare_frame
    t = compare_frame(pd.DataFrame({"Артикул": ["A", "A"], "x": [1, 2]}))
    assert len(set(t.columns)) == 2


def test_compare_frame_no_negative_zero():
    from dashboard.selection import compare_frame
    t = compare_frame(pd.DataFrame({"Артикул": ["A"], "Хранение, % выручки": [-0.01], "Прибыль, ₽": [-0.3]}))
    assert t["A"].tolist() == ["0,0", "0"]


def test_clear_selection_renews_table_key():
    import streamlit as st
    from dashboard.selection import _clear, table_key
    k = table_key("t_sel", (1,))
    _clear("t_sel")
    assert table_key("t_sel", (1,)) != k
    assert table_key("t_sel", (1,)) == table_key("t_sel", (1,))
    st.session_state.pop("_clear_t_sel", None)
