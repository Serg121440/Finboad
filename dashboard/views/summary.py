"""Сводка: финансовый результат продаж по каждому маркетплейсу и вместе."""

import pandas as pd
import streamlit as st

from dashboard.common import (
    MP_NAMES, Filters, cabinet_label, daily_results_for, data_version, num, pct, result_for, rub, period_filters,
    show_period, summarize,
)
from dashboard.quality import attention_issues, quality_block, status_line
from dashboard.nav import can_go, go
from dashboard.theme import tree_table
from dashboard.views import ozon_analytics
from pnl.categories import CATEGORIES
from pnl.engine import DETAIL_LINES
from sync.store import ozon_order_totals

ROWS = [
    ("ozon_order_sum", "Заказано на сумму Ozon (цена покупателя), ₽", "rub"),
    ("ordered_sum", "Заказы по цене продавца, ₽", "rub"),
    ("ordered_qty", "Заказы, шт", "num"),
    ("revenue", "Выручка за вычетом возвратов", "rub"),
    ("sold", "Продано, шт", "num"),
    ("returned", "Возвраты, шт", "num"),
    ("commission", "Комиссия МП с эквайрингом", "rub"),
    ("logistics", "Логистика", "rub"),
    ("storage", "Хранение и склад", "rub"),
    ("penalties", "Штрафы и удержания", "rub"),
    ("services", "Подписки и сервисы", "rub"),
    ("other", "Компенсации и прочее", "rub"),
    ("ads", "Реклама", "rub"),
    ("mp_result", "К перечислению после рекламы", "rub"),
    ("cogs", "Себестоимость", "rub"),
    ("vat", "НДС", "rub"),
    ("tax", "Налог", "rub"),
    ("profit", "Прибыль до постоянных расходов", "rub"),
    ("margin", "Маржинальность", "pct"),
    ("drr", "ДРР к выручке", "pct"),
    ("drr_orders", "ДРР к заказам", "pct"),
    ("roi", "ROI (прибыль / себестоимость)", "pct"),
    ("fixed", "Постоянные расходы", "rub"),
    ("net", "Чистая прибыль", "rub"),
]


def _column(facts: pd.DataFrame, orders: pd.DataFrame, fixed: float) -> dict:
    s = summarize(facts.assign(_k=1), ["_k"]).iloc[0].to_dict() if not facts.empty else {}
    s["ordered_sum"] = float(orders["ordered_sum"].sum()) if not orders.empty else 0.0
    s["ordered_qty"] = float(orders["ordered_qty"].sum()) if not orders.empty else 0.0
    s["drr_orders"] = (-s.get("ads", 0) / s["ordered_sum"]) if s["ordered_sum"] else None
    s["fixed"] = -fixed
    s["net"] = s.get("profit", 0) - fixed
    return s


def _fmt(v, kind):
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "—"
    return {"rub": rub, "num": num, "pct": pct}[kind](v)


STRONG = {"mp_result", "profit", "net"}
# money lines shown with their share of the column's revenue: costs as a plain share,
# results with their sign (как маржа)
SHARE_LINES = set(DETAIL_LINES) - {"revenue"} | {"ads", "cogs", "vat", "tax", "fixed"}
SIGNED_SHARE = {"mp_result", "profit", "net"}


def _share(v, revenue, signed=False):
    if v is None or pd.isna(v) or not v or not revenue or pd.isna(revenue):
        return None
    return v / revenue if signed else abs(v) / abs(revenue)


def _breakdown(details: pd.DataFrame, line: str, scopes: list, revenues: list) -> list[dict]:
    """Rows under a P&L line: ledger category -> accrual type, one value per column scope."""
    d = details[details["line"] == line] if not details.empty else details
    if d.empty:
        return []

    def node(label, part):
        vals = [part[part["cabinet_id"].isin(ids)]["amount"].sum() if part["cabinet_id"].isin(ids).any()
                else None for ids in scopes]
        shares = [_share(v, r) for v, r in zip(vals, revenues)] if line != "revenue" else [None] * len(vals)
        return {"label": label, "kind": "rub", "values": vals, "shares": shares, "children": []}

    rows = []
    for cat, part in sorted(d.groupby("category"), key=lambda kv: -abs(kv[1]["amount"].sum())):
        types = part.assign(raw_type=part["raw_type"].replace("", "Без типа"))
        kids = [node(t, p) for t, p in sorted(types.groupby("raw_type"), key=lambda kv: -abs(kv[1]["amount"].sum()))]
        label = CATEGORIES.get(cat, ("", cat))[1] or cat
        row = node(label, part)
        # a category with a single accrual type of the same meaning needs no third level
        if not (len(kids) == 1 and kids[0]["label"] in ("Без типа", label)):
            row["children"] = kids
        rows.append(row)
    return rows


def table_rows(cols: dict, scopes: list, details: pd.DataFrame, hidden: set = frozenset()) -> list[dict]:
    """Numbers of the report: one row per P&L line with values, shares of revenue and breakdown.
    cols: column name -> stats; scopes: cabinet ids behind each column (same order)."""
    revenues = [c.get("revenue") for c in cols.values()]
    rows = []
    for key, label, kind in ROWS:
        if key in hidden:
            continue
        vals = [c.get(key) for c in cols.values()]
        shares = ([_share(v, r, key in SIGNED_SHARE) for v, r in zip(vals, revenues)]
                  if key in SHARE_LINES | SIGNED_SHARE else [None] * len(vals))
        rows.append({"label": label, "kind": kind, "values": vals, "shares": shares,
                     "children": _breakdown(details, key, scopes, revenues) if key in DETAIL_LINES else [],
                     "strong": key in STRONG})
    return rows


def _hidden() -> set:
    acc = st.session_state.get("access")
    return {"cogs", "roi"} if acc and acc.hide_cogs else set()


def _html_rows(rows: list[dict]) -> list[dict]:
    return [{"label": r["label"], "strong": r.get("strong"),
             "values": [(_fmt(v, r["kind"]), pct(sh) if sh is not None else "")
                        for v, sh in zip(r["values"], r["shares"])],
             "children": _html_rows(r["children"])} for r in rows]


def _show(cols: dict, scopes: list, details: pd.DataFrame) -> list[dict]:
    hidden = _hidden()
    if not any("ozon_order_sum" in column for column in cols.values()):
        hidden.add("ozon_order_sum")
    rows = table_rows(cols, scopes, details, hidden)
    tree_table(list(cols), _html_rows(rows))
    return rows


def excel_report(sections: list[tuple[str, list[str], list[dict]]], header: list[str]) -> bytes:
    """xlsx: one sheet per table; each column as ₽ and % of revenue, breakdown rows indented."""
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font

    wb = Workbook()
    wb.remove(wb.active)
    for title, names, rows in sections:
        ws = wb.create_sheet(title[:31])
        for line in header:
            ws.append([line])
        ws.append([])
        ws.append(["Показатель"] + [h for n in names for h in (n, f"{n}, % выручки")])
        for c in ws[ws.max_row]:
            c.font = Font(bold=True)

        def put(r, level):
            vals = []
            for v, sh in zip(r["values"], r["shares"]):
                v = None if v is None or pd.isna(v) else float(v)
                vals += [round(v, 4) if r["kind"] == "pct" and v is not None else
                         (round(v, 2) if v is not None else None),
                         round(sh, 4) if sh is not None else None]
            ws.append([r["label"]] + vals)
            row = ws[ws.max_row]
            row[0].alignment = Alignment(indent=2 * level)
            if r.get("strong"):
                for c in row:
                    c.font = Font(bold=True)
            for i, c in enumerate(row[1:]):
                if i % 2:
                    c.number_format = "0.0%"
                else:
                    c.number_format = {"rub": "#,##0 ₽;-#,##0 ₽", "num": "#,##0", "pct": "0.0%"}[r["kind"]]
            # a single accrual type repeats its group's sum: the group is enough in a sheet
            for k in r["children"] if len(r["children"]) > 1 else []:
                put(k, level + 1)

        for r in rows:
            put(r, 0)
        ws.column_dimensions["A"].width = 52
        for i in range(2, 2 + 2 * len(names)):
            ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = 18 if i % 2 == 0 else 11
        ws.freeze_panes = ws.cell(row=len(header) + 3, column=2)
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def render():
    st.title("Финансовый результат")
    f = period_filters()
    if f is None:
        if can_go("cabinets"):
            st.info("Проект готов. Подключите кабинет Ozon или WB либо загрузите отчёт из файла.")
            api, report = st.columns(2)
            if api.button("Подключить кабинет", type="primary"):
                go("cabinets")
            if can_go("uploads") and report.button("Загрузить отчёт"):
                go("uploads")
        else:
            st.info("Доступных кабинетов пока нет.")
        return
    res = result_for(f)
    facts, orders, fixed = res.facts, res.orders, res.fixed
    cab_mp = dict(zip(f.cabinets["id"], f.cabinets["marketplace"]))
    facts = facts.assign(mp=facts["cabinet_id"].map(cab_mp))
    orders = orders.assign(mp=orders["cabinet_id"].map(cab_mp)) if not orders.empty else orders
    if "ozon" in cab_mp.values():
        ozon_analytics.render(f.date_from, f.date_to)
    ozon_ids = [i for i in f.cabinet_ids if cab_mp.get(i) == "ozon"]
    buyer_totals = ozon_order_totals(ozon_ids, f.date_from, f.date_to) if ozon_ids else {}
    has_ozon_orders = bool(buyer_totals) or (not orders.empty and orders["mp"].eq("ozon").any())

    fixed_sel = fixed
    if not fixed.empty:
        cab_fixed = fixed["cabinet_id"].notna()
        fixed_sel = fixed[~cab_fixed | fixed["cabinet_id"].isin(f.cabinet_ids)]
    fixed_by_mp = {}
    if not fixed_sel.empty:
        fx = fixed_sel.assign(mp=fixed_sel["cabinet_id"].map(cab_mp))
        fixed_by_mp = fx.groupby(fx["mp"].fillna("_common"))["amount"].sum().to_dict()

    st.caption(f"{f.date_from:%d.%m.%Y} — {f.date_to:%d.%m.%Y} · база: выкупы по дате начисления в отчёте "
               "маркетплейса · заказы по дате заказа")

    if facts.empty and not has_ozon_orders:
        st.warning("За период нет данных. Проверьте загрузку на странице «Кабинеты и налоги».")
        return

    from dashboard.views.products import attention_counts, drr_limit, product_table
    limit = drr_limit()
    watch = attention_issues(attention_counts(product_table(f, res)[1], limit), limit) if not facts.empty else []
    issues = quality_block(f, res, watch, key="q_sum", compact=True)
    final = "" if not any(i.blocking for i in issues) else " (предварительно)"

    cols, scopes = {}, []
    for mp in ("wb", "ozon"):
        if (facts["mp"] == mp).any() or (mp == "ozon" and has_ozon_orders):
            cols[MP_NAMES[mp]] = _column(facts[facts["mp"] == mp],
                                         orders[orders["mp"] == mp] if not orders.empty else orders,
                                         fixed_by_mp.get(mp, 0.0))
            scopes.append([i for i, m in cab_mp.items() if m == mp])
    total = _column(facts, orders, sum(fixed_by_mp.values()))
    cols["Всего"] = total
    scopes.append(list(f.cabinet_ids))

    order_note = ""
    if ozon_ids:
        amount = float(sum(value for value, _ in buyer_totals.values())) if len(buyer_totals) == len(ozon_ids) else None
        total["ozon_order_sum"] = amount
        if MP_NAMES["ozon"] in cols:
            cols[MP_NAMES["ozon"]]["ozon_order_sum"] = amount
        sources = set().union(*(source for _, source in buyer_totals.values()))
        if amount is None:
            order_note = ("Цена покупателя есть не за весь период. Обновите заказы из Ozon или загрузите "
                          "CSV графика «Продажи моих товаров» за нужные даты.")
        elif sources == {"analytics"}:
            order_note = "Заказано на сумму Ozon · цена покупателя из раздела «Продажи моих товаров»."
        elif sources == {"postings"}:
            order_note = ("Заказано на сумму Ozon · цена покупателя из отчёта об отправлениях. "
                          "Сумма может отличаться от аналитики Ozon.")
        else:
            order_note = ("Заказано на сумму Ozon · по аналитике, остальные дни по отчёту "
                          "об отправлениях. Сумма может отличаться от аналитики Ozon.")

    if facts.empty:
        st.info("Заказы уже есть. Начислений за выбранный период пока нет.")
    else:
        from dashboard.views import summary_hero
        from dashboard.views.products_overview import previous_period
        p0, p1, label = previous_period(f.date_from, f.date_to)
        ids = tuple(sorted(f.cabinet_ids))
        summary_hero.render(f, res, total, final, issues + watch, limit,
                            daily_results_for(f.date_from, f.date_to, ids, data_version()),
                            daily_results_for(p0, p1, ids, data_version()), p0, p1, label, hide_cogs=bool(_hidden()))
    if ozon_ids and can_go("cohorts"):
        a, b = st.columns([3, 2], vertical_alignment="center")
        a.caption("Посмотрите, какой результат ожидается, когда по открытым заказам Ozon пройдут выкупы и начисления.")
        if b.button("Прогноз по заказам Ozon", icon=":material/calendar_month:", width="stretch"):
            cabinet = f.cabinets.loc[f.cabinets["id"] == ozon_ids[0]].iloc[0]
            show_period(f.date_from, f.date_to, key="cohort")
            st.session_state.pop("cohort_cab", None)
            go("cohorts", keep_cohort_cab=cabinet_label(cabinet))
    st.subheader("Отчёт")

    if order_note:
        st.caption(order_note)
    if "_common" in fixed_by_mp and len(cols) > 1:
        st.caption(f"Постоянные расходы без привязки к кабинету ({rub(fixed_by_mp['_common'])}) входят только в «Всего».")
    st.caption("Строки со стрелкой ▸ раскрываются до групп и типов начислений из отчёта маркетплейса. "
               "Под суммой — доля от выручки этой колонки.")
    sections = [("Финрезультат", list(cols), _show(cols, scopes, res.details))]

    # by cabinet
    if len(f.cabinet_ids) > 1:
        st.subheader("По кабинетам")
        by, by_scopes = {}, []
        for _, c in f.cabinets[f.cabinets["id"].isin(f.cabinet_ids)].iterrows():
            fc = facts[facts["cabinet_id"] == c["id"]]
            oc = orders[orders["cabinet_id"] == c["id"]] if not orders.empty else orders
            if fc.empty and (c["marketplace"] != "ozon" or (oc.empty and c["id"] not in buyer_totals)):
                continue
            fxc = float(fixed_sel[fixed_sel["cabinet_id"] == c["id"]]["amount"].sum()) if not fixed_sel.empty else 0.0
            column = _column(fc, oc, fxc)
            if c["marketplace"] == "ozon":
                value = buyer_totals.get(c["id"])
                column["ozon_order_sum"] = float(value[0]) if value is not None else None
            by[f"{MP_NAMES[c['marketplace']]} · {c['name']}"] = column
            by_scopes.append([c["id"]])
        if by:
            sections.append(("По кабинетам", list(by), _show(by, by_scopes, res.details)))

    header = [f"Финансовый результат {f.date_from:%d.%m.%Y} — {f.date_to:%d.%m.%Y}", status_line(issues)]
    if order_note:
        header.append(order_note)
    st.download_button("Скачать Excel", excel_report(sections, header), type="secondary",
                       file_name=f"финрезультат_{f.date_from:%Y%m%d}_{f.date_to:%Y%m%d}.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
