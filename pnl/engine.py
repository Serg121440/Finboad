"""P&L calculation from stored data. Pure pandas, no Streamlit.

Main result is a fact table with one row per (cabinet, month, sku) and money
columns for every P&L line, from which every page aggregates what it needs:
по маркетплейсу, по кабинету, по месяцам, по товарам.

Signs: revenue > 0, all costs < 0, profit = sum of the row.
"""

from dataclasses import dataclass, field
from datetime import date, timedelta

import numpy as np
import pandas as pd

from pnl.categories import CATEGORIES, line_of
from pnl.wb import normalize_article
from pnl.tax import MonthInput, compute_entity_year

MONEY_LINES = ["revenue", "commission", "logistics", "storage", "penalties", "services",
               "other", "ads", "cogs", "vat", "tax"]

LINE_TITLES = {
    "revenue": "Выручка за вычетом возвратов",
    "commission": "Комиссия МП с эквайрингом",
    "logistics": "Логистика",
    "storage": "Хранение и склад",
    "penalties": "Штрафы и удержания",
    "services": "Подписки и сервисы",
    "other": "Компенсации и прочее",
    "ads": "Реклама",
    "cogs": "Себестоимость",
    "vat": "НДС",
    "tax": "Налог",
    "mp_result": "К перечислению после рекламы",
    "profit": "Прибыль до постоянных расходов",
}

OZON_CPC_TYPES = {"Оплата за клик"}
OZON_CPO_TYPES = {"Продвижение товара", "Продвижение с оплатой за заказ"}


@dataclass
class Data:
    """Frames loaded from the database (see pnl.data.load)."""
    cabinets: pd.DataFrame            # id, marketplace, name, entity_id
    entities: pd.DataFrame            # id, name, kind
    tax_settings: pd.DataFrame        # entity_id, valid_from, regime, usn_rate, vat_mode, ...
    ledger: pd.DataFrame              # cabinet_id, date, sku, category, amount, qty, posting, raw_type
    ads: pd.DataFrame                 # cabinet_id, date, sku, amount, kind, campaign_id
    campaigns: pd.DataFrame           # cabinet_id, campaign_id, type
    orders: pd.DataFrame              # cabinet_id, date, sku, qty, amount, cancelled, status, posting
    products: pd.DataFrame            # cabinet_id, sku, article, name, category, vat10
    cogs: pd.DataFrame                # article, cabinet_id, valid_from, cost
    fixed: pd.DataFrame               # entity_id, cabinet_id, month, item, amount
    date_from: date = None
    date_to: date = None
    extra: dict = field(default_factory=dict)
    # WB: what the realization reports say about each order (srid), whenever it was sold:
    # cabinet_id, posting, sold (pcs sold), returned (pcs returned)
    order_sales: pd.DataFrame = field(default_factory=lambda: pd.DataFrame(
        columns=["cabinet_id", "posting", "sold", "returned"]))


NO_SKU = ""  # rows not tied to a product (общие расходы)


def _skus(df: pd.DataFrame) -> pd.DataFrame:
    if "sku" in df:
        df = df.copy()
        df["sku"] = df["sku"].map(lambda v: NO_SKU if v is None or (isinstance(v, float) and np.isnan(v))
                                  else str(v).split(".")[0] if isinstance(v, float) else str(v))
    return df


def normalize(d: "Data") -> "Data":
    """Same dtypes everywhere: sku as str ('' = no product), ids as int."""
    for name in ("ledger", "ads", "orders", "products"):
        setattr(d, name, _skus(getattr(d, name)))
    return d


def _month(s: pd.Series) -> pd.Series:
    return pd.to_datetime(s).dt.to_period("M").dt.to_timestamp().dt.date


def _day(s: pd.Series) -> pd.Series:
    return pd.to_datetime(s).dt.date


# ── ads ──────────────────────────────────────────────────────────────────────

def ads_by_sku(d: Data, bucket=_month) -> pd.DataFrame:
    """Ad money per (cabinet_id, month, sku); sku None = общий расход кабинета. bucket=_day: per day.

    Ozon: the money is the ad lines of the accrual report; click money is split by
    the click statistics per SKU, «оплата за заказ: выбранные товары» by the
    orders report, everything else («все товары», brand shelf, …) stays common.
    WB: the ad cabinet spend (not in the realization report).
    """
    out = []
    led = d.ledger[d.ledger["category"] == "ads_mp"].copy()
    if not led.empty:
        led["month"] = bucket(led["date"])
        # click/order shares are always monthly, as in the product table, even when money is per day
        led["period"] = _month(led["date"])
        camp_type = {}
        if not d.campaigns.empty:
            camp_type = {(r.cabinet_id, str(r.campaign_id)): r.type for r in d.campaigns.itertuples()}

        def pool(r):
            if r.sku != NO_SKU:
                return "direct"
            if r.raw_type in OZON_CPC_TYPES:
                return "cpc"
            if r.raw_type in OZON_CPO_TYPES and camp_type.get((r.cabinet_id, str(r.posting))) == "SEARCH_PROMO":
                return "cpo"
            return "common"

        led["pool"] = [pool(r) for r in led.itertuples()]
        # rows with impressions but no money are kept for CTR; as weights they would make a zero pool
        alloc = d.ads[d.ads["kind"].isin(["alloc_cpc", "alloc_cpo"]) & (d.ads["amount"] > 0)].copy()
        if not alloc.empty:
            alloc["period"] = _month(alloc["date"])
            alloc["pool"] = alloc["kind"].str.replace("alloc_", "", regex=False)
            w = alloc.groupby(["cabinet_id", "period", "pool", "sku"], as_index=False)["amount"].sum()
            w["share"] = w["amount"] / w.groupby(["cabinet_id", "period", "pool"])["amount"].transform("sum")
        else:
            w = pd.DataFrame(columns=["cabinet_id", "period", "pool", "sku", "share"])

        money = led.groupby(["cabinet_id", "month", "period", "pool", "sku"], dropna=False,
                            as_index=False)["amount"].sum()
        direct = money[money["pool"] == "direct"][["cabinet_id", "month", "sku", "amount"]]
        out.append(direct)
        for p in ("cpc", "cpo"):
            m = money[money["pool"] == p].groupby(["cabinet_id", "month", "period"], as_index=False)["amount"].sum()
            if m.empty:
                continue
            split = m.merge(w[w["pool"] == p][["cabinet_id", "period", "sku", "share"]],
                            on=["cabinet_id", "period"], how="left")
            has = split["share"].notna()
            if has.any():
                split.loc[has, "amount"] = split.loc[has, "amount"] * split.loc[has, "share"].astype(float)
            split.loc[~has, "sku"] = NO_SKU
            out.append(split[["cabinet_id", "month", "sku", "amount"]])
        common = money[money["pool"] == "common"].groupby(["cabinet_id", "month"], as_index=False)["amount"].sum()
        common["sku"] = NO_SKU
        out.append(common[["cabinet_id", "month", "sku", "amount"]])

    spend = d.ads[d.ads["kind"] == "spend"].copy()
    if not spend.empty:
        spend["month"] = bucket(spend["date"])
        spend["amount"] = -spend["amount"]
        out.append(spend.groupby(["cabinet_id", "month", "sku"], dropna=False, as_index=False)["amount"].sum())

    if not out:
        return pd.DataFrame(columns=["cabinet_id", "month", "sku", "ads"])
    res = _skus(pd.concat(out, ignore_index=True))
    res = res.groupby(["cabinet_id", "month", "sku"], as_index=False)["amount"].sum()
    return res.rename(columns={"amount": "ads"})


# ── cost of goods ────────────────────────────────────────────────────────────

def cogs_lines(d: Data, sales: pd.DataFrame) -> pd.DataFrame:
    """−qty × cost at the sale date, per ledger sale/return row. Adds cost, cogs, has_cost.

    A cabinet-specific cost wins over the cost for all cabinets."""
    sales = sales.reset_index(drop=True).copy()
    sales["cost"] = np.nan
    if not d.cogs.empty and not sales.empty:
        cg = d.cogs.copy()
        # «00000002479» in one source and «2479» in another are the same article
        sales["article"] = sales["article"].map(normalize_article)
        cg["article"] = cg["article"].map(normalize_article)
        cg["valid_from"] = pd.to_datetime(cg["valid_from"])
        sales["_dt"] = pd.to_datetime(sales["date"])
        sales["_i"] = sales.index
        for scope in ("cabinet", "global"):
            part = cg[cg["cabinet_id"].notna()] if scope == "cabinet" else cg[cg["cabinet_id"].isna()]
            left = sales[sales["cost"].isna()].sort_values("_dt")
            if part.empty or left.empty:
                continue
            by = ["article", "cabinet_id"] if scope == "cabinet" else ["article"]
            right = part.sort_values("valid_from")[by + ["valid_from", "cost"]].rename(columns={"cost": "_c"})
            if scope == "cabinet":
                right["cabinet_id"] = right["cabinet_id"].astype(int)
                left = left.assign(cabinet_id=left["cabinet_id"].astype(int))
            m = pd.merge_asof(left, right, left_on="_dt", right_on="valid_from", by=by,
                              direction="backward")
            hit = m[m["_c"].notna()]
            sales.loc[hit["_i"].values, "cost"] = hit["_c"].values
        sales = sales.drop(columns=["_dt", "_i"])
    sales["has_cost"] = sales["cost"].notna()
    sales["cogs"] = -(sales["qty"] * sales["cost"].fillna(0))
    return sales


# ── fact table ───────────────────────────────────────────────────────────────

def fact_table(d: Data, bucket=_month) -> pd.DataFrame:
    """Rows (cabinet_id, month, sku) with money lines, quantities and cost flags. bucket=_day: «month» holds the day."""
    led = d.ledger.copy()
    if led.empty:
        led = pd.DataFrame(columns=["cabinet_id", "date", "sku", "category", "amount", "qty"])
    led["month"] = bucket(led["date"]) if len(led) else pd.Series(index=led.index, dtype=object)
    led["line"] = led["category"].map(line_of)
    led = led[~led["line"].isin(["ads", "excluded"])]

    keys = ["cabinet_id", "month", "sku"]
    money = led.pivot_table(index=keys, columns="line", values="amount", aggfunc="sum",
                            fill_value=0, dropna=False).reset_index() if len(led) else pd.DataFrame(columns=keys)
    money.columns.name = None

    # acquiring is part of commission but is charged per order, not per sale
    acq = led[led["category"] == "acquiring"].groupby(keys, dropna=False, as_index=False)["amount"].sum() \
        .rename(columns={"amount": "acquiring"})

    sales = led[led["category"].isin(["sale", "return"])].copy()
    sales = sales.merge(d.products[["cabinet_id", "sku", "article"]], on=["cabinet_id", "sku"], how="left")
    sales["article"] = sales["article"].fillna("")
    sales = cogs_lines(d, sales)
    sales["sold"] = sales["qty"].clip(lower=0)
    sales["returned"] = (-sales["qty"]).clip(lower=0)
    sales["sales_gross"] = sales["amount"].clip(lower=0)
    sales["cost_missing_qty"] = np.where(sales["has_cost"], 0, sales["qty"])
    q = sales.groupby(keys, dropna=False, as_index=False)[
        ["sold", "returned", "sales_gross", "cogs", "cost_missing_qty"]].sum()

    ads = ads_by_sku(d, bucket)
    f = money.merge(q, on=keys, how="outer").merge(ads, on=keys, how="outer").merge(acq, on=keys, how="outer")
    for c in MONEY_LINES + ["sold", "returned", "sales_gross", "cost_missing_qty", "acquiring"]:
        if c not in f:
            f[c] = 0.0
        f[c] = f[c].fillna(0.0)
    f["net_qty"] = f["sold"] - f["returned"]
    return f


ORDER_COLS = ["ordered_qty", "ordered_sum", "cancelled_qty", "cancelled_sum", "delivered_qty",
              "refused_qty", "transit_qty", "unknown_qty"]


def wb_status(o: pd.DataFrame, sales: pd.DataFrame, wb_ids) -> pd.Series:
    """WB order status from the realization reports, matched by srid: «delivered» — sold and kept,
    «refused» — sold and returned, «transit» — not in a report yet. WB's orders API gives only
    «cancelled»; lines without a srid stay unknown ("")."""
    st = o["status"].fillna("").astype(str) if "status" in o else pd.Series("", index=o.index)
    post = o["posting"].fillna("").astype(str) if "posting" in o else pd.Series("", index=o.index)
    wb = o["cabinet_id"].isin(list(wb_ids)) & (st == "") & (post != "") & ~o["cancelled"].astype(bool)
    if not wb.any():
        return st
    s = sales.groupby(["cabinet_id", "posting"])[["sold", "returned"]].sum() if not sales.empty else None
    keys = list(zip(o.loc[wb, "cabinet_id"], post[wb]))
    sold = s["sold"].reindex(keys).fillna(0).to_numpy() if s is not None else np.zeros(len(keys))
    back = s["returned"].reindex(keys).fillna(0).to_numpy() if s is not None else np.zeros(len(keys))
    st = st.copy()
    st[wb] = np.select([(sold > 0) & (back >= sold), sold > 0], ["refused", "delivered"], "transit")
    return st


def order_outcome(o: pd.DataFrame) -> pd.Series:
    """What became of each order line: delivered / refused (bought, then returned) / cancelled /
    transit / unknown (no status stored)."""
    st = o["status"].fillna("") if "status" in o else pd.Series("", index=o.index)
    return pd.Series(np.select([o["cancelled"].astype(bool), st == "delivered", st == "refused", st == ""],
                               ["cancelled", "delivered", "refused", "unknown"], "transit"), index=o.index)


def orders_table(d: Data) -> pd.DataFrame:
    o = d.orders.copy()
    if o.empty:
        return pd.DataFrame(columns=["cabinet_id", "month", "sku"] + ORDER_COLS)
    o["month"] = _month(o["date"])
    wb_ids = d.cabinets.loc[d.cabinets["marketplace"] == "wb", "id"] if not d.cabinets.empty else []
    o["status"] = wb_status(o, d.order_sales, wb_ids)
    out = order_outcome(o)
    o["c_qty"] = np.where(out == "cancelled", o["qty"], 0)
    o["c_sum"] = np.where(out == "cancelled", o["amount"], 0)
    for k in ("delivered", "refused", "transit", "unknown"):
        o[f"{k}_qty"] = np.where(out == k, o["qty"], 0)
    return o.groupby(["cabinet_id", "month", "sku"], as_index=False).agg(
        ordered_qty=("qty", "sum"), ordered_sum=("amount", "sum"),
        cancelled_qty=("c_qty", "sum"), cancelled_sum=("c_sum", "sum"),
        delivered_qty=("delivered_qty", "sum"), refused_qty=("refused_qty", "sum"),
        transit_qty=("transit_qty", "sum"), unknown_qty=("unknown_qty", "sum"))


# ── taxes ────────────────────────────────────────────────────────────────────

def _settings_for(d: Data, entity_id, month: date) -> dict | None:
    ts = d.tax_settings[d.tax_settings["entity_id"] == entity_id]
    ts = ts[pd.to_datetime(ts["valid_from"]) <= pd.Timestamp(month) + pd.offsets.MonthEnd(0)]
    if ts.empty:
        return None
    r = ts.sort_values("valid_from").iloc[-1]
    return {"regime": r["regime"], "usn_rate": r.get("usn_rate"), "vat_mode": r.get("vat_mode") or "auto",
            "has_employees": bool(r.get("has_employees")),
            "ip_contrib_monthly": float(r.get("ip_contrib_monthly") or 0),
            "prior_year_revenue": float(r.get("vat_vs_prior_year") or 0)}


def entity_month_taxes(d: Data, f_all: pd.DataFrame, fixed_em: pd.DataFrame) -> pd.DataFrame:
    """VAT and income tax per (entity_id, month) from year-to-date facts."""
    cab_entity = dict(zip(d.cabinets["id"], d.cabinets["entity_id"]))
    f = f_all.copy()
    f["entity_id"] = f["cabinet_id"].map(cab_entity)
    vat10 = set()
    if not d.products.empty:
        vat10 = {(r.cabinet_id, r.sku) for r in d.products[d.products["vat10"].fillna(False)].itertuples()}
    f["rev10"] = [rv if (c, s) in vat10 else 0.0 for c, s, rv in zip(f["cabinet_id"], f["sku"], f["revenue"])]
    cost_cols = ["commission", "logistics", "storage", "penalties", "services", "other", "ads"]

    rows = []
    for ent, fe in f[f["entity_id"].notna()].groupby("entity_id"):
        fe = fe.assign(year=pd.to_datetime(fe["month"]).dt.year)
        for year, fy in fe.groupby("year"):
            last = pd.Timestamp(max(fy["month"])).month
            full = [date(int(year), m, 1) for m in range(1, last + 1)]
            inputs, settings = [], {}
            for mo in full:
                fm = fy[fy["month"] == mo]
                fixed = 0.0
                if not fixed_em.empty:
                    fixed = float(fixed_em[(fixed_em["entity_id"] == ent) & (fixed_em["month"] == mo)]["amount"].sum())
                inputs.append(MonthInput(int(year), mo.month, float(fm["revenue"].sum()), float(fm["rev10"].sum()),
                                         float(-fm[cost_cols].sum().sum()), float(-fm["cogs"].sum()), fixed))
                st = _settings_for(d, ent, mo)
                settings[mo.month] = st or {"regime": "NONE"}
            if all(v["regime"] == "NONE" for v in settings.values()):
                continue
            res = compute_entity_year("NONE", inputs, settings_by_month=settings)
            for mo, mi, mt in zip(full, inputs, res):
                rows.append({"entity_id": ent, "month": mo, "vat_mode": mt.vat_mode, "vat": mt.vat,
                             "tax": mt.tax, "note": mt.note, "month_revenue": mi.revenue})
    return pd.DataFrame(rows, columns=["entity_id", "month", "vat_mode", "vat", "tax", "note", "month_revenue"])


def allocate_taxes(d: Data, f: pd.DataFrame, taxes: pd.DataFrame) -> pd.DataFrame:
    """Spread each entity-month VAT and tax over period rows by their share of the month revenue."""
    f = f.copy()
    f["vat"] = 0.0
    f["tax"] = 0.0
    if taxes.empty or f.empty:
        return f
    cab_entity = dict(zip(d.cabinets["id"], d.cabinets["entity_id"]))
    ent = f["cabinet_id"].map(cab_entity)
    t = taxes.set_index(["entity_id", "month"])
    for i, (e, mo, rev) in enumerate(zip(ent, f["month"], f["revenue"])):
        if pd.isna(e) or (e, mo) not in t.index:
            continue
        row = t.loc[(e, mo)]
        total = row["month_revenue"]
        if total > 0 and rev > 0:
            f.iat[i, f.columns.get_loc("vat")] = -row["vat"] * rev / total
            f.iat[i, f.columns.get_loc("tax")] = -row["tax"] * rev / total
    return f


# ── fixed costs ──────────────────────────────────────────────────────────────

def fixed_costs(d: Data) -> pd.DataFrame:
    """Fixed costs prorated to the selected period, per (entity_id, cabinet_id, month, item)."""
    fx = d.fixed.copy()
    if fx.empty:
        return pd.DataFrame(columns=["entity_id", "cabinet_id", "month", "item", "amount", "full_amount"])
    fx["month"] = pd.to_datetime(fx["month"]).dt.date
    shares = []
    for mo in fx["month"]:
        start, end = mo, (pd.Timestamp(mo) + pd.offsets.MonthEnd(0)).date()
        a, b = max(start, d.date_from), min(end, d.date_to)
        days = (end - start).days + 1
        shares.append(max(0, (b - a).days + 1) / days)
    fx["full_amount"] = fx["amount"]
    fx["amount"] = fx["amount"] * shares
    return fx[fx["amount"] != 0]


# ── public API ───────────────────────────────────────────────────────────────

@dataclass
class Result:
    facts: pd.DataFrame        # (cabinet_id, month, sku) rows inside the period
    orders: pd.DataFrame       # (cabinet_id, month, sku) orders inside the period
    fixed: pd.DataFrame        # fixed costs prorated to the period
    taxes: pd.DataFrame        # per entity/month
    cabinets: pd.DataFrame
    products: pd.DataFrame
    details: pd.DataFrame = field(default_factory=pd.DataFrame)  # (cabinet_id, line, category, raw_type) amounts


# P&L lines whose ledger breakdown the reports can expand
DETAIL_LINES = ["revenue", "commission", "logistics", "storage", "penalties", "services", "other"]


def ledger_details(ledger: pd.DataFrame) -> pd.DataFrame:
    """Ledger summed by (cabinet, line, category, accrual type) — what each P&L line is made of.
    The sum per line equals that line in the fact table."""
    cols = ["cabinet_id", "line", "category", "raw_type", "amount"]
    if ledger.empty:
        return pd.DataFrame(columns=cols)
    raw = ledger["raw_type"] if "raw_type" in ledger else pd.Series("", index=ledger.index)
    led = ledger.assign(line=ledger["category"].map(line_of), raw_type=raw.fillna("").astype(str).str.strip())
    led = led[led["line"].isin(DETAIL_LINES)]
    g = led.groupby(cols[:-1], as_index=False)["amount"].sum()
    return g[g["amount"].round(2) != 0][cols]


def _in_period(df: pd.DataFrame, d: Data) -> pd.DataFrame:
    if df.empty:
        return df
    dt = pd.to_datetime(df["date"]).dt.date
    return df[(dt >= d.date_from) & (dt <= d.date_to)]


def compute(d: Data) -> Result:
    """d holds data from Jan 1 of date_from's year (YTD taxes need it); the result
    covers [d.date_from, d.date_to]."""
    d = normalize(d)
    f_all = fact_table(d)
    fx_all = d.fixed.copy()
    if not fx_all.empty:
        fx_all["month"] = pd.to_datetime(fx_all["month"]).dt.date
        cab_entity = dict(zip(d.cabinets["id"], d.cabinets["entity_id"]))
        fx_all["entity_id"] = fx_all["entity_id"].fillna(fx_all["cabinet_id"].map(cab_entity))
        fx_em = fx_all.groupby(["entity_id", "month"], as_index=False)["amount"].sum()
    else:
        fx_em = pd.DataFrame(columns=["entity_id", "month", "amount"])
    taxes = entity_month_taxes(d, f_all, fx_em)

    dp = Data(**{**d.__dict__, "ledger": _in_period(d.ledger, d), "ads": _in_period(d.ads, d),
                 "orders": _in_period(d.orders, d)})
    f = allocate_taxes(d, fact_table(dp), taxes)
    f["mp_result"] = f[["revenue", "commission", "logistics", "storage", "penalties",
                        "services", "other", "ads"]].sum(axis=1)
    f["profit"] = f["mp_result"] + f["cogs"] + f["vat"] + f["tax"]
    lo = d.date_from.replace(day=1)
    taxes = taxes[pd.to_datetime(taxes["month"]) >= pd.Timestamp(lo)] if not taxes.empty else taxes
    o = orders_table(dp)
    sel = d.extra.get("selected")
    if sel:
        f = f[f["cabinet_id"].isin(sel)]
        o = o[o["cabinet_id"].isin(sel)]
    det = ledger_details(dp.ledger)
    if sel:
        det = det[det["cabinet_id"].isin(sel)]
    return Result(f.reset_index(drop=True), o, fixed_costs(d), taxes, d.cabinets, d.products,
                  det.reset_index(drop=True))


def daily(d: Data, cabinet_id: int, sku: str) -> pd.DataFrame:
    """One product by day inside [date_from, date_to]: revenue, ads, cost of goods and the result
    before taxes (taxes are per month and entity, they don't split by day). Days without data — zeros."""
    d = normalize(d)
    keep = lambda df: df[(df["cabinet_id"] == cabinet_id) & (df["sku"] == sku)] if not df.empty else df
    ads = d.ads[(d.ads["cabinet_id"] == cabinet_id) & ((d.ads["sku"] == sku) | (d.ads["kind"] != "spend"))] \
        if not d.ads.empty else d.ads          # click/order shares of other products are needed to split Ozon ads
    dp = Data(**{**d.__dict__, "ledger": _in_period(d.ledger[d.ledger["cabinet_id"] == cabinet_id], d),
                 "ads": _in_period(ads, d), "orders": _in_period(keep(d.orders), d)})
    f = keep(fact_table(dp, _day))
    days = pd.DataFrame({"month": pd.date_range(d.date_from, d.date_to).date})
    cols = ["revenue", "commission", "logistics", "storage", "penalties", "services", "other", "ads", "cogs",
            "sold", "returned"]
    out = days.merge(f.groupby("month", as_index=False)[cols].sum(), on="month", how="left").fillna(0.0)
    out["result"] = out[cols[:9]].sum(axis=1)
    o = dp.orders
    ordered = o.groupby(_day(o["date"]))["qty"].sum() if not o.empty else pd.Series(dtype=float)
    out["ordered_qty"] = out["month"].map(ordered).fillna(0.0)
    return out.rename(columns={"month": "date"})


def daily_totals(d: Data) -> pd.DataFrame:
    """All products by day inside [date_from, date_to]: orders (not cancelled), ₽ and pcs, by order date,
    and ad money (as in the P&L, a cost: negative) by accrual date. Days without data — zeros."""
    d = normalize(d)
    selected = d.extra.get("selected")
    days = pd.DataFrame({"date": pd.date_range(d.date_from, d.date_to).date})
    o = _in_period(d.orders, d)
    if not o.empty:
        o = o[~o["cancelled"].astype(bool)]
        if selected:
            o = o[o["cabinet_id"].isin(selected)]
        o = o.groupby(_day(o["date"])).agg(ordered_sum=("amount", "sum"), ordered_qty=("qty", "sum"))
        days = days.merge(o, left_on="date", right_index=True, how="left")
    a = ads_by_sku(d, _day)
    if not a.empty:
        if selected:
            a = a[a["cabinet_id"].isin(selected)]
        a = a[(a["month"] >= d.date_from) & (a["month"] <= d.date_to)].groupby("month")["ads"].sum()
        days["ads"] = days["date"].map(a)
    for c in ("ordered_sum", "ordered_qty", "ads"):
        days[c] = days[c].fillna(0.0) if c in days else 0.0
    return days


def _period_data(d: Data) -> Data:
    return Data(**{**d.__dict__, "ledger": _in_period(d.ledger, d), "ads": _in_period(d.ads, d),
                   "orders": _in_period(d.orders, d)})


def daily_results(d: Data) -> pd.DataFrame:
    """Each cabinet by day inside [date_from, date_to]: money lines and the result before taxes
    (taxes are per month and entity, they don't split by day). Only days with data."""
    d = normalize(d)
    f = fact_table(_period_data(d), _day)
    sel = d.extra.get("selected")
    if sel:
        f = f[f["cabinet_id"].isin(sel)]
    cols = [c for c in MONEY_LINES if c not in ("vat", "tax")]
    g = f.groupby(["cabinet_id", "month"], as_index=False)[cols].sum().rename(columns={"month": "date"})
    g["result"] = g[cols].sum(axis=1)
    return g


def ads_daily(d: Data) -> pd.DataFrame:
    """Ad money (positive) and orders (not cancelled, ₽) per (cabinet_id, date, sku) inside the period;
    sku '' — ad money not tied to a product. views / clicks / click_money — the ad statistics behind
    CTR and the cost of a click (zeros where the statistics were loaded before they were stored)."""
    d = normalize(d)
    dp = _period_data(d)
    a = ads_by_sku(dp, _day).rename(columns={"month": "date"})
    a["ads"] = -a["ads"]
    o = dp.orders
    if not o.empty:
        o = o[~o["cancelled"].astype(bool)]
        o = o.assign(date=_day(o["date"])).groupby(["cabinet_id", "date", "sku"], as_index=False)["amount"].sum() \
            .rename(columns={"amount": "ordered_sum"})
    else:
        o = pd.DataFrame(columns=["cabinet_id", "date", "sku", "ordered_sum"])
    # impressions and clicks of the ad statistics (Ozon CPC, WB); the money stays from ads_by_sku
    seen = dp.ads[dp.ads["kind"].isin(["alloc_cpc", "spend"])] if not dp.ads.empty else dp.ads
    if not seen.empty and "views" in seen:
        views, clicks = seen["views"].fillna(0), seen["clicks"].fillna(0)
        # rows loaded before impressions were stored keep their money out of the cost of a click
        measured = (views > 0) | (clicks > 0)
        seen = seen.assign(date=_day(seen["date"]), views=views, clicks=clicks,
                           click_money=seen["amount"].fillna(0).where(measured, 0.0))
        seen = seen.groupby(["cabinet_id", "date", "sku"], as_index=False)[["views", "clicks", "click_money"]].sum()
    else:
        seen = pd.DataFrame(columns=["cabinet_id", "date", "sku", "views", "clicks", "click_money"])
    out = a.merge(o, on=["cabinet_id", "date", "sku"], how="outer") \
        .merge(seen, on=["cabinet_id", "date", "sku"], how="outer")
    cols = ["ads", "ordered_sum", "views", "clicks", "click_money"]
    out[cols] = out[cols].astype(float).fillna(0.0)
    sel = d.extra.get("selected")
    if sel:
        out = out[out["cabinet_id"].isin(sel)]
    return out.reset_index(drop=True)


def summarize(facts: pd.DataFrame, by: list[str]) -> pd.DataFrame:
    cols = MONEY_LINES + ["mp_result", "profit", "sold", "returned", "net_qty", "sales_gross",
                          "cost_missing_qty", "acquiring"]
    g = facts.groupby(by, dropna=False, as_index=False)[cols].sum()
    rev = g["revenue"].replace(0, np.nan)
    g["margin"] = g["profit"] / rev
    g["drr"] = -g["ads"] / rev
    g["roi"] = g["profit"] / (-g["cogs"]).replace(0, np.nan)
    return g
