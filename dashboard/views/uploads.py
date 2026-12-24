"""Загрузка отчётов вручную — запасной путь, если API недоступен, и для сверки."""

import logging
import re
from decimal import InvalidOperation

import pandas as pd
import streamlit as st

from core.db import session
from core.models import Cabinet
from dashboard.common import MP_NAMES, access, cabinets_df, cabinet_label, data_changed, rub
from pnl import ozon as ozon_pnl
from pnl import wb as wb_pnl
from sync import store
from sync.runner import Run

log = logging.getLogger(__name__)


def _add_cabinet(expanded: bool):
    with st.expander("Добавить кабинет для загрузки файлов", expanded=expanded), st.form("file_cabinet"):
        market = st.radio("Маркетплейс", list(MP_NAMES), format_func=MP_NAMES.get, horizontal=True)
        name = st.text_input("Название кабинета", max_chars=200)
        if st.form_submit_button("Добавить кабинет", type="primary"):
            if not name.strip():
                st.error("Введите название кабинета.")
            else:
                with session() as s:
                    s.add(Cabinet(marketplace=market, name=name.strip()))
                data_changed()
                st.rerun()


def _ozon_order_analytics(cabinet_id: int):
    with st.expander("Ozon · Заказано на сумму"):
        st.caption("В Ozon откройте «Продажи моих товаров», выберите период и график по дням, "
                   "снимите фильтры по товарам и скачайте CSV графика. За его даты Finboard покажет "
                   "сумму заказов по цене покупателя из аналитики Ozon.")
        report = st.file_uploader("CSV графика продаж Ozon", type=["csv"], key=f"oz_order_analytics_{cabinet_id}")
        if report and st.button("Импортировать сумму заказов"):
            try:
                totals = ozon_pnl.read_order_analytics(report.getvalue())
            except (ValueError, InvalidOperation):
                st.error("В CSV нужна строка «Заказано на сумму (по цене реализации)» и даты по дням. "
                         "Скачайте CSV графика из раздела «Продажи моих товаров» в Ozon.")
                return
            store.save_ozon_order_totals(cabinet_id, "analytics", totals)
            st.success(f"Сумма заказов за {min(totals):%d.%m.%Y}–{max(totals):%d.%m.%Y}: "
                       f"{rub(sum(totals.values()))}.")


def render():
    acc = access()
    if not acc.can_upload:
        st.stop()
    st.title("Загрузка отчётов")
    st.caption("Обычно данные приходят по API. Файл заменяет данные кабинета за те же дни (Ozon) или тот же "
               "отчёт (WB), поэтому повторная загрузка не задваивает суммы.")
    cabs = cabinets_df()
    if acc.can_manage_settings:
        _add_cabinet(cabs.empty)
    if cabs.empty:
        st.info("Доступных кабинетов для загрузки пока нет.")
        return
    labels = {cabinet_label(r): r for _, r in cabs.iterrows()}
    cab = labels[st.selectbox("Кабинет", list(labels))]
    if cab["marketplace"] == "ozon":
        _ozon_order_analytics(int(cab["id"]))
        st.markdown("**Ozon: «Отчёт по начислениям»** (Финансы → Начисления → Скачать отчёт, xlsx)")
        up = st.file_uploader("Файл xlsx", type=["xlsx"], key="oz_up")
        if up and st.button("Загрузить", type="primary"):
            try:
                df = ozon_pnl.read_report(up)
                rows = ozon_pnl.report_to_ledger(df)
                product_columns = ["SKU", "Артикул", "Название товара"]
                products = (df.loc[df["SKU"].notna(), product_columns].drop_duplicates("SKU").to_dict("records")
                            if all(column in df for column in product_columns) else [])
            except Exception:
                log.exception("Could not parse uploaded Ozon accrual report")
                st.error("Файл повреждён или имеет другой формат. Загрузите «Отчёт по начислениям» из кабинета Ozon.")
                return
            if not rows:
                st.error("В файле нет строк начислений.")
                return
            d0, d1 = min(r["date"] for r in rows), max(r["date"] for r in rows)
            n = store.replace_ledger_days(int(cab["id"]), d0, d1, rows, source="xlsx")
            Run(int(cab["id"]), "report", d0, d1).done(n, "отчёт xlsx")
            store.upsert_products(int(cab["id"]), [
                {"sku": str(r["SKU"]).split(".")[0], "offer_id": str(r["Артикул"]), "name": str(r["Название товара"])}
                for r in products])
            data_changed()
            st.success(f"Загружено строк: {n}, период {d0:%d.%m.%Y}–{d1:%d.%m.%Y}, "
                       f"итог {rub(sum(r['amount'] for r in rows))}")
    else:
        st.markdown("**WB: «Еженедельный детализированный отчёт»** (Финансовые отчёты → Детализация, xlsx). "
                    "Загружайте оба отчёта недели — по России и по СНГ.")
        ups = st.file_uploader("Файлы xlsx", type=["xlsx"], accept_multiple_files=True, key="wb_up")
        if ups and st.button("Загрузить", type="primary"):
            for up in ups:
                m = re.search(r"№\s*(\d+)", up.name)
                if not m:
                    st.error(f"{up.name}: в имени файла нет номера отчёта (№…) — переименуйте как скачано из WB.")
                    continue
                no = m.group(1)
                try:
                    rows = wb_pnl.read_report(up)
                    for r in rows:
                        r["Номер отчёта"] = no
                    ledger = wb_pnl.rows_to_ledger(rows)
                    products = list(wb_pnl.products_from_rows(rows).values())
                except Exception:
                    log.exception("Could not parse uploaded WB report %s", no)
                    st.error(f"Отчёт №{no} повреждён или имеет другой формат. Загрузите детализацию из кабинета WB.")
                    continue
                if not ledger:
                    st.error(f"В отчёте №{no} нет строк начислений.")
                    continue
                days = [r["date"] for r in ledger]
                n = store.replace_ledger_keys(int(cab["id"]), [f"{no}:"], ledger, source="xlsx")
                # one of the week's reports (Russia or CIS): logged, but not counted as full coverage
                Run(int(cab["id"]), "wb_report", min(days), max(days)).done(n, f"отчёт №{no}")
                store.upsert_products(int(cab["id"]), products)
                st.success(f"Отчёт №{no}: строк {n}, итог {rub(sum(r['amount'] for r in ledger))}")
            data_changed()
