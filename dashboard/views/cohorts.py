"""Revenue and advertising by Ozon order week."""

from datetime import timedelta

import pandas as pd
import streamlit as st

from core.models import now_msk
from dashboard.common import (
    _loaded_intervals, access, data_version, loaded, merge_intervals, missing_days, num, period_filters, rub,
)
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
}

SHORT_LABELS = {
    "revenue": "Начислено, ₽",
    "ads": "Реклама, ₽",
    "drr": "ДРР, %",
    "result": "После рекламы, ₽",
    "delivered_pending": "Ждут начислений, шт",
    "services": "Услуги МП, ₽",
    "cogs": "Себестоимость, ₽",
}


def _show_weeks(weeks: pd.DataFrame, start, end, through, show_costs: bool):
    complete_dates = weeks["week"].map(
        lambda week: f"{max(start, week):%d.%m.%Y} – {min(end, week + timedelta(days=6)):%d.%m.%Y}"
    )
    weeks = weeks.assign(period=complete_dates, status=weeks["is_open"].map(
        {True: "Предварительно", False: "Основные начисления получены"}
    ), ads=-weeks["ads"], cogs=-weeks["cogs"])
    labels = {key: title for key, title in LABELS.items() if show_costs or key not in {"cogs", "result"}}
    out = weeks[list(labels)].rename(columns=labels)
    unestimated = int(weeks["unestimated_qty"].sum())
    forecast_total = (
        None if unestimated and unestimated == weeks["pending_qty"].sum() else weeks["forecast"].sum(min_count=1)
    )
    actual, forecast, delivered = st.columns(3)
    with actual:
        kpi_card("Начислено по этим заказам", rub(weeks["revenue"].sum()), f"по {through:%d.%m.%Y}")
    with forecast:
        kpi_card("Ещё ожидается", rub(forecast_total),
                 f"Без оценки {num(unestimated)} шт." if unestimated else "Прогноз выручки")
    with delivered:
        kpi_card("Доставлено без начислений", f"{num(weeks['delivered_pending'].sum())} шт.")

    column_config = {
        name: st.column_config.NumberColumn(SHORT_LABELS.get(key, name), help=name, format="%.0f ₽")
        for key, name in labels.items() if name.endswith(", ₽")
    }
    column_config.update({
        LABELS["period"]: st.column_config.TextColumn(pinned=True),
        LABELS["delivered_pending"]: st.column_config.NumberColumn(
            SHORT_LABELS["delivered_pending"], help=LABELS["delivered_pending"], format="%d"
        ),
        LABELS["drr"]: st.column_config.NumberColumn(SHORT_LABELS["drr"], help=LABELS["drr"], format="%.1f %%"),
    })
    st.dataframe(out, hide_index=True, width="stretch", column_config=column_config)
    if show_costs and weeks["missing_cost"].sum() > 0:
        st.caption("Результат за неделю появится, когда будет задана себестоимость всех её продаж и возвратов.")
    note = ("Выручка, возвраты и услуги по связанным отправлениям относятся к неделе заказа. "
            "Реклама без номера отправления учитывается по дате начисления.")
    result_note = ("Результат включает начисленную выручку, услуги с привязкой к заказам, рекламу и себестоимость. "
                   "Налоги и общие расходы кабинета учитываются в ОПиУ.")
    st.caption(note)
    if show_costs:
        st.caption(result_note)
    st.download_button("Скачать Excel", to_xlsx([("Недели заказа", out)], [
        f"Заказы {start:%d.%m.%Y} – {end:%d.%m.%Y}. Срез на {through:%d.%m.%Y}.", note,
    ] + ([result_note] if show_costs else [])), file_name=f"недели_заказа_{start:%Y%m%d}_{end:%Y%m%d}.xlsx", mime=MIME)


def render():
    st.title("Выручка по неделям заказа")
    st.caption("Как дополняются начисления после доставки и сколько выручки ещё ожидается.")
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
    report = weekly_cohorts(
        data, cabinet_id, f.date_from, end, through, forecast_available=forecast_available,
        history_from=history_from,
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
    _show_weeks(report, f.date_from, end, through, show_costs=not access().hide_cogs)
    with st.expander("Как считается прогноз"):
        st.markdown(
            "Для доставленных заказов без начислений берём среднюю выручку на штуку по фактическим "
            "продажам этого SKU. Для заказов в пути учитываем также долю выкупа среди заказов, "
            "оформленных не менее 21 дня назад. Средняя цена берётся по начислениям за последние 30 дней "
            "в пределах действующей схемы Ozon. Долю выкупа используем, когда в истории есть хотя бы 10 "
            "штук по этому SKU. Когда приходит начисление, соответствующие штуки вычитаются из прогноза. "
            "Если по части заказов не хватает истории, общий прогноз и ДРР недели остаются пустыми."
        )
