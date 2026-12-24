"""Revenue and advertising by Ozon order week."""

from datetime import timedelta

import pandas as pd
import streamlit as st

from core.models import now_msk
from dashboard.common import (
    _loaded_intervals, access, data_version, loaded, merge_intervals, missing_days, num, period_filters, rub,
)
from dashboard.selection import table_key
from dashboard.theme import kpi_card
from dashboard.xlsx import MIME, to_xlsx
from pnl.cohorts import HISTORY_DAYS, order_reconciliation, weekly_cohorts
from sync.store import ozon_order_totals, ozon_order_units

LABELS = {
    "period": "Даты заказов",
    "status": "Статус недели",
    "ordered": "В отправлениях, шт",
    "buyer_amount": "По отчёту об отправлениях, ₽",
    "cancelled_amount": "Отмены без продажи, ₽",
    "refund_amount": "Сумма возвратов, ₽",
    "open_amount": "В открытых заказах, ₽",
    "pending_qty": "В открытых заказах, шт",
    "priced_qty": "В прогнозе по цене отправления, шт",
    "unpriced_qty": "Нет цены отправления, шт",
    "unestimated_amount": "Открытые заказы без прогноза выручки, ₽",
    "revenue": "Выручка по начислениям, ₽",
    "forecast": "Ещё ожидается, ₽",
    "projected_revenue": "Факт + оценка, ₽",
    "ads": "Расходы на рекламу, ₽",
    "drr": "ДРР к факту + оценке, %",
    "result": "Результат по начислениям после рекламы, ₽",
    "delivered_pending": "Доставлено без начислений, шт",
    "transit_pending": "В работе и доставке, шт",
    "unestimated_qty": "Без оценки, шт",
    "sold": "Продано по начислениям, шт",
    "returned": "Возвраты, шт",
    "cancelled_qty": "Отмены и отказы без продажи, шт",
    "services": "Услуги и компенсации по заказам, ₽",
    "cogs": "Себестоимость по начислениям, ₽",
    "profit_forecast_revenue": "Выручка, учтённая в прогнозе результата, ₽",
    "forecast_expenses": "Будущие расходы с учётом корректировок, ₽",
    "forecast_result": "Результат с учётом оценённых заказов, ₽",
    "profit_unestimated_qty": "Без оценки результата, шт",
}

PROFIT_ONLY = {
    "result", "cogs", "profit_forecast_revenue", "forecast_expenses", "forecast_result", "profit_unestimated_qty",
}

SUMMARY_COLUMNS = {
    "period": "Неделя заказа",
    "forecast": "Ещё выручки, ₽",
    "profit_forecast_revenue": "Из неё в расчёте прибыли, ₽",
    "result": "Результат сейчас, ₽",
    "forecast_expenses": "Будущие расходы, ₽",
    "forecast_result": "С прогнозом, ₽",
    "coverage": "Охват прибыли",
    "status": "Статус",
}

MATCHING_NOTE = (
    "Продажи, возвраты и услуги с номером отправления отнесены к неделе заказа. "
    "Реклама без номера отправления учитывается по дате начисления."
)
RESULT_NOTE = (
    "Результат после рекламы и себестоимости, до налогов и общих расходов кабинета. "
    "В оценке учтена уже списанная реклама."
)
EXPECTED = "По историческому выкупу"
ALL_KEPT = "Все открытые заказы выкупят"


def _show_weeks(weeks: pd.DataFrame, start, end, through, cabinet_id, show_costs: bool, scenario: str,
                *, order_total=None, analytics_qty=None, mismatches=(), complete=True, cabinet_name=""):
    complete_dates = weeks["week"].map(
        lambda week: f"{max(start, week):%d.%m.%Y} – {min(end, week + timedelta(days=6)):%d.%m.%Y}"
    )
    weeks = weeks.assign(period=complete_dates, status=weeks["is_open"].map(
        {True: "Предварительно", False: "Основные начисления получены"}
    ))
    pending = int(weeks["pending_qty"].sum())
    unestimated = int(weeks["unestimated_qty"].sum())
    future_revenue = weeks["forecast"].sum(min_count=1) if pending == 0 or unestimated < pending else None
    revenue = weeks["revenue"].sum()
    amount, sources = order_total or (None, set())
    source = {
        frozenset({"analytics"}): "Аналитика Ozon",
        frozenset({"postings"}): "Отчёт об отправлениях",
        frozenset({"analytics", "postings"}): "Аналитика и отправления",
    }.get(frozenset(sources), "Нет суммы за весь период")
    ordered = weeks["ordered"].sum()
    ordered_card, actual, forecast = st.columns(3)
    with ordered_card:
        qty_label = f"В отправлениях {num(ordered)} шт."
        if analytics_qty is not None:
            qty_label = f"В аналитике {num(analytics_qty)} шт. · {qty_label}"
        kpi_card("Заказано на сумму", rub(amount), source, note=qty_label)
    with actual:
        kpi_card("Выручка сейчас" if complete else "Выручка по части заказов", rub(revenue),
                 f"Начислено по {through:%d.%m.%Y}",
                 note=f"Продажи {num(weeks['sold'].sum())} шт. · Возвраты {num(weeks['returned'].sum())} шт.")
    with forecast:
        estimated_revenue = revenue + future_revenue if future_revenue is not None else None
        revenue_info = f"Ещё ожидается {rub(future_revenue)}" if pd.notna(future_revenue) else ""
        if unestimated:
            revenue_info = f"{revenue_info} · Без оценки {num(unestimated)} шт.".strip(" ·")
        label = "Выручка с частичной оценкой" if unestimated else "Выручка с прогнозом"
        kpi_card(label, rub(estimated_revenue), revenue_info,
                 note=f"Открытые заказы · оценено {num(pending - unestimated)} из {num(pending)} шт." if pending else "")
    if mismatches:
        dates = ", ".join(f"{day:%d.%m} ({num(a)} и {num(b)} шт.)" for day, a, b in mismatches[:4])
        more = f" и ещё {len(mismatches) - 4} дн." if len(mismatches) > 4 else ""
        st.warning(f"В аналитике и отправлениях Ozon разное количество товаров за {dates}{more}. "
                   "Прогноз учитывает только товары с отправлением.")
    bridge = order_reconciliation(weeks, float(amount) if amount is not None else None) if complete else pd.DataFrame()
    with st.expander("Как из заказов получается выручка"):
        st.caption("Сумма заказов включает отмены и возвраты. Начисления и прогноз привязаны к отправлениям. "
                   "Расхождение источников не распределяем по товарам.")
        if not bridge.empty:
            st.dataframe(bridge, hide_index=True, width="stretch", column_config={
                name: st.column_config.NumberColumn(format="%.2f ₽") for name in bridge.columns[1:]
            })
        elif weeks["unpriced_qty"].sum():
            st.caption(f"У {num(weeks['unpriced_qty'].sum())} шт. нет цены покупателя. "
                       "Для денежной сверки обновите данные за период.")
        elif ordered:
            st.caption("Денежная сверка появится после полной загрузки заказов и начислений.")
        priced = weeks["priced_qty"].sum()
        st.caption(f"Отмены и отказы без продажи {num(weeks['cancelled_qty'].sum())} шт. · "
                   f"Прогноз по цене отправления {num(priced)} шт. · "
                   f"По средней выручке товара {num(pending - unestimated - priced)} шт.")
    if show_costs:
        actual_result = weeks["result"].sum(min_count=len(weeks))
        missing = int(weeks["profit_unestimated_qty"].sum())
        effect = (weeks["forecast_result"] - weeks["result"]).sum(min_count=1)
        estimated_result = actual_result + effect if pending == 0 or missing < pending else None
        current_profit, future_profit = st.columns(2)
        with current_profit:
            kpi_card("Результат сейчас", rub(actual_result), "после рекламы и себестоимости")
        with future_profit:
            coverage = f"Оценено {num(pending - missing)} из {num(pending)} шт." if pending else ""
            label = "Результат с частичной оценкой" if missing else "Результат после завершения заказов"
            kpi_card(label, rub(estimated_result), coverage)
        if missing > unestimated:
            excluded = weeks["forecast"].sum() - weeks["profit_forecast_revenue"].sum()
            st.caption(f"Для {num(missing - unestimated)} шт. известна только ожидаемая выручка "
                       f"({rub(excluded)}). В прогноз прибыли она не входит, пока не хватает данных о расходах.")

    weeks["coverage"] = [
        f"{num(total - missing)} из {num(total)} шт." if total else "—"
        for total, missing in zip(weeks["pending_qty"], weeks["profit_unestimated_qty"])
    ]
    summary_labels = SUMMARY_COLUMNS if show_costs else {
        "period": "Неделя заказа", "revenue": "Начислено, ₽", "forecast": "Ещё ожидается, ₽",
        "unestimated_qty": "Без оценки, шт", "status": "Статус",
    }
    summary = weeks[list(summary_labels)].rename(columns=summary_labels)
    if show_costs:
        st.caption("В «Ещё выручки» виден весь прогноз выручки. В прибыль входит только часть с оценкой расходов. "
                   "Выберите неделю для разбора.")
    event = st.dataframe(
        summary, hide_index=True, width="stretch", on_select="rerun", selection_mode="single-row",
        key=table_key("cohort_week", (cabinet_id, start, end, tuple(weeks["week"]))),
        column_config={
            name: st.column_config.NumberColumn(format="%.0f ₽", help=LABELS[key])
            for key, name in summary_labels.items() if name.endswith(", ₽")
        },
    )
    index = (event.selection.rows or [0])[0]
    _week_details(weeks.iloc[index], show_costs)
    if show_costs and weeks["missing_cost"].sum() > 0:
        st.caption("Результат за неделю появится, когда будет задана себестоимость всех её продаж и возвратов.")
    st.caption(MATCHING_NOTE)
    if show_costs:
        st.caption(RESULT_NOTE)
    labels = {key: title for key, title in LABELS.items() if show_costs or key not in PROFIT_ONLY}
    out = weeks.assign(ads=-weeks["ads"], cogs=-weeks["cogs"])[list(labels)].rename(columns=labels)
    header = [f"Ozon · {cabinet_name or cabinet_id} · Заказы {start:%d.%m.%Y} – {end:%d.%m.%Y}. Срез на {through:%d.%m.%Y}.",
              f"Сценарий · {scenario}", MATCHING_NOTE]
    if not complete:
        header.append("Данные неполные. Прогноз и денежная сверка недоступны.")
    if show_costs:
        header.append(RESULT_NOTE)
    header.append(f"Заказано на сумму {rub(amount)} · {source}. В отправлениях {num(ordered)} шт.")
    if analytics_qty is not None:
        header.append(f"В аналитике Ozon {num(analytics_qty)} шт.")
    sheets = [("Сводка", summary), ("Недели заказа", out)]
    if not bridge.empty:
        sheets.append(("Сверка выручки", bridge, ["#,##0.00 ₽;-#,##0.00 ₽"] * len(bridge)))
    if mismatches:
        sheets.append(("Расхождения", pd.DataFrame(mismatches, columns=["Дата", "В аналитике, шт", "В отправлениях, шт"])))
    st.download_button("Скачать Excel", to_xlsx(sheets, header),
                       file_name=f"недели_заказа_{start:%Y%m%d}_{end:%Y%m%d}.xlsx", mime=MIME)


def _week_details(row: pd.Series, show_costs: bool):
    with st.expander(f"Разбор недели · {row['period']}", expanded=True):
        st.caption(
            f"В отправлениях {num(row['ordered'])} шт. · Отменено без продажи {num(row['cancelled_qty'])} шт. · "
            f"Доставлено без начислений {num(row['delivered_pending'])} шт. · В работе и доставке "
            f"{num(row['transit_pending'])} шт."
        )
        st.write(f"Начислено {rub(row['revenue'])} · Ещё ожидается {rub(row['forecast'])} · "
                 f"Без прогноза выручки {num(row['unestimated_qty'])} шт.")
        if not show_costs:
            return
        if row["profit_unestimated_qty"] > 0:
            st.caption(f"Без прогноза результата {num(row['profit_unestimated_qty'])} шт. "
                       "По этим товарам пока не хватает истории начислений или себестоимости.")
        effect = (row["forecast_result"] - row["result"]
                  if pd.notna(row["forecast_result"]) and pd.notna(row["result"]) else None)
        values = [
            ("Выручка в расчёте результата", row["revenue"], row["profit_forecast_revenue"]),
            ("Услуги и корректировки Ozon", row["services"], row["forecast_services"]),
            ("Себестоимость", row["cogs"] if row["missing_cost"] == 0 else None, row["forecast_cogs"]),
            ("Реклама", row["ads"], None),
            ("Результат после рекламы", row["result"], effect),
        ]
        detail = pd.DataFrame([(label, rub(actual), rub(expected)) for label, actual, expected in values],
                              columns=["Показатель", "Уже учтено", "Ещё ожидается"])
        st.dataframe(detail, hide_index=True, width="stretch")
        st.markdown(f"**Результат с оценкой {rub(row['forecast_result'])}**")


def _quantity_check(orders, cabinet_id, start, end, daily):
    rows = orders[(orders["cabinet_id"] == cabinet_id) & orders["date"].between(start, end)
                  & (orders["qty"] > 0)]
    posted = rows.groupby("date")["qty"].sum().to_dict()
    mismatch = [(day, qty, posted.get(day, 0)) for day, qty in sorted(daily.items()) if qty != posted.get(day, 0)]
    total = sum(daily.values()) if len(daily) == (end - start).days + 1 else None
    return total, mismatch


def render():
    st.title("Прогноз по заказам Ozon")
    st.caption("Выручка и результат по неделям заказа. Заказы, которые ещё в пути или ждут начисления, входят в прогноз.")
    through = now_msk().date() - timedelta(days=1)
    f = period_filters("cohort", single_cabinet=True, marketplace="ozon", refresh_to=through)
    if f is None:
        st.info("Для отчёта нужен кабинет Ozon с заказами и начислениями из API.")
        return
    end = min(f.date_to, through)
    if f.date_from > end:
        st.info("Выберите период до вчерашнего дня включительно.")
        return
    cabinet_id = int(f.cabinet_ids[0])
    start = min(f.date_from, through - timedelta(days=HISTORY_DAYS))
    data = loaded(start, through, (cabinet_id,), data_version())
    finance = _loaded_intervals(("accruals",)).get(cabinet_id, [])
    orders = _loaded_intervals(("orders",)).get(cabinet_id, [])
    gaps = missing_days(finance, f.date_from, through) or missing_days(orders, f.date_from, end)
    imported = data.ledger[
        (data.ledger["cabinet_id"] == cabinet_id)
        & data.ledger["category"].isin(["sale", "return"])
        & (data.ledger["source"] == "xlsx")
    ]["date"]
    imported_in_period = imported.between(f.date_from, through).any()
    forecast_available = not (gaps or imported_in_period)
    finance_since = next((a for a, b in merge_intervals(finance) if a <= through <= b), through)
    orders_since = next((a for a, b in merge_intervals(orders) if a <= end <= b), end)
    history_from = max(through - timedelta(days=HISTORY_DAYS), finance_since, orders_since)
    if not imported.empty:
        history_from = max(history_from, imported.max() + timedelta(days=1))
    scenario = st.radio("Сценарий выкупа", [EXPECTED, ALL_KEPT], horizontal=True, disabled=not forecast_available)
    report = weekly_cohorts(
        data, cabinet_id, f.date_from, end, through, forecast_available=forecast_available,
        history_from=history_from, assume_all_kept=scenario == ALL_KEPT,
    )
    control = ozon_order_totals([cabinet_id], f.date_from, end).get(cabinet_id)
    units, mismatches = _quantity_check(
        data.orders, cabinet_id, f.date_from, end, ozon_order_units(cabinet_id, f.date_from, end),
    )
    if report.empty:
        if control is not None or units is not None:
            st.write(f"Заказано на сумму {rub(control[0] if control else None)} · В аналитике {num(units)} шт.")
        st.info("За этот период заказы из API не найдены.")
        return
    if gaps:
        st.warning("Прогноз скрыт. Для него нужны заказы за выбранный период и начисления из API по вчерашний день.")
    if imported_in_period:
        st.warning("В периоде есть начисления из Excel без номеров отправлений. "
                   "Таблица показывает операции, которые удалось связать с заказами, и расходы на рекламу за неделю.")
    if gaps or imported_in_period:
        report["is_open"] = True
        report["result"] = float("nan")
    _show_weeks(report, f.date_from, end, through, cabinet_id, show_costs=not access().hide_cogs,
                scenario=scenario, order_total=control, analytics_qty=units, mismatches=mismatches,
                complete=forecast_available, cabinet_name=f.cabinets.loc[f.cabinets["id"] == cabinet_id, "name"].iloc[0])
    with st.expander("Как считается прогноз"):
        st.markdown(
            "Для заказов с 1 декабря 2026 года берём сумму «Оплачено покупателем» из отчёта "
            "по отправлениям Ozon в рублях. Это оценка, итоговое начисление может отличаться. "
            "Если цену подтвердить нельзя или заказ сделан раньше, используем среднюю выручку по SKU. "
            "Доставленные товары без начислений считаем по полной цене. "
            "Для заказов в пути учитываем также долю выкупа среди заказов, "
            "оформленных не менее 21 дня назад. Средняя цена берётся по начислениям за последние 30 дней "
            "в пределах действующей схемы Ozon. Долю выкупа используем, когда в истории есть хотя бы 10 "
            "штук по этому SKU. В сценарии «Все открытые заказы выкупят» доля выкупа для заказов в пути "
            "равна 100 %. Заказы старше 45 дней, отмены и отказы в прогноз не входят. "
            "Будущую себестоимость считаем по ожидаемым выкупам. Для услуг Ozon берём "
            "начисления по этому SKU в том же тарифном периоде при наличии хотя бы трёх выкупов. "
            "Из оценки услуг вычитаем суммы, уже проведённые по этим отправлениям. "
            "Если данных о будущих расходах по товару не хватает, он остаётся за пределами прогноза результата."
        )
