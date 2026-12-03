"""Price calculator for a single product in a marketplace cabinet."""

from datetime import date, timedelta
from decimal import Decimal
from math import isfinite

import pandas as pd
import streamlit as st
from sqlalchemy import select

from core.db import session
from core.models import CommissionTariff, SyncRun, now_msk
from dashboard.common import data_version, loaded, num, pct, period_filters, result_for, rub
from dashboard.quality import quality_block
from dashboard.theme import card
from dashboard.views.products import product_table
from pnl.engine import NO_SKU, cogs_lines
from pnl.pricing import PriceScenario
from pnl.tariffs import OZON_SCHEMES, WB_SCHEMES, subject_key


def _current_cost(f, row) -> float | None:
    data = loaded(f.date_from, f.date_to, tuple(f.cabinet_ids), data_version())
    item = pd.DataFrame([{"cabinet_id": row.cabinet_id, "article": row.article,
                          "date": now_msk().date(), "qty": 1}])
    cost = float(cogs_lines(data, item).loc[0, "cost"])
    return cost if isfinite(cost) and cost >= 0 else None


def _historical_tax_rate(res, entity_id, row) -> float | None:
    facts = res.facts
    has_revenue = (facts["cabinet_id"] == row.cabinet_id) & (facts["sku"] == row.sku) & (facts["revenue"] > 0)
    months = set(facts.loc[has_revenue, "month"])
    taxes = res.taxes
    known = taxes[(taxes["entity_id"] == entity_id) & ~taxes["note"].fillna("").str.contains("не считается")]
    if not months or not months.issubset(known["month"]):
        return None
    return max(0.0, -(row.vat + row.tax) / row.revenue)


def _commission_inputs(row, subject: object, key: str) -> tuple[Decimal, Decimal]:
    # Keep the existing estimate for the combined historical charge when splitting it for display.
    actual_acquiring = -Decimal(str(row.acquiring)) / Decimal(str(row.revenue))
    actual_total = max(Decimal(0), -Decimal(str(row.commission)) / Decimal(str(row.revenue)))
    actual_commission = actual_total - actual_acquiring
    ozon = row.marketplace == "ozon"
    target = row.article if ozon else subject_key(subject)
    cabinet_id = int(row.cabinet_id)
    with session() as s:
        tariffs = {rate.scheme: (rate.percent, rate.fetched_at) for rate in s.scalars(
            select(CommissionTariff).where(CommissionTariff.cabinet_id == cabinet_id,
                                           CommissionTariff.target == target))}
        status = s.scalar(select(SyncRun.status).where(SyncRun.cabinet_id == cabinet_id,
                                                       SyncRun.stream == "tariffs")
                          .order_by(SyncRun.id.desc()).limit(1))

    st.caption(f"По начислениям за период · комиссия {pct(actual_commission)} · эквайринг {pct(actual_acquiring)}")
    schemes = [name for name in (OZON_SCHEMES if ozon else WB_SCHEMES) if name in tariffs]
    modes = ["По начислениям", "По тарифу площадки", "Вручную"] if schemes else ["По начислениям", "Вручную"]
    mode = st.radio("Источник комиссии для расчёта", modes, horizontal=True, key=f"{key}_commission_{bool(schemes)}")
    tariff = None
    if schemes:
        label = "Предельный тариф Ozon" if ozon else "Базовый тариф WB"
        col, detail = st.columns([1, 2], vertical_alignment="center")
        scheme = col.selectbox("Схема продажи", schemes, key=f"{key}_scheme_{'_'.join(schemes)}")
        tariff, fetched_at = tariffs[scheme]
        detail.caption(f"{label} · **{pct(tariff / 100)}** · получен {fetched_at:%d.%m.%Y в %H:%M} МСК")
        if status == "error" or now_msk() - fetched_at >= timedelta(days=2):
            st.warning("Показан последний полученный тариф. Чтобы проверить актуальность, нажмите «Обновить данные».")
        if ozon and mode == "По тарифу площадки":
            st.caption("Тариф Ozon отражает предельную ставку для карточки. Фактическое удержание зависит от скидки "
                       "покупателя. При переходе в другой ценовой диапазон проверьте ставку для новой цены.")
    else:
        st.caption("Тариф для товара пока недоступен. Его можно задать вручную или обновить данные кабинета.")

    if mode == "По тарифу площадки" and tariff is not None:
        return Decimal(str(tariff)) / 100, max(Decimal(0), actual_acquiring)
    if mode == "Вручную":
        commission = st.number_input("Комиссия площадки без эквайринга, %",
                                     min_value=0.0, max_value=100.0,
                                     value=float(min(Decimal(100), max(Decimal(0), actual_commission * 100))),
                                     step=0.1, format="%.4f", key=f"{key}_manual_commission")
        return Decimal(str(commission)) / 100, max(Decimal(0), actual_acquiring)
    return actual_commission, actual_acquiring


def _show_prices(scenario: PriceScenario, actual_price: Decimal, target: Decimal) -> None:
    breakeven = scenario.minimum_price()
    goal = scenario.minimum_price(target)
    current, floor, desired = st.columns(3)
    current.metric("Средняя цена выкупа", rub(actual_price))
    floor.metric("Цена безубыточности", rub(breakeven))
    desired.metric("Цена для целевой маржи", rub(goal))
    if breakeven is None:
        st.warning("При заданных долях комиссии, налогов и ДРР положительная цена не покрывает расходы.")
    elif goal is None:
        st.warning("При заданных долях комиссии, налогов и ДРР достичь целевой маржи нельзя.")

    prices = {"При средней цене": actual_price}
    if breakeven is not None:
        prices["При цене безубыточности"] = Decimal(breakeven)
    if goal is not None:
        prices["При целевой цене"] = Decimal(goal)
    columns = {}
    for label, price in prices.items():
        lines = scenario.breakdown(price)
        profit = sum(lines.values())
        columns[label] = {key: rub(value) for key, value in lines.items()}
        columns[label]["Прибыль до постоянных расходов"] = rub(profit)
        columns[label]["Маржа"] = pct(profit / price)
    st.dataframe(pd.DataFrame(columns).rename_axis("На 1 выкуп").reset_index(), hide_index=True)


def render() -> None:
    st.subheader("Калькулятор цены")
    st.caption("Подберите цену продавца под целевую маржу и плановый ДРР. Расчёт на один выкуп до постоянных расходов.")
    f = period_filters("price", single_cabinet=True)
    if f is None:
        st.info("Добавьте кабинет, чтобы рассчитать цену.")
        return
    res = result_for(f)
    if res.facts.empty:
        st.info("За этот период нет начислений. Выберите другой период или обновите данные.")
        return
    quality_block(f, res, key="price_quality", compact=True, scopes=("data",))

    cabinet_id = f.cabinet_ids[0]
    _, products = product_table(f, res)
    history = products[products["sku"] != NO_SKU].sort_values("revenue", ascending=False).set_index("sku", drop=False)
    catalog = res.products.loc[res.products["cabinet_id"] == cabinet_id].set_index("sku")
    choices = pd.concat([history.loc[(history["sold"] > 0) | (history["ordered_qty"] > 0), ["article", "name"]],
                         catalog[["article", "name"]]]).fillna("")
    choices = choices[~choices.index.duplicated()]
    if choices.empty:
        st.info("В кабинете пока нет товаров для расчёта.")
        return
    labels = {sku: f"{item.article or sku} · {item.name or 'Без названия'} · SKU {sku}"
              for sku, item in choices.iterrows()}
    sku = st.selectbox("Товар", list(labels), format_func=labels.__getitem__, index=None,
                       placeholder="Найдите товар по артикулу или названию", key=f"price_product_{cabinet_id}")
    if sku is None:
        return
    if sku not in history.index or history.at[sku, "net_qty"] <= 0 or history.at[sku, "revenue"] <= 0:
        st.info("Для расчёта нужен период с положительной выручкой и выкупами за вычетом возвратов.")
        return
    row = history.loc[sku]
    historical_buyout = float(row.buyout_pct)
    if not 0 < historical_buyout <= 100:
        st.info("Для расчёта логистики нужен положительный процент выкупа. Выберите период с завершёнными заказами.")
        return

    unit_logistics = max(0.0, -row.logistics / row.net_qty)
    other_per_buyout = max(0.0, -(row.storage + row.penalties + row.services + row.other
                                 + row.other_common) / row.net_qty)
    current_cost = _current_cost(f, row)
    entity_id = f.cabinets.set_index("id").at[cabinet_id, "entity_id"]
    tax_rate = _historical_tax_rate(res, entity_id, row)
    tax_pct = round(tax_rate * 100, 4) if tax_rate is not None else None
    default_buyout = max(0.01, round(historical_buyout, 4))
    key = f"price_{cabinet_id}_{sku}_{f.date_from}_{f.date_to}"
    st.caption(f"Выкуплено за период {num(row.net_qty)} шт. за вычетом возвратов · "
               f"логистика {rub(unit_logistics)} на выкуп · "
               f"выкуп {pct(historical_buyout / 100)}.")
    if row.unknown_qty > 0:
        st.caption("Выкуп оценён по доле заказов без отмен. У части заказов отсутствует статус.")
    if row.marketplace == "ozon" and f.date_from < date(2026, 12, 1) <= now_msk().date():
        st.caption("С 1 декабря 2026 года Ozon считает комиссию по новым правилам. Фактическая ставка здесь "
                   "относится к выбранному периоду.")
    with card():
        subject = catalog.at[sku, "category"] if sku in catalog.index else ""
        commission_rate, acquiring_rate = _commission_inputs(row, subject, key)
        a, b, c = st.columns(3)
        margin = a.number_input("Целевая маржа, %", 0.0, 100.0, 15.0, step=1.0, key="price_target_margin")
        drr = b.number_input("Плановый ДРР, % выручки", 0.0, 100.0, 10.0, step=1.0, key="price_target_drr")
        buyout = c.number_input("Выкуп в сценарии, %", min_value=0.01, max_value=100.0,
                               value=default_buyout, step=1.0, format="%.4f",
                               key=f"{key}_buyout_{historical_buyout}")
        a, b = st.columns(2)
        cost = a.number_input("Себестоимость, ₽/шт.", min_value=0.0, value=current_cost, step=1.0,
                              format="%.2f", key=f"{key}_cost_{current_cost}",
                              help="Подставляется действующая себестоимость из FINBOARD. Правка применяется к сценарию.")
        tax = b.number_input("Налоги и НДС, % выручки", min_value=0.0, value=tax_pct, step=0.1, format="%.4f",
                             key=f"{key}_tax_{tax_pct}",
                             help="Средняя доля налогов в выручке товара за выбранный период. Можно задать свою.")
        if cost is None or tax is None:
            missing = " и ".join(label for label, value in (("себестоимость", cost), ("долю налогов", tax))
                                 if value is None)
            st.info(f"Чтобы рассчитать цену, введите {missing}.")
            return

    if buyout == default_buyout:
        buyout = historical_buyout
    scenario = PriceScenario(
        commission_rate=commission_rate, acquiring_rate=acquiring_rate, tax_rate=Decimal(str(tax)) / 100,
        drr=Decimal(str(drr)) / 100, unit_cost=Decimal(str(cost)), logistics_per_buyout=Decimal(str(unit_logistics)),
        other_per_buyout=Decimal(str(other_per_buyout)), historical_buyout=Decimal(str(historical_buyout)) / 100,
        buyout=Decimal(str(buyout)) / 100,
    )
    _show_prices(scenario, Decimal(str(row.revenue)) / Decimal(str(row.net_qty)), Decimal(str(margin)) / 100)
    with st.expander("Как считаем цену"):
        st.markdown(
            "- Комиссия, эквайринг, налоги и реклама считаются как доли цены продавца. Комиссия зависит от "
            "выбранного источника. Эквайринг и налоги за выбранный период служат оценкой для новой цены.\n"
            "- Логистика на выкуп равна фактической логистике на штуку × фактический выкуп ÷ выкуп в сценарии. "
            "Так при изменении выкупа сохраняется оценка логистики на заказ.\n"
            "- Прочие расходы площадки берём на выкуп из отчёта, включая распределённые расходы кабинета. "
            "Если по статье преобладали компенсации, её расход для сценария равен нулю.\n"
            "- Минимальная цена округляется вверх до целого рубля. Расчёт использует условия логистики "
            "выбранного периода."
        )
