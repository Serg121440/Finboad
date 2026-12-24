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
from pnl.cohorts import HISTORY_DAYS, weekly_cohorts

LABELS = {
    "period": "Даты заказов",
    "status": "Статус недели",
    "ordered": "Заказано, шт",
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
    "cancelled_qty": "Отменено, шт",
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
    "result": "Сейчас, ₽",
    "profit_forecast_revenue": "Ещё выручки, ₽",
    "forecast_expenses": "Будущие расходы, ₽",
    "forecast_result": "С оценкой, ₽",
    "coverage": "Охват прогноза",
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


def _show_weeks(weeks: pd.DataFrame, start, end, through, cabinet_id, show_costs: bool, scenario: str):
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
    actual, forecast = st.columns(2)
    with actual:
        kpi_card("Выручка сейчас", rub(revenue), f"начислено по {through:%d.%m.%Y}")
    with forecast:
        estimated_revenue = revenue + future_revenue if future_revenue is not None else None
        revenue_info = f"Ещё ожидается {rub(future_revenue)}" if pd.notna(future_revenue) else ""
        if unestimated:
            revenue_info = f"{revenue_info} · Без оценки {num(unestimated)} шт.".strip(" ·")
        label = "Выручка с частичной оценкой" if unestimated else "Выручка после завершения заказов"
        kpi_card(label, rub(estimated_revenue), revenue_info)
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
        st.caption("Будущие суммы в таблице относятся к заказам с оценкой и выручки, и расходов. "
                   "Выберите строку, чтобы увидеть расчёт недели.")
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
    header = [f"Заказы {start:%d.%m.%Y} – {end:%d.%m.%Y}. Срез на {through:%d.%m.%Y}.",
              f"Сценарий · {scenario}", MATCHING_NOTE]
    if show_costs:
        header.append(RESULT_NOTE)
    st.download_button("Скачать Excel", to_xlsx([("Сводка", summary), ("Недели заказа", out)], header),
                       file_name=f"недели_заказа_{start:%Y%m%d}_{end:%Y%m%d}.xlsx", mime=MIME)


def _week_details(row: pd.Series, show_costs: bool):
    with st.expander(f"Разбор недели · {row['period']}", expanded=True):
        st.caption(
            f"Заказано {num(row['ordered'])} шт. · Отменено {num(row['cancelled_qty'])} шт. · "
            f"Доставлено без начислений {num(row['delivered_pending'])} шт. · В работе и доставке "
            f"{num(row['transit_pending'])} шт."
        )
        if not show_costs:
            st.write(f"Начислено {rub(row['revenue'])} · Ещё ожидается {rub(row['forecast'])}")
            return
        if row["profit_unestimated_qty"] > 0:
            st.caption(f"Без прогноза результата {num(row['profit_unestimated_qty'])} шт. "
                       "По этим товарам пока не хватает истории начислений или себестоимости.")
        values = [
            ("Выручка за вычетом возвратов", row["revenue"], row["profit_forecast_revenue"]),
            ("Услуги и корректировки Ozon", row["services"], row["forecast_services"]),
            ("Себестоимость", row["cogs"] if row["missing_cost"] == 0 else None, row["forecast_cogs"]),
            ("Реклама", row["ads"], None),
            ("Результат после рекламы", row["result"], row["forecast_result"] - row["result"]),
        ]
        detail = pd.DataFrame([(label, rub(actual), rub(expected)) for label, actual, expected in values],
                              columns=["Показатель", "Уже учтено", "Ещё ожидается"])
        st.dataframe(detail, hide_index=True, width="stretch")
        st.markdown(f"**Результат с оценкой {rub(row['forecast_result'])}**")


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
    if report.empty:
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
                scenario=scenario)
    with st.expander("Как считается прогноз"):
        st.markdown(
            "Для доставленных заказов без начислений берём среднюю выручку на штуку по фактическим "
            "продажам этого SKU. Для заказов в пути учитываем также долю выкупа среди заказов, "
            "оформленных не менее 21 дня назад. Средняя цена берётся по начислениям за последние 30 дней "
            "в пределах действующей схемы Ozon. Долю выкупа используем, когда в истории есть хотя бы 10 "
            "штук по этому SKU. В сценарии «Все открытые заказы выкупят» доля выкупа для заказов в пути "
            "равна 100 %. Заказы старше 45 дней, отмены и отказы в прогноз не входят. "
            "Будущую себестоимость считаем по ожидаемым выкупам. Для услуг Ozon берём "
            "начисления по этому SKU в том же тарифном периоде при наличии хотя бы трёх выкупов. "
            "Из оценки услуг вычитаем суммы, уже проведённые по этим отправлениям. "
            "Если данных о будущих расходах по товару не хватает, он остаётся за пределами прогноза результата."
        )
