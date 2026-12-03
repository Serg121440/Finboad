"""Price calculator for a single product in a marketplace cabinet."""

from datetime import date, timedelta
from decimal import Decimal, ROUND_DOWN
from math import isfinite

import pandas as pd
import streamlit as st
from sqlalchemy import select

from core.db import session
from core.models import CommissionTariff, SyncRun, now_msk
from dashboard.common import cabinet_label, data_version, loaded, num, pct, period_filters, result_for, rub
from dashboard.quality import quality_block, status_line
from dashboard.theme import ACCENT, ADS_COLOR, INFO, SPARE, WB_ACCENT, card
from dashboard.views.products import product_table
from dashboard.xlsx import MIME, to_xlsx
from pnl.engine import NO_SKU, cogs_lines
from pnl.pricing import PriceScenario
from pnl.tariffs import OZON_SCHEMES, WB_SCHEMES, subject_key

PERCENT_FORMAT = "%.6g"  # Strip trailing zeroes in the widget while retaining the returned value.
CUSTOM_PRICE = "При своей цене"
PRICE_MODES = {
    "При средней цене": "Средняя",
    "При цене безубыточности": "Безубыточность",
    "При целевой цене": "Целевая",
    CUSTOM_PRICE: "Своя цена",
}
UNIT_BASIS_KEY = "price_unit_basis"


def _product_label(sku: str, article: str, name: str) -> str:
    parts = [article] if article and article != sku else []
    if name and name not in (article, sku, f"SKU {sku} · нет в каталоге"):
        parts.append(name)
    return " · ".join([*parts, f"SKU {sku}"])


def _current_costs(f, choices: pd.DataFrame) -> pd.Series:
    data = loaded(f.date_from, f.date_to, tuple(f.cabinet_ids), data_version())
    items = choices[["article"]].assign(cabinet_id=f.cabinet_ids[0], date=now_msk().date(), qty=1)
    costs = cogs_lines(data, items)["cost"].set_axis(choices.index)
    return costs.where(costs.map(isfinite) & (costs >= 0))


def _historical_tax_rates(res, cabinet_id, entity_id, history: pd.DataFrame) -> pd.Series:
    facts = res.facts
    sales = facts.loc[(facts["cabinet_id"] == cabinet_id) & (facts["revenue"] > 0), ["sku", "month"]]
    taxes = res.taxes
    known = taxes[(taxes["entity_id"] == entity_id) & ~taxes["note"].fillna("").str.contains("не считается")]
    covered = sales["month"].isin(known["month"]).groupby(sales["sku"]).all()
    revenue = history["revenue"].where(history["revenue"] > 0)
    rates = (-(history["vat"] + history["tax"]) / revenue).clip(lower=0)
    return rates.where(covered.reindex(rates.index, fill_value=False))


def _historical_commission(row) -> tuple[Decimal, Decimal]:
    # Keep the existing estimate for the combined historical charge when splitting it for display.
    actual_acquiring = -Decimal(str(row.acquiring)) / Decimal(str(row.revenue))
    actual_total = max(Decimal(0), -Decimal(str(row.commission)) / Decimal(str(row.revenue)))
    return actual_total - actual_acquiring, actual_acquiring


def _commission_inputs(row, subject: object, key: str) -> tuple[Decimal, Decimal]:
    actual_commission, actual_acquiring = _historical_commission(row)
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
        default_commission = float(min(Decimal(100), max(Decimal(0), actual_commission * 100)))
        commission = st.number_input("Комиссия площадки без эквайринга, %",
                                     min_value=0.0, max_value=100.0,
                                     value=round(default_commission, 2),
                                     step=0.1, format=PERCENT_FORMAT, key=f"{key}_manual_commission")
        return Decimal(str(commission)) / 100, max(Decimal(0), actual_acquiring)
    return actual_commission, actual_acquiring


def _scenario(row, rates: tuple[Decimal, Decimal], cost: float, tax: Decimal, drr: Decimal,
              buyout: float) -> PriceScenario:
    return PriceScenario(
        commission_rate=rates[0], acquiring_rate=rates[1], tax_rate=tax, drr=drr,
        unit_cost=Decimal(str(cost)), logistics_per_buyout=Decimal(str(max(0.0, -row.logistics / row.net_qty))),
        other_per_buyout=Decimal(str(max(0.0, -(row.storage + row.penalties + row.services + row.other
                                               + row.other_common) / row.net_qty))),
        historical_buyout=Decimal(str(row.buyout_pct)) / 100, buyout=Decimal(str(buyout)) / 100,
    )


def _prices(scenario: PriceScenario, actual: Decimal, target: Decimal) -> dict[str, Decimal | None]:
    breakeven = scenario.minimum_price()
    goal = scenario.minimum_price(target)
    return {"При средней цене": actual,
            "При цене безубыточности": Decimal(breakeven) if breakeven is not None else None,
            "При целевой цене": Decimal(goal) if goal is not None else None}


def _unavailable(row) -> str:
    if row is None or row.net_qty <= 0 or row.revenue <= 0:
        return "Нужны положительная выручка и выкупы за вычетом возвратов"
    if not 0 < row.buyout_pct <= 100:
        return "Нужен положительный процент выкупа"
    return ""


def _excel_unit_report(choices: pd.DataFrame, history: pd.DataFrame, costs: pd.Series, taxes: pd.Series,
                       target: Decimal, drr: Decimal, fallback_tax: Decimal | None, header: list[str]) -> bytes:
    prices_rows = []
    costs_rows = []
    costs_columns = ["Артикул", "Товар", "SKU", "Сценарий", "Цена продавца, ₽", "Комиссия площадки, ₽",
                     "Эквайринг, ₽", "Логистика, ₽", "Прочие расходы МП, ₽", "Себестоимость, ₽",
                     "Реклама, ₽", "Налоги и НДС, ₽", "Прибыль до постоянных расходов, ₽", "Маржа, %"]
    for sku, article, name in choices.itertuples():
        row = history.loc[sku] if sku in history.index else None
        cost = costs[sku]
        tax = taxes.get(sku, float("nan"))
        tax_rate = Decimal(str(tax)) if pd.notna(tax) else fallback_tax
        status = _unavailable(row)
        actual = None
        if row is not None and row.net_qty > 0 and row.revenue > 0:
            actual = Decimal(str(row.revenue)) / Decimal(str(row.net_qty))
        result = {"Артикул": article, "Товар": name, "SKU": sku, "Статус": status,
                  "Выкупы за вычетом возвратов, шт": row.net_qty if row is not None else 0,
                  "Выкуп, %": row.buyout_pct if row is not None else None,
                  "Фактический ДРР, %": row.drr_rev if row is not None else None,
                  "Себестоимость, ₽": cost, "Налоги и НДС, %": float(tax_rate * 100) if tax_rate is not None else None,
                  "Средняя цена, ₽": float(actual) if actual is not None else None,
                  "Цена безубыточности, ₽": None, "Целевая цена, ₽": None,
                  "Прибыль при средней цене, ₽": None, "Маржа при средней цене, %": None}
        prices_rows.append(result)
        if status:
            continue
        if pd.isna(cost) or tax_rate is None:
            missing = " и ".join(label for label, absent in (("себестоимости", pd.isna(cost)),
                                                              ("ставки налога", tax_rate is None)) if absent)
            result["Статус"] = f"Нет {missing}"
            continue
        scenario = _scenario(row, _historical_commission(row), cost, tax_rate, drr, row.buyout_pct)
        prices = _prices(scenario, actual, target)
        floor, goal = prices["При цене безубыточности"], prices["При целевой цене"]
        result.update({"Цена безубыточности, ₽": int(floor) if floor is not None else None,
                       "Целевая цена, ₽": int(goal) if goal is not None else None,
                       "Статус": ("Расходы не покрываются" if floor is None
                                  else "Целевая маржа недостижима" if goal is None else "Рассчитано")})
        for label, price in prices.items():
            if price is None:
                continue
            lines = scenario.breakdown(price)
            profit = sum(lines.values())
            margin = float(profit / price * 100)
            if label == "При средней цене":
                result["Прибыль при средней цене, ₽"] = float(profit)
                result["Маржа при средней цене, %"] = margin
            costs_rows.append([article, name, sku, label, *map(float, lines.values()), float(profit), margin])
    return to_xlsx([("Цены и маржа", pd.DataFrame(prices_rows)),
                    ("Расходы на выкуп", pd.DataFrame(costs_rows, columns=costs_columns))], header)


def _price_in_rubles(price: Decimal) -> str:
    if price == price.to_integral_value():
        return rub(price)
    return f"{price:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def _show_unit_budget(scenario: PriceScenario, prices: dict[str, Decimal | None], target: Decimal,
                      product_key: str) -> Decimal | None:
    available = {label: price for label, price in prices.items() if price is not None}
    options = [*available, CUSTOM_PRICE]
    custom_price = None
    with card():
        heading, control = st.columns([1.2, 1.8], vertical_alignment="center")
        heading.markdown("**Расходы на один выкуп**")
        if st.session_state.get(UNIT_BASIS_KEY) not in options:
            st.session_state[UNIT_BASIS_KEY] = "При средней цене"
        mode = control.segmented_control("Цена для разбивки расходов", options,
                                         format_func=PRICE_MODES.__getitem__, key=UNIT_BASIS_KEY,
                                         label_visibility="collapsed") or "При средней цене"
        if mode == CUSTOM_PRICE:
            key = f"price_manual_{product_key}"
            saved_key = f"saved_{key}"
            breakeven = available.get("При цене безубыточности")
            default = float(breakeven or available["При средней цене"])
            # Keep the draft when the input is hidden while viewing another scenario.
            price_input, _ = st.columns([1, 2])
            value = price_input.number_input("Своя цена продавца, ₽", min_value=0.01, step=1.0, format="%.2f",
                                             value=st.session_state.get(saved_key, max(0.01, round(default, 2))), key=key)
            st.session_state[saved_key] = value
            custom_price = Decimal(str(value)).quantize(Decimal("0.01"))
            price = custom_price
            if breakeven is not None:
                diff = price - breakeven
                direction = "выше" if diff > 0 else "ниже"
                st.caption(f"На {_price_in_rubles(abs(diff))} {direction} цены безубыточности" if diff
                           else "Совпадает с ценой безубыточности")
        else:
            price = available[mode]
        lines = scenario.breakdown(price)
        profit = sum(lines.values())
        profit_label = "Убыток на выкуп" if profit < 0 else "Прибыль на выкуп"
        profit_amount = "меньше 1 ₽" if profit and not round(profit) else rub(abs(profit))
        expenses = price - profit
        budget = price * (1 - target)
        gap = budget - expenses
        shown_gap = abs(round(budget) - round(expenses))
        gap_label = rub(shown_gap) if shown_gap else "меньше 1 ₽"
        if target == 0 and 0 <= gap < 1:
            tone, status = "", "На границе безубыточности"
        elif gap < 0:
            tone, status = "neg", f"Перебор · {gap_label}"
        elif gap > 0:
            tone, status = "pos", f"В норме · запас {gap_label}"
        else:
            tone, status = "pos", "На лимите расходов"

        parts = [
            ("Комиссия и эквайринг", -lines["Комиссия площадки"] - lines["Эквайринг"], ACCENT),
            ("Себестоимость", -lines["Себестоимость"], WB_ACCENT),
            ("Логистика", -lines["Логистика"], INFO),
            ("Реклама", -lines["Реклама"], ADS_COLOR),
            ("Налоги и НДС", -lines["Налоги и НДС"], "#64748B"),
            ("Прочие расходы МП", -lines["Прочие расходы МП"], SPARE),
            ("Прибыль", profit, "var(--fb-pos)")]
        parts = [(label, value, color) for label, value, color in parts if value > 0]
        scale = max(price, expenses)
        segments = "".join(f'<i style="width:{value / scale * 100:.4f}%;background:{color}"></i>'
                           for _, value, color in parts)
        legend = "".join(f'<span><i style="background:{color}" aria-hidden="true"></i>'
                         f'{label} <strong>{rub(value) if round(value) else "меньше 1 ₽"} · '
                         f'{pct(value / price)}</strong></span>'
                         for label, value, color in parts)
        over_price_mark = ""
        marks = "Штриховая отметка — лимит расходов."
        if expenses > price and budget < price:
            over_price_mark = f'<u class="fb-unit-price-mark" style="left:{price / scale * 100:.4f}%"></u>'
            marks += " Сплошная — цена выкупа."
        drr_limit = scenario.drr_limit(price, target)
        drr_label = "Целевая маржа недостижима даже при ДРР 0 %"
        if drr_limit >= 0:
            cap = (drr_limit * 100).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            drr_label = f"Допустимый ДРР до {format(cap, 'f').rstrip('0').rstrip('.').replace('.', ',')} %"

        st.html(f"""
        <section class="fb-unit-breakdown" aria-label="Разбивка расходов по сценарию">
          <div class="fb-unit-totals">
            <span>Цена продавца <strong>{_price_in_rubles(price) if custom_price is not None else rub(price)}</strong></span>
            <span>{profit_label} <strong>{profit_amount}</strong></span>
            <span>Маржа по сценарию <strong>{pct(profit / price)}</strong></span>
          </div>
          <div class="fb-stack fb-unit-bar" aria-hidden="true">{segments}
            <u class="fb-unit-limit-mark" style="left:{budget / scale * 100:.4f}%"></u>{over_price_mark}
          </div>
          <div class="fb-unit-marks">{marks}</div>
          <div class="fb-legend fb-unit-legend">{legend}</div>
          <div class="fb-unit-signals">
            <div class="fb-unit-signal {tone}"><strong>{status}</strong>
              <span>Расходы {rub(expenses)} · лимит {rub(budget)} для маржи {pct(target)}</span>
            </div>
            <div class="fb-unit-signal"><strong>{drr_label}</strong><span>Плановый ДРР {pct(scenario.drr)}</span></div>
          </div>
        </section>
        """)
    return custom_price


def _show_prices(summary, scenario: PriceScenario, actual_price: Decimal, target: Decimal, product_key: str) -> None:
    prices = _prices(scenario, actual_price, target)
    breakeven, goal = prices["При цене безубыточности"], prices["При целевой цене"]
    same_price = breakeven is not None and goal == breakeven
    title = "Цена безубыточности · маржа 0 %" if target == 0 else f"Цена для маржи {pct(target)}"
    floor_reference = ""
    if target > 0 and not same_price:
        floor_reference = ('<div class="fb-price-reference-row">'
                           f'<span>Цена безубыточности</span><strong>{rub(breakeven)}</strong></div>')
    profit_at_actual = sum(scenario.breakdown(actual_price).values())
    result_tone = ""
    at_average = "Около 0 ₽ на выкуп"
    if round(profit_at_actual) < 0:
        result_tone, at_average = "loss", f"Убыток {rub(abs(profit_at_actual))} на выкуп"
    elif round(profit_at_actual) > 0:
        result_tone, at_average = "gain", f"Прибыль {rub(profit_at_actual)} на выкуп"

    if goal is None:
        goal_note = ("Расходы не покрываются при любой цене" if breakeven is None
                     else "При этих условиях целевая маржа недостижима")
    else:
        difference = goal - round(actual_price)
        direction = "выше" if difference > 0 else "ниже"
        goal_note = (f"На {rub(abs(difference))} {direction} средней цены" if difference
                     else "Совпадает со средней ценой")
        if same_price and target > 0:
            goal_note += " · совпадает с безубыточностью при округлении"

    summary.html(f"""
    <section class="fb-price-result" aria-label="Результат расчёта цены">
      <div class="fb-price-grid">
        <div class="fb-price-target">
          <span class="fb-price-target-label">{title}</span>
          <strong class="fb-price-target-value">{rub(goal)}</strong>
          <span class="fb-price-target-note">{goal_note}</span>
        </div>
        <div class="fb-price-reference">
          <div class="fb-price-reference-row">
            <span>Средняя цена выкупа</span><strong>{rub(actual_price)}</strong>
            <span class="fb-price-at-average {result_tone}">{at_average} по сценарию</span>
          </div>
          {floor_reference}
        </div>
      </div>
    </section>
    """)

    if same_price:
        prices.pop("При целевой цене")
        if st.session_state.get(UNIT_BASIS_KEY) == "При целевой цене":
            st.session_state[UNIT_BASIS_KEY] = "При цене безубыточности"
    custom_price = _show_unit_budget(scenario, prices, target, product_key)
    if custom_price is not None:
        prices[CUSTOM_PRICE] = custom_price
    columns = {}
    for label, price in prices.items():
        if price is None:
            continue
        lines = scenario.breakdown(price)
        profit = sum(lines.values())
        columns[label] = {key: rub(value) for key, value in lines.items()}
        if label == CUSTOM_PRICE:
            columns[label]["Цена продавца"] = _price_in_rubles(price)
        columns[label]["Прибыль до постоянных расходов"] = rub(profit)
        columns[label]["Маржа"] = pct(profit / price)
    with st.expander("Таблица расходов на один выкуп"):
        st.dataframe(pd.DataFrame(columns).rename_axis("На 1 выкуп").reset_index(), hide_index=True)


def _product_inputs(f, row, catalog: pd.DataFrame, cost: float, rate: float, drr: Decimal,
                    buyout_col, summary) -> PriceScenario | None:
    historical_buyout = float(row.buyout_pct)
    current_cost = float(cost) if pd.notna(cost) else None
    tax_rate = float(rate) if pd.notna(rate) else None
    tax_pct = round(tax_rate * 100, 2) if tax_rate is not None else None
    default_buyout = max(0.01, round(historical_buyout, 2))
    key = f"price_{row.cabinet_id}_{row.sku}_{f.date_from}_{f.date_to}"
    buyout = buyout_col.number_input("Выкуп в сценарии, %", min_value=0.01, max_value=100.0,
                                     value=default_buyout, step=1.0, format=PERCENT_FORMAT,
                                     key=f"{key}_buyout_{historical_buyout}",
                                     help="По умолчанию берётся фактический выкуп. При меньшем выкупе логистика на штуку растёт.")
    costs_summary = st.empty()
    with st.expander("Комиссия, себестоимость и налоги", expanded=current_cost is None or tax_rate is None):
        if row.marketplace == "ozon" and f.date_from < date(2026, 12, 1) <= now_msk().date():
            st.caption("С 1 декабря 2026 года Ozon считает комиссию по новым правилам. Ставка по начислениям "
                       "относится к выбранному периоду.")
        subject = catalog.at[row.sku, "category"] if row.sku in catalog.index else ""
        rates = _commission_inputs(row, subject, key)
        a, b = st.columns(2)
        cost = a.number_input("Себестоимость, ₽/шт.", min_value=0.0, value=current_cost, step=1.0,
                              format="%.2f", key=f"{key}_cost_{current_cost}",
                              help="Подставляется действующая себестоимость из FINBOARD. Правка действует в сценарии.")
        tax = b.number_input("Налоги и НДС, % выручки", min_value=0.0, value=tax_pct, step=0.1,
                             format=PERCENT_FORMAT, key=f"{key}_tax_{tax_pct}",
                             help="Берётся доля из отчёта. Если данных о налогах за период нет, укажите долю вручную.")
    costs_summary.caption(f"В сценарии · комиссия {pct(rates[0])} · эквайринг {pct(rates[1])} · "
                          f"себестоимость {rub(cost)} · налоги {pct(tax / 100 if tax is not None else None)}")
    if cost is None or tax is None:
        missing = " и ".join(label for label, value in (("себестоимость", cost), ("долю налогов", tax))
                               if value is None)
        summary.info(f"Чтобы увидеть цены, введите {missing} в настройках сценария.")
        return None
    if buyout == default_buyout:
        buyout = historical_buyout
    if tax_rate is not None and tax == tax_pct:
        tax = tax_rate * 100
    return _scenario(row, rates, cost, Decimal(str(tax)) / 100, drr, buyout)


def render() -> None:
    st.subheader("Калькулятор цены")
    st.caption("Подберите цену продавца под целевую маржу и плановый ДРР. Расчёт на один выкуп до постоянных расходов.")
    search_slot = st.container()
    f = period_filters("price", single_cabinet=True)
    if f is None:
        st.info("Добавьте кабинет, чтобы рассчитать цену.")
        return
    res = result_for(f)
    issues = quality_block(f, res, key="price_quality", compact=True, scopes=("data", "ads"))
    cabinet_id = f.cabinet_ids[0]
    cabinet = f.cabinets.set_index("id").loc[cabinet_id]
    _, products = product_table(f, res)
    history = products[products["sku"] != NO_SKU].sort_values("revenue", ascending=False).set_index("sku", drop=False)
    catalog = res.products.loc[res.products["cabinet_id"] == cabinet_id].set_index("sku")
    choices = pd.concat([history[["article", "name"]], catalog[["article", "name"]]]).fillna("")
    choices = choices[~choices.index.duplicated()]
    if choices.empty:
        st.info("В кабинете пока нет товаров для расчёта.")
        return
    labels = {sku: _product_label(sku, article, name) for sku, article, name in choices.itertuples()}
    with search_slot.container(border=True, key="price-search"):
        picker, export = st.columns([3, 1.4], vertical_alignment="bottom")
        sku = picker.selectbox(":material/search: Поиск по артикулу", list(labels), format_func=labels.__getitem__,
                               index=None, placeholder="Введите артикул, название или SKU",
                               key=f"price_product_{cabinet_id}")
        export_slot = export.container()

    costs = _current_costs(f, choices)
    taxes = _historical_tax_rates(res, cabinet_id, cabinet.entity_id, history)
    row = history.loc[sku] if sku in history.index else None
    unavailable = _unavailable(row) if sku is not None else ""
    if unavailable:
        st.info(f"{unavailable}. Выберите другой период или товар.")
    if row is not None and not unavailable:
        st.caption(f"Факт за период · выкуплено {num(row.net_qty)} шт. за вычетом возвратов · "
                   f"выкуп {pct(row.buyout_pct / 100)} · ДРР {pct(row.drr_rev / 100)} · "
                   f"логистика {rub(max(0.0, -row.logistics / row.net_qty))} на выкуп")
        if row.unknown_qty > 0:
            st.caption("Выкуп оценён по доле заказов без отмен. У части заказов отсутствует статус.")
    summary = st.container()
    scenario = None
    with card():
        st.markdown("**Сценарий цены**")
        has_row = row is not None and not unavailable
        cols = st.columns(3 if has_row else 2)
        margin_pct = cols[0].number_input("Целевая маржа, %", 0.0, 100.0, 15.0, step=1.0,
                                           format=PERCENT_FORMAT, key="price_target_margin",
                                           help="При марже 0 % цель совпадает с ценой безубыточности.")
        drr_pct = cols[1].number_input("Плановый ДРР, % выручки", 0.0, 100.0, 10.0, step=1.0,
                                        format=PERCENT_FORMAT, key="price_target_drr",
                                        help="Доля рекламных расходов в выручке для новой цены.")
        target, drr = Decimal(str(margin_pct)) / 100, Decimal(str(drr_pct)) / 100
        if has_row:
            scenario = _product_inputs(f, row, catalog, costs[sku], taxes[sku], drr, cols[2], summary)

    with export_slot.popover("Excel по всем товарам", icon=":material/download:", width="stretch"):
        period = f"{f.date_from:%d.%m.%Y} – {f.date_to:%d.%m.%Y}"
        settings = f"Целевая маржа {pct(target)} · плановый ДРР {pct(drr)}"
        st.caption(f"{cabinet_label(cabinet)} · {period}")
        st.caption(settings)
        st.caption("Комиссия и выкуп по данным каждого товара за период, себестоимость на сегодня.")
        fallback_pct = st.number_input("Налоги и НДС при отсутствии данных, %", min_value=0.0, value=None, step=0.1,
                                       format=PERCENT_FORMAT, key=f"price_export_tax_{cabinet_id}",
                                       help="Ставка для товаров, по которым нет данных о налогах за период.")
        fallback_tax = Decimal(str(fallback_pct)) / 100 if fallback_pct is not None else None
        header = [f"Юнит-экономика на один выкуп · {cabinet_label(cabinet)} · {period}", settings,
                  "Комиссия по начислениям · фактический выкуп · действующая себестоимость",
                  f"Налоги при отсутствии данных {pct(fallback_tax)}", status_line(issues)]
        st.download_button("Скачать юнитку всех товаров",
                           lambda: _excel_unit_report(choices, history, costs, taxes, target, drr, fallback_tax, header),
                           file_name=f"юнит-экономика_{f.date_from:%Y%m%d}_{f.date_to:%Y%m%d}.xlsx", mime=MIME,
                           type="primary", on_click="ignore")

    if scenario is None:
        return
    _show_prices(summary, scenario, Decimal(str(row.revenue)) / Decimal(str(row.net_qty)), target, f"{cabinet_id}_{sku}")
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
