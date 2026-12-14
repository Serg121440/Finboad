"""Графики над таблицами «Рекламы», «Финансового результата» и «ОПиУ по месяцам».

Суммы — из того же расчёта, что и таблицы под графиками (Result.facts); по дням — pnl.engine.daily_results
и ads_daily, которые сходятся с месячным итогом (по дням — до налогов: налог считается за месяц)."""

from datetime import date, timedelta

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots

from dashboard.common import MP_NAMES, plural, rub
from dashboard.theme import (
    ACCENT, ADS_COLOR, DANGER, MP_COLORS, SUCCESS, WARN, apply_plotly_theme, card, kpi_card,
)
from dashboard.views.products_overview import PLOT, SEP, _donut, _pp
from pnl.engine import NO_SKU

MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь",
          "ноябрь", "декабрь"]
MONTHS_SHORT = ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
# what 100 ₽ of revenue turns into; «Хранение и прочее» closes the sum to the result
PER100 = {"Комиссия МП": ["commission"], "Себестоимость": ["cogs"], "Логистика": ["logistics"],
          "Реклама": ["ads"], "Налоги": ["vat", "tax"], "Хранение и прочее": ["storage", "penalties", "services", "other"]}
PER100_COLORS = ["#5C9DFF", "#8B5CF6", "#14B8A6", ADS_COLOR, "#EC4899", "#64748B"]
# Ozon / WB cabinets one after another get lighter shades of the marketplace colour
MP_SHADES = {"ozon": ["#005BFF", "#5C9DFF", "#9CC2FF", "#C7DBFF"], "wb": ["#8B5CF6", "#A78BFA", "#C4B5FD", "#DDD6FE"]}
HEAT_ROWS = 15
WINDOW = 7                 # days in the heatmap's rolling ДРР


def _pct(x: float, nd: int = 1) -> str:
    return f"{x:.{nd}f}".replace(".", ",")


def _int(x: float) -> str:
    return f"{int(x):,}".replace(",", "\u00a0")


def _loaded(days: pd.DataFrame, cols: list[str]) -> pd.DataFrame:
    """Days after the last one with data are not zeros, they are not loaded yet."""
    has = days[(days[cols] != 0).any(axis=1)]
    return days[days["date"] <= has["date"].max()] if not has.empty else days.iloc[0:0]


def cabinet_colors(cabinets: pd.DataFrame) -> dict:
    out, used = {}, {"ozon": 0, "wb": 0}
    for _, c in cabinets.sort_values("id").iterrows():
        mp = c["marketplace"]
        shades = MP_SHADES.get(mp, ["#94A3B8"])
        out[c["id"]] = shades[used.get(mp, 0) % len(shades)]
        used[mp] = used.get(mp, 0) + 1
    return out


def _cab_name(cabinets: pd.DataFrame, cid) -> str:
    c = cabinets[cabinets["id"] == cid]
    if c.empty:
        return str(cid)
    c = c.iloc[0]
    return f"{'WB' if c['marketplace'] == 'wb' else MP_NAMES.get(c['marketplace'], c['marketplace'])} · {c['name']}"


# ── Реклама ──────────────────────────────────────────────────────────────────

# one name per ratio everywhere on the page: cards, charts, the table, signals
DRR_NAMES = {"drr": "ДРР к выручке", "drr_orders": "ДРР к заказам без отмен"}

def _ads_totals(facts: pd.DataFrame, orders: pd.DataFrame) -> dict:
    ads, rev = -facts["ads"].sum(), facts["revenue"].sum()
    ordered = orders["ordered_sum"].sum() - orders.get("cancelled_sum", pd.Series(dtype=float)).sum() \
        if not orders.empty else 0.0
    common = -facts.loc[facts["sku"] == NO_SKU, "ads"].sum()
    return {"ads": ads, "revenue": rev, "ordered": ordered, "drr": ads / rev if rev > 0 else np.nan,
            "drr_orders": ads / ordered if ordered > 0 else np.nan, "common": common / ads if ads > 0 else np.nan}


def _daily_series(daily: pd.DataFrame) -> pd.DataFrame:
    t = daily.groupby("date")[["ads", "ordered_sum", "views", "clicks", "click_money"]].sum().reset_index()
    t = _loaded(t, ["ads", "ordered_sum"])
    r = t[["ads", "ordered_sum"]].rolling(WINDOW, min_periods=1).sum()
    t["drr"] = np.where(r["ordered_sum"] > 0, r["ads"] / r["ordered_sum"] * 100, np.nan)
    t["ctr"] = np.where(t["views"] > 0, t["clicks"] / t["views"] * 100, np.nan)
    t["cpc"] = np.where(t["clicks"] > 0, t["click_money"] / t["clicks"], np.nan)
    return t


def _clicks(daily: pd.DataFrame | None) -> tuple[float, float]:
    """CTR (share) and cost of a click for the period; NaN without impressions."""
    if daily is None or daily.empty or daily["views"].sum() <= 0:
        return np.nan, np.nan
    v, c, m = daily["views"].sum(), daily["clicks"].sum(), daily["click_money"].sum()
    return c / v, m / c if c > 0 else np.nan


def _short_rub(v: float) -> str:
    if abs(v) >= 1e6:
        return f"{_pct(v / 1e6, 2)} млн ₽"
    return rub(v)


def ads_kpis(res, prev, label: str, daily: pd.DataFrame):
    """The three numbers the page is about; each ДРР names what the spend is divided by."""
    t = _ads_totals(res.facts, res.orders)
    s = _daily_series(daily)
    spend, drr = s["ads"].tolist(), s["drr"].dropna().tolist()
    p = _ads_totals(prev.facts, prev.orders) if prev is not None and not prev.facts.empty else None
    c = st.columns(3)
    with c[0]:
        d = t["ads"] / p["ads"] - 1 if p and p["ads"] > 0 else None
        # spending more is neither good nor bad by itself: the arrow without a colour
        kpi_card("Расход на рекламу", rub(t["ads"]), f"{_pct(abs(d) * 100)} % {label}" if d is not None else "",
                 "muted", arrow=("▲ " if d > 0 else "▼ ") if d else None, trend=spend, accent=ADS_COLOR,
                 note="по начислениям и кабинетам продвижения")
    notes = {"drr": f"расход ÷ выручка {_short_rub(t['revenue'])} (выкупы)",
             "drr_orders": f"расход ÷ заказы {_short_rub(t['ordered'])} (без отмен)"}
    for col, key in ((c[1], "drr"), (c[2], "drr_orders")):
        with col:
            d = t[key] - p[key] if p and pd.notna(p[key]) and pd.notna(t[key]) else None
            kpi_card(DRR_NAMES[key], f"{_pct(t[key] * 100)} %" if pd.notna(t[key]) else "—",
                     f"{_pp(d)} {label}" if d is not None else "",
                     "up" if d is not None and d < 0 else "down" if d else "muted",
                     arrow=("▼ " if d < 0 else "▲ ") if d else None,
                     trend=drr if key == "drr_orders" else [],
                     accent=SUCCESS if d is not None and d < 0 else DANGER, note=notes[key])


def traffic_html(res, daily: pd.DataFrame, prev_daily: pd.DataFrame | None, label: str) -> str:
    """Second row: impressions, clicks, CTR, the cost of a click and the ad money not tied to a product."""
    t = _ads_totals(res.facts, res.orders)
    ctr, cpc = _clicks(daily)
    pctr, pcpc = _clicks(prev_daily)
    cells = []
    if pd.notna(ctr):
        d = ctr - pctr if pd.notna(pctr) else None
        cells.append(("CTR", f"{_pct(ctr * 100, 2)} %",
                      f"{'▲' if d > 0 else '▼'} {_pp(d)} {label}" if d else "клики ÷ показы"))
        d = cpc - pcpc if pd.notna(cpc) and pd.notna(pcpc) else None
        basis = "Расход кампаний ÷ клики по их статистике"
        if pd.notna(cpc):
            basis = f"По статистике кампаний<br>{rub(daily['click_money'].sum())} ÷ {_int(daily['clicks'].sum())} кликов"
        if d:
            basis += f"<br>{'▲' if d > 0 else '▼'} {_pct(abs(d), 1)} ₽ {label}"
        cells.append(("Цена клика (CPC)", f"{_pct(cpc, 1)} ₽" if pd.notna(cpc) else "—", basis))
        cells.append(("Показы", _int(daily["views"].sum()), f"клики {_int(daily['clicks'].sum())}"))
    common = t["common"] * t["ads"] if pd.notna(t["common"]) else 0.0
    cells.append(("Общая реклама", rub(common),
                  f"{_pct(t['common'] * 100)} % бюджета, по товарам не делится" if pd.notna(t["common"]) else "\u00a0"))
    body = "".join(f'<div class="fb-cell"><div class="fb-cell-label">{a}</div><div class="fb-cell-value">{b}</div>'
                   f'<div class="fb-cell-sub">{c}</div></div>' for a, b, c in cells)
    return f'<div class="fb-panel fb-strip">{body}</div>'


def ads_daily_chart(daily: pd.DataFrame, cabinets: pd.DataFrame, limit: float):
    """Ad money by day, stacked by marketplace, and ДРР к заказам без отмен on the right axis."""
    if daily.empty or daily["ads"].sum() == 0:
        return
    mp = dict(zip(cabinets["id"], cabinets["marketplace"]))
    d = daily.assign(mp=daily["cabinet_id"].map(mp))
    days = pd.DataFrame({"date": sorted(d["date"].unique())})
    by = d.pivot_table(index="date", columns="mp", values="ads", aggfunc="sum", fill_value=0)
    days = days.merge(by, left_on="date", right_index=True, how="left").fillna(0)
    days["ordered"] = days["date"].map(d.groupby("date")["ordered_sum"].sum()).fillna(0)
    mps = [m for m in ("ozon", "wb") if m in days]
    days = _loaded(days, mps)
    if days.empty:
        return
    days["total"] = days[mps].sum(axis=1)
    days["drr"] = np.where(days["ordered"] > 0, days["total"] / days["ordered"] * 100, np.nan)
    half = len(days) // 2
    name = DRR_NAMES["drr_orders"]
    head = "Расход на рекламу по дням"
    if days["drr"].notna().any():
        over = int((days["drr"] > limit).sum())
        head = f"{name} выше цели {over} дн. из {len(days)}" if over else head
    if half >= 7:
        a, b = days["total"].iloc[:half].mean(), days["total"].iloc[half:].mean()
        if a > 0 and b > 0 and max(a, b) / min(a, b) >= 1.3:
            head += (f" · расход в день во второй половине периода в {_pct(a / b)} раза меньше" if b < a else
                     f" · расход в день во второй половине периода в {_pct(b / a)} раза больше")
    st.markdown(f"**{head}**")
    fig = make_subplots(specs=[[{"secondary_y": True}]])
    for m in mps:
        fig.add_bar(x=days["date"], y=days[m], name=MP_NAMES[m], marker_color=MP_COLORS[m], marker_line_width=0,
                    hovertemplate="%{x|%d.%m}: %{y:,.0f} ₽<extra>" + MP_NAMES[m] + "</extra>")
    fig.add_scatter(x=days["date"], y=days["drr"], name=f"{name}, %", mode="lines",
                    line=dict(color=ADS_COLOR, width=2.5, shape="spline", smoothing=0.4),
                    hovertemplate="%{x|%d.%m}: %{y:.1f} %<extra>" + name + "</extra>", secondary_y=True)
    fig.update_layout(barmode="stack", bargap=0.25, height=320, separators=SEP,
                      legend=dict(orientation="h", y=1.12, x=0), margin=dict(t=30, l=10, r=10, b=10))
    fig.update_xaxes(tickformat="%d.%m")
    fig.update_yaxes(tickformat=",.0f", secondary_y=False)
    top = max(limit * 1.3, float(np.nanmax(days["drr"])) * 1.1 if days["drr"].notna().any() else limit)
    fig.update_yaxes(ticksuffix=" %", tickformat=".0f", showgrid=False, range=[0, top], dtick=5 if top <= 40 else 10,
                     secondary_y=True)
    fig.add_hline(y=limit, line_color=ADS_COLOR, line_dash="dash", line_width=1, opacity=0.7, secondary_y=True)
    fig.add_annotation(xref="paper", x=0.99, yref="y2", y=limit, text=f"цель ДРР {_pct(limit, 0)} %", showarrow=False,
                       xanchor="right", yanchor="bottom", font=dict(color=ADS_COLOR, size=11))
    st.plotly_chart(apply_plotly_theme(fig), use_container_width=True, config=PLOT)


def _drr_bins(limit: float) -> list[tuple[float, str, str]]:
    """(upper bound, colour, legend) — steps of ДРР around the limit: calm greens below, red above."""
    a, b, c = limit * 0.3, limit * 0.5, limit * 1.5
    return [(a, "#1F4D3A", f"до {_pct(a, 0)} %"), (b, "#2E8B62", f"{_pct(a, 0)}–{_pct(b, 0)}"),
            (limit, "#8A6A12", f"{_pct(b, 0)}–{_pct(limit, 0)}"), (c, "#C2410C", f"{_pct(limit, 0)}–{_pct(c, 0)}"),
            (float("inf"), "#EF4444", f"> {_pct(c, 0)} %")]


NO_ORDERS = "#FECACA"
WEEKDAYS = "ПВСЧПСВ"


def _esc(s) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _top_skus(daily: pd.DataFrame) -> pd.DataFrame:
    """The products with the most ad money: the same rows on both heatmaps."""
    d = daily[daily["sku"] != NO_SKU]
    tot = d.groupby(["cabinet_id", "sku"])[["ads", "ordered_sum", "views", "clicks"]].sum()
    top = tot.nlargest(HEAT_ROWS, "ads")
    return top[top["ads"] > 0]


def _days(daily: pd.DataFrame) -> list:
    # Ozon click statistics are loaded apart from the accruals and may reach further: they count too
    seen = daily["views"] != 0 if "views" in daily else False
    last = daily.loc[(daily["ads"] != 0) | (daily["ordered_sum"] != 0) | seen, "date"].max()
    return [x for x in sorted(daily["date"].unique()) if x <= last]


def _label(names: pd.DataFrame, cid, sku) -> tuple[str, str, str]:
    nm = names[(names["cabinet_id"] == cid) & (names["sku"] == sku)]
    if nm.empty:
        return str(sku), str(sku), ""
    r = nm.iloc[0]
    return str(r["name"] or sku), str(r["article"] or sku), r.get("marketplace", "")


def _heat_grid(title: str, sub: str, legend: list[tuple[str, str]], days: list, rows: list[dict]):
    """A grid of cells as on the design: product × day, a total per row on the right.
    rows: name, art, mp, cells [(colour, tooltip)], total, bad."""
    cols = f"minmax(160px, 260px) repeat({len(days)}, minmax(12px, 1fr)) 60px"
    head = "".join(
        f'<div class="h{" we" if x.weekday() >= 5 else ""}">{x.day if x.day == 1 or x.day % 5 == 0 else WEEKDAYS[x.weekday()]}</div>'
        for x in days)
    body = "".join(
        f'<div class="r" style="grid-template-columns:{cols}">'
        f'<div class="n" title="{_esc(r["name"])} · {_esc(r["art"])}"><span class="dot" '
        f'style="background:{MP_COLORS.get(r["mp"], ACCENT)}"></span><span class="t">{_esc(r["name"])}</span></div>'
        + "".join(f'<div class="c" style="background:{c}" title="{_esc(t)}"></div>' for c, t in r["cells"]) +
        f'<div class="tot{" bad" if r["bad"] else ""}">{r["total"]}</div></div>' for r in rows)
    lg = "".join(f'<span><i style="background:{c}"></i>{lab}</span>' for c, lab in legend)
    st.html(f"""
    <style>
      .fb-heat {{ font-family: inherit; color: inherit; }}
      .fb-heat .top {{ display:flex; flex-wrap:wrap; justify-content:space-between; gap:8px 16px; align-items:flex-start; }}
      .fb-heat h4 {{ margin:0; font-size:16px; line-height:22px; font-weight:700; color:inherit !important; }}
      .fb-heat .sub {{ font-size:13px; opacity:.65; margin-top:2px; }}
      .fb-heat .lg {{ display:flex; flex-wrap:wrap; gap:6px 12px; font-size:12px; opacity:.8; }}
      .fb-heat .lg span {{ display:inline-flex; align-items:center; gap:5px; }}
      .fb-heat .lg i {{ width:12px; height:12px; border-radius:3px; display:inline-block; }}
      .fb-heat .wrap {{ overflow-x:auto; margin-top:14px; }}
      .fb-heat .grid {{ min-width:880px; display:flex; flex-direction:column; gap:3px; }}
      .fb-heat .r {{ display:grid; gap:3px; align-items:center; }}
      .fb-heat .h {{ font-size:11px; text-align:center; opacity:.55; }}
      .fb-heat .h.we {{ color:#8B5CF6; opacity:1; }}
      .fb-heat .c {{ height:22px; border-radius:5px; }}
      .fb-heat .n {{ display:flex; align-items:center; gap:7px; min-width:0; font-size:13px; padding-right:6px; }}
      .fb-heat .dot {{ flex:none; width:8px; height:8px; border-radius:2px; }}
      .fb-heat .t {{ white-space:nowrap; overflow:hidden; text-overflow:ellipsis; min-width:0; }}
      .fb-heat .tot {{ text-align:right; font-size:13px; font-weight:600; font-variant-numeric:tabular-nums; }}
      .fb-heat .tot.bad {{ color:#EF4444; }}
      .fb-heat .hd {{ font-size:11px; opacity:.55; text-align:right; }}
    </style>
    <div class="fb-heat">
      <div class="top"><div><h4>{title}</h4><div class="sub">{sub}</div></div><div class="lg">{lg}</div></div>
      <div class="wrap"><div class="grid">
        <div class="r" style="grid-template-columns:{cols}"><div></div>{head}<div class="hd">за период</div></div>
        {body}
      </div></div>
    </div>""")


def drr_heatmap(daily: pd.DataFrame, names: pd.DataFrame, limit: float):
    """Products with the most ad money × day; colour — ДРР к заказам без отмен over the last WINDOW days, in steps
    around the limit."""
    top = _top_skus(daily)
    if top.empty:
        return
    days, bins = _days(daily), _drr_bins(limit)
    d = daily[daily["sku"] != NO_SKU]

    def color(a, o):
        if a <= 0:
            return "transparent"
        if o <= 0:
            return NO_ORDERS
        return next(c for hi, c, _ in bins if a / o * 100 <= hi)

    rows = []
    for (cid, sku), row in top.iterrows():
        part = d[(d["cabinet_id"] == cid) & (d["sku"] == sku)].groupby("date")[["ads", "ordered_sum"]].sum() \
            .reindex(days, fill_value=0.0)
        roll = part.rolling(WINDOW, min_periods=1).sum()
        cells = []
        for day, (a, o) in zip(days, roll[["ads", "ordered_sum"]].itertuples(index=False)):
            cells.append((color(a, o),
                          f"{day:%d.%m}: рекламы нет" if a <= 0 else
                          f"{day:%d.%m}, за {WINDOW} дн.: реклама {rub(a)}, заказов нет" if o <= 0 else
                          f"{day:%d.%m}, за {WINDOW} дн.: ДРР {_pct(a / o * 100)} % · реклама {rub(a)} · заказы {rub(o)}"))
        name, art, mp = _label(names, cid, sku)
        drr = row["ads"] / row["ordered_sum"] * 100 if row["ordered_sum"] > 0 else None
        rows.append({"name": name, "art": art, "mp": mp, "cells": cells,
                     "total": f"{_pct(drr)} %" if drr is not None else "нет заказов",
                     "bad": drr is None or drr > limit})
    n_high = sum(r["bad"] for r in rows)
    _heat_grid(f"{DRR_NAMES['drr_orders']}: {n_high} из {len(rows)} самых рекламируемых товаров выше {_pct(limit, 0)} %",
               f"Товар × день. Цвет — реклама к заказам за {WINDOW} дней по этот день: чем ярче, тем дороже. "
               "Наведите на клетку — расход, заказы, ДРР. Пусто — рекламы не было.",
               [(c, lab) for _, c, lab in bins] + [(NO_ORDERS, "расход без заказов")], days, rows)


CTR_BINS = [(1, "#1C1838", "< 1 %"), (2, "#33276E", "1–2"), (3, "#5134B8", "2–3"), (4, "#7C55F0", "3–4"),
            (float("inf"), "#B9A3FF", "> 4 %")]
MIN_VIEWS = 50              # minimum impressions in the displayed period (a day on the heatmap)


def ctr_heatmap(daily: pd.DataFrame, names: pd.DataFrame):
    """The same products × day; colour — clicks / impressions of the day."""
    top = _top_skus(daily)
    top = top[top["views"] > 0]
    if top.empty:
        return
    days = _days(daily)
    d = daily[daily["sku"] != NO_SKU]
    rows, we, wd = [], [0.0, 0.0], [0.0, 0.0]
    for (cid, sku), row in top.iterrows():
        part = d[(d["cabinet_id"] == cid) & (d["sku"] == sku)].groupby("date")[["views", "clicks"]].sum() \
            .reindex(days, fill_value=0.0)
        cells = []
        for day, (v, c) in zip(days, part[["views", "clicks"]].itertuples(index=False)):
            acc = we if day.weekday() >= 5 else wd
            acc[0], acc[1] = acc[0] + v, acc[1] + c
            if v < MIN_VIEWS:
                cells.append(("transparent", f"{day:%d.%m}: показов {int(v)} — мало для CTR"))
                continue
            ctr = c / v * 100
            cells.append((next(col for hi, col, _ in CTR_BINS if ctr <= hi),
                          f"{day:%d.%m}: CTR {_pct(ctr)} % · показы {_int(v)} · клики {_int(c)}"))
        name, art, mp = _label(names, cid, sku)
        ctr = row["clicks"] / row["views"] * 100
        rows.append({"name": name, "art": art, "mp": mp, "cells": cells, "total": f"{_pct(ctr)} %", "bad": ctr < 1})
    head = "Тепловая карта CTR"
    if we[0] > 0 and wd[0] > 0 and wd[1] > 0:
        r = (we[1] / we[0]) / (wd[1] / wd[0])
        if r >= 1.1:
            head += f": в выходные кликают на {_pct((r - 1) * 100, 0)} % чаще"
        elif r <= 0.9:
            head += f": в выходные кликают на {_pct((1 - r) * 100, 0)} % реже"
    low = sum(r["bad"] for r in rows)
    if head == "Тепловая карта CTR" and low:
        head += f": у {low} из {len(rows)} товаров CTR ниже 1 %"
    _heat_grid(head, f"Клики / показы, товар × день. Ярче — лучше. Тусклые полосы — карточка не цепляет в выдаче. "
               f"Пусто — меньше {MIN_VIEWS} показов за день.",
               [(c, lab) for _, c, lab in CTR_BINS], days, rows)


def product_average_ctr(g: pd.DataFrame) -> float:
    views = g["views"].sum()
    return g["clicks"].sum() / views * 100 if views > 0 else np.nan


def ctr_vs_drr(g: pd.DataFrame, limit: float, masks: dict[str, pd.Series]) -> bool:
    """Plot products with both ratios, using the same product selections as the cards and table."""
    d = g[g["ctr"].notna() & g["drr_orders"].notna() & (g["spend"] > 0)]
    if len(d) < 3:
        return False
    avg = product_average_ctr(g)
    bad = masks["Плохой CTR и дорого"]
    n = int(bad.sum())
    word = plural(n, "товар", "товара", "товаров")
    st.markdown(f"**CTR и {DRR_NAMES['drr_orders']}** · «Плохой CTR и дорого» — {n} {word}")
    labels = d["name"].where(d["name"] != "", d["sku"]).str.slice(0, 60)
    sqrt_spend = np.sqrt(d["spend"])
    size = sqrt_spend / max(1, sqrt_spend.max()) * 34 + 6
    cap = max(60.0, limit + 1)
    fig = go.Figure(go.Scatter(
        x=d["ctr"], y=d["drr_orders"].clip(upper=cap), mode="markers",
        marker=dict(size=size, color=np.where(bad.loc[d.index], DANGER, ACCENT), opacity=0.7, line=dict(width=0)),
        customdata=d.assign(label=labels)[["label", "spend", "views", "drr_orders"]].to_numpy(dtype=object),
        hovertemplate="%{customdata[0]}<br>CTR %{x:.2f} % · ДРР %{customdata[3]:.1f} %<br>реклама %{customdata[1]:,.0f} ₽"
                      " · показы %{customdata[2]:,.0f}<extra></extra>"))
    xmax = max(float(d["ctr"].max()) * 1.1, avg * 2)
    fig.add_shape(type="rect", x0=0, x1=avg, y0=limit, y1=cap + 2, fillcolor=DANGER, opacity=0.06, line_width=0)
    fig.add_vline(x=avg, line_color="rgba(148,163,184,0.6)", line_dash="dot", line_width=1)
    fig.add_hline(y=limit, line_color=ADS_COLOR, line_dash="dash", line_width=1)
    fig.update_layout(height=340, separators=SEP, margin=dict(t=10, l=10, r=10, b=10),
                      xaxis=dict(title="CTR, %", range=[0, xmax], ticksuffix=" %"),
                      yaxis=dict(title=f"{DRR_NAMES['drr_orders']}, %", range=[0, cap + 2], ticksuffix=" %"))
    st.plotly_chart(apply_plotly_theme(fig), use_container_width=True, config=PLOT)
    st.caption(f"На графике товары с заказами и от {MIN_VIEWS} показов за период. Размер точки — расход. "
               f"Красным отмечены товары с CTR ниже среднего ({_pct(avg, 2)} %) "
               f"и ДРР выше {_pct(limit, 0)} %. ДРР на шкале до {_pct(cap, 0)} %, точное значение — при наведении.")
    silent = int(masks["Расход без заказов"].sum())
    if silent:
        st.caption(f"«Расход без заказов» — {silent} {plural(silent, 'товар', 'товара', 'товаров')} в таблице "
                   "товаров. Для этих товаров ДРР к заказам не рассчитывается.")
    return True


def ads_product_map(g: pd.DataFrame, limit: float):
    """Revenue (log) against ДРР к выручке; the dot is ad money; red — above the limit."""
    s = g[(g["sku"] != NO_SKU) & (g["revenue"] > 0) & (g["ads"] < 0)].copy()
    if len(s) < 3:
        return
    s["ad"] = -s["ads"]
    s["d"] = (s["ad"] / s["revenue"] * 100).clip(upper=60)
    high = s["d"] > limit
    share = s.loc[high, "revenue"].sum() / s["revenue"].sum() * 100
    st.markdown(f"**Товары с ДРР выше {_pct(limit, 0)} % — {high.sum()} шт., {_pct(share, 0)} % выручки рекламируемых**")
    size = np.sqrt(s["ad"]) / max(1, np.sqrt(s["ad"].max())) * 34 + 6
    fig = go.Figure(go.Scatter(
        x=s["revenue"], y=s["d"], mode="markers",
        marker=dict(size=size, color=np.where(high, DANGER, ACCENT), opacity=0.7, line=dict(width=0)),
        customdata=np.stack([s["name"].astype(str).str.slice(0, 60), s["ad"], s["profit"]], axis=-1),
        hovertemplate="%{customdata[0]}<br>выручка %{x:,.0f} ₽ · ДРР %{y:.1f} %<br>реклама %{customdata[1]:,.0f} ₽"
                      " · прибыль %{customdata[2]:,.0f} ₽<extra></extra>"))
    fig.add_hrect(y0=limit, y1=62, fillcolor=DANGER, opacity=0.06, line_width=0)
    fig.add_hline(y=limit, line_color=ADS_COLOR, line_dash="dash", line_width=1)
    fig.update_layout(height=340, separators=SEP, margin=dict(t=10, l=10, r=10, b=10),
                      xaxis=dict(type="log", title="выручка, ₽", tickformat=",.0f"),
                      yaxis=dict(title="ДРР к выручке, %", range=[0, 62], ticksuffix=" %"))
    st.plotly_chart(apply_plotly_theme(fig), use_container_width=True, config=PLOT)
    st.caption("Размер точки — расход на рекламу. ДРР обрезан на 60 %.")


def ads_donut(facts: pd.DataFrame, cabinets: pd.DataFrame):
    by = (-facts.groupby("cabinet_id")["ads"].sum()).sort_values(ascending=False)
    by = by[by > 0]
    if by.empty:
        return
    if len(by) == 1:
        common = -facts.loc[facts["sku"] == NO_SKU, "ads"].sum()
        direct = by.iloc[0] - common
        st.markdown(f"**{_pct(common / by.iloc[0] * 100, 0)} % рекламы не делится по товарам**")
        _donut(["по товарам", "не делится по товарам"], [direct, common], [ACCENT, "#64748B"],
               f"{_pct(by.iloc[0] / 1e6, 2)} млн" if by.iloc[0] >= 1e6 else f"{by.iloc[0] / 1e3:.0f} тыс.", "реклама",
               "%{label}: %{value:,.0f} ₽")
        return
    colors = cabinet_colors(cabinets)
    top = by.index[0]
    total = by.sum()
    st.markdown(f"**Куда ушли {_pct(total / 1e6, 2)} млн ₽**" if total >= 1e6 else f"**Куда ушли {rub(total)}**")
    st.caption(f"{_cab_name(cabinets, top)} — {_pct(by.iloc[0] / total * 100, 0)} % бюджета. "
               f"{_pct(-facts.loc[facts['sku'] == NO_SKU, 'ads'].sum() / total * 100, 0)} % по товарам не делится.")
    total = by.sum()
    _donut([_cab_name(cabinets, c) for c in by.index], by.values, [colors[c] for c in by.index],
           f"{_pct(total / 1e6, 2)} млн" if total >= 1e6 else f"{total / 1e3:.0f} тыс.", "реклама",
           "%{label}: %{value:,.0f} ₽")


# ── Финансовый результат ─────────────────────────────────────────────────────

def _period_name(d0: date, d1: date) -> str:
    if d0.day == 1 and (d1 + timedelta(days=1)).day == 1 and d0.month == d1.month:
        return MONTHS[d0.month - 1]
    return f"{d0:%d.%m}–{d1:%d.%m}"


def per100(facts: pd.DataFrame) -> pd.Series:
    """What 100 ₽ of revenue turned into: costs as positive ₽, «Хранение и прочее» closes to the result."""
    rev, profit = facts["revenue"].sum(), facts["profit"].sum()
    s = pd.Series({k: -facts[[c for c in cols if c in facts]].sum().sum() / rev * 100 for k, cols in PER100.items()})
    s["Хранение и прочее"] = 100 - profit / rev * 100 - s.drop("Хранение и прочее").sum()
    return s


def per100_bars(groups: dict[str, pd.DataFrame], title_by: str):
    """One 100 % bar per group (cabinet or month) and the result per 100 ₽ to the right."""
    rows = {k: (per100(v), v["profit"].sum() / v["revenue"].sum() * 100) for k, v in groups.items()
            if v["revenue"].sum() > 0}
    if not rows:
        return
    big = {k: s.drop("Себестоимость").idxmax() for k, (s, _) in rows.items()}
    worst = max(rows, key=lambda k: rows[k][0][big[k]])
    st.markdown(f"**Из каждых 100 ₽ выручки: {big[worst].lower()} у «{worst}» — "
                f"{_pct(rows[worst][0][big[worst]], 0)} ₽**" if len(rows) > 1 else
                f"**Из каждых 100 ₽ выручки {_pct(rows[worst][0].sum(), 1)} ₽ уходит на расходы**")
    names = list(rows)
    fig = go.Figure()
    for (cat, color) in zip(PER100, PER100_COLORS):
        vals = [max(rows[n][0][cat], 0) for n in names]
        fig.add_bar(y=names, x=vals, name=cat, orientation="h", marker_color=color, marker_line_width=0,
                    text=[_pct(v, 0) if v >= 5 else "" for v in vals], textposition="inside",
                    insidetextanchor="middle", hovertemplate="%{y} · " + cat + ": %{x:.1f} ₽ на 100 ₽<extra></extra>")
    res = [rows[n][1] for n in names]
    top = max(sum(max(rows[n][0][c], 0) for c in PER100) for n in names)
    fig.add_scatter(y=names, x=[top * 1.04] * len(names), mode="text", showlegend=False,
                    text=[f"<b>{'+' if r >= 0 else '−'}{_pct(abs(r))} ₽</b>" for r in res], textposition="middle right",
                    textfont=dict(color=[SUCCESS if r >= 0 else DANGER for r in res]), hoverinfo="skip")
    fig.add_vline(x=100, line_color="rgba(148,163,184,0.7)", line_dash="dash", line_width=1)
    fig.update_layout(barmode="stack", height=46 * len(names) + 150, separators=SEP, bargap=0.3,
                      legend=dict(orientation="h", y=1.0, yanchor="bottom", x=0, traceorder="normal"),
                      margin=dict(t=60, l=10, r=10, b=10),
                      xaxis=dict(range=[0, top * 1.18], ticksuffix=" ₽", title=f"₽ на 100 ₽ выручки"),
                      yaxis=dict(autorange="reversed", showgrid=False))
    st.plotly_chart(apply_plotly_theme(fig), use_container_width=True, config=PLOT)
    st.caption(f"Пунктир — 100 ₽: всё, что правее, — убыток. Справа — результат на 100 ₽ ({title_by}).")


# ── ОПиУ по месяцам ──────────────────────────────────────────────────────────

def _weeks(daily: pd.DataFrame) -> pd.DataFrame:
    d = daily.copy()
    dt = pd.to_datetime(d["date"])
    d["week"] = (dt - pd.to_timedelta(dt.dt.weekday, unit="D")).dt.date
    w = d.groupby("week", as_index=False).agg(revenue=("revenue", "sum"), ads=("ads", "sum"),
                                               result=("result", "sum"), days=("date", "nunique"))
    # a week cut by the period is not comparable with whole ones: say so on the axis
    w["label"] = [f"{x:%d.%m}" + (f" ({n} дн.)" if n < 7 else "") for x, n in zip(w["week"], w["days"])]
    return w.rename(columns={"result": "profit"})


def _comparable(periods: pd.DataFrame) -> pd.DataFrame:
    """Whole weeks only when there are at least two of them (months are compared as they are)."""
    if "days" in periods:
        full = periods[periods["days"] == 7]
        if len(full) >= 2:
            return full
    return periods


def trend_chart(periods: pd.DataFrame, step: str):
    """periods: label, revenue, profit, ads (ads negative)."""
    if periods.empty:
        return
    c = _comparable(periods)
    first, last = c.iloc[0], c.iloc[-1]
    if len(c) >= 2 and first["revenue"] > 0:
        r = last["revenue"] / first["revenue"]
        head = (f"Выручка {'выросла' if r >= 1 else 'снизилась'} в {_pct(max(r, 1 / r))} раза "
                f"с {first['label']} по {last['label']}") if abs(r - 1) >= 0.15 else "Выручка держится на одном уровне"
        head += ", прибыль в минусе" if last["profit"] < 0 else ", прибыль в плюсе"
    else:
        head = "Выручка и прибыль"
    st.markdown(f"**{head}**")
    fig = go.Figure()
    fig.add_bar(x=periods["label"], y=periods["revenue"], name="Выручка", marker_color=ACCENT, marker_line_width=0,
                text=[f"{v / 1e6:.1f}".replace(".", ",") if abs(v) >= 1e6 else f"{v / 1e3:.0f} т" for v in periods["revenue"]],
                textposition="outside", cliponaxis=False, hovertemplate="%{x}: %{y:,.0f} ₽<extra>выручка</extra>")
    fig.add_bar(x=periods["label"], y=periods["profit"], name="Прибыль" if step == "м" else "Результат до налогов",
                marker_color=[SUCCESS if v >= 0 else DANGER for v in periods["profit"]], marker_line_width=0,
                hovertemplate="%{x}: %{y:,.0f} ₽<extra>прибыль</extra>")
    fig.update_layout(barmode="group", bargap=0.3, height=320, separators=SEP, legend=dict(orientation="h", y=1.12, x=0),
                      margin=dict(t=30, l=10, r=10, b=10), yaxis=dict(tickformat=",.0f"),
                      xaxis=dict(type="category"))
    fig.add_hline(y=0, line_color="rgba(148,163,184,0.6)", line_width=1)
    st.plotly_chart(apply_plotly_theme(fig), use_container_width=True, config=PLOT)


def ratio_chart(periods: pd.DataFrame):
    """Margin and ДРР in % of revenue per period."""
    p = _comparable(periods[periods["revenue"] > 0])
    if len(p) < 2:
        return
    m = p["profit"] / p["revenue"] * 100
    d = -p["ads"] / p["revenue"] * 100
    dm, dd = m.iloc[-1] - m.iloc[0], d.iloc[-1] - d.iloc[0]
    st.markdown(f"**Маржа {'▲' if dm >= 0 else '▼'} {_pct(abs(dm))} п.п., ДРР {'▼' if dd <= 0 else '▲'} "
                f"{_pct(abs(dd))} п.п. с {p['label'].iloc[0]}**")
    fig = go.Figure()
    fig.add_scatter(x=p["label"], y=m, name="Маржа", mode="lines+markers", line=dict(color=DANGER if m.iloc[-1] < 0 else SUCCESS, width=2.5),
                    hovertemplate="%{x}: %{y:.1f} %<extra>маржа</extra>")
    fig.add_scatter(x=p["label"], y=d, name="ДРР", mode="lines+markers", line=dict(color=ADS_COLOR, width=2.5),
                    hovertemplate="%{x}: %{y:.1f} %<extra>ДРР</extra>")
    fig.add_hline(y=0, line_color="rgba(148,163,184,0.6)", line_width=1)
    fig.update_layout(height=300, separators=SEP, legend=dict(orientation="h", y=1.12, x=0),
                      margin=dict(t=30, l=10, r=10, b=10), yaxis=dict(ticksuffix=" %"), xaxis=dict(type="category"))
    st.plotly_chart(apply_plotly_theme(fig), use_container_width=True, config=PLOT)


def opiu_overview(facts: pd.DataFrame, g: pd.DataFrame, daily: pd.DataFrame, months: list[str]):
    """g: summarize by month (sorted); daily: daily_results of the same scope (for weeks)."""
    step = st.segmented_control("Шаг графиков", ["По месяцам", "По неделям"], key="opiu_step",
                                default="По месяцам" if len(g) >= 3 else "По неделям") or "По месяцам"
    if step == "По неделям" and not daily.empty:
        periods = _weeks(daily)
        periods = periods[periods["revenue"] != 0]
        s = "н"
    else:
        periods = g.assign(label=[m.split(" ·")[0] for m in months])[["label", "revenue", "profit", "ads"]]
        s = "м"
    with card():
        trend_chart(periods, s)
        if s == "н":
            st.caption("По неделям — результат до налогов: налог считается за месяц. Неделя — с понедельника.")
    a, b = st.columns(2)
    with card(a):
        per100_bars({m.split(" ·")[0]: p for m, (_, p) in zip(months, facts.groupby("month"))}, "по месяцам")
    with card(b):
        ratio_chart(periods)
