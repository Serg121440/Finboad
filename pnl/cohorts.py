"""Ozon order cohorts. Actual money stays on the accrual date in the P&L."""

from datetime import date, timedelta

import pandas as pd

from pnl.categories import line_of
from pnl.engine import Data, cogs_lines, order_outcome

HISTORY_DAYS = 90
MATURITY_DAYS = 14
MIN_ORDER_SAMPLE = 10
KEY = ["posting", "sku"]
OZON_NEW_PRICES = date(2026, 12, 1)


def _week(days: pd.Series) -> pd.Series:
    return pd.to_datetime(days).dt.to_period("W-SUN").dt.start_time.dt.date


def _forecast(orders, sales, through, history_from):
    """Price from booked sales; transit probability from older, matched orders."""
    mature = orders[orders["date"].between(history_from, through - timedelta(days=21))]
    stats = mature.groupby("sku")[["qty", "kept"]].sum()
    rates = (stats["kept"] / stats["qty"]).where(stats["qty"] >= MIN_ORDER_SAMPLE)

    price_from = through - timedelta(days=29)
    if through >= OZON_NEW_PRICES:
        price_from = max(price_from, OZON_NEW_PRICES)
    recent = sales[(sales["date"] >= price_from) & (sales["qty"] > 0) & (sales["amount"] > 0)]
    values = recent.groupby("sku")[["amount", "qty"]].sum()
    prices = values["amount"] / values["qty"]

    chance = orders["sku"].map(rates).where(orders["outcome"] == "transit")
    chance = chance.mask(orders["outcome"] == "delivered", 1.0)
    chance = chance.where(orders["date"] >= through - timedelta(days=45))
    return orders["pending_qty"] * orders["sku"].map(prices) * chance


def weekly_cohorts(d: Data, cabinet_id: int, date_from: date, date_to: date, through: date,
                   *, forecast_available: bool, history_from: date | None = None) -> pd.DataFrame:
    """One row per order week, including later accruals through the observation date."""
    orders = d.orders[d.orders["cabinet_id"] == cabinet_id].copy()
    orders = orders[(orders["qty"] > 0) & (orders["date"] <= through)]
    orders["outcome"] = order_outcome(orders)
    orders["week"] = _week(orders["date"])
    orders["known_order"] = orders["posting"].fillna("").ne("") & orders["sku"].fillna("").ne("")
    keys = orders.loc[orders["known_order"], KEY + ["date", "week"]].drop_duplicates(KEY)

    ledger = d.ledger[d.ledger["cabinet_id"] == cabinet_id].copy()
    ledger = ledger[ledger["date"] <= through]
    finance = ledger[ledger["category"].isin(["sale", "return"])]
    matched = ledger.merge(keys.rename(columns={"date": "ordered_on"}), on=KEY, how="inner")
    matched = matched[matched["date"] >= matched["ordered_on"]]
    sales = matched[matched["category"].isin(["sale", "return"])].copy()
    sales["sold"] = sales["qty"].clip(lower=0)
    sales["returned"] = (-sales["qty"]).clip(lower=0)
    quantities = sales.groupby(KEY)[["sold", "returned"]].sum().reset_index()
    orders = orders.merge(quantities, on=KEY, how="left", validate="many_to_one")
    orders[["sold", "returned"]] = orders[["sold", "returned"]].fillna(0)
    orders["kept"] = (orders["sold"] - orders["returned"]).clip(lower=0)
    orders["kept"] = orders[["kept", "qty"]].min(axis=1)
    # A return can arrive without its sale. It must not revive a forecast.
    remaining = (orders["qty"] - orders[["sold", "returned"]].max(axis=1)).clip(lower=0)
    orders["pending_qty"] = remaining.where(~orders["outcome"].isin(["cancelled", "refused"]), 0)
    orders["delivered_pending"] = orders["pending_qty"].where(orders["outcome"] == "delivered", 0)
    orders["transit_pending"] = orders["pending_qty"].where(orders["outcome"] == "transit", 0)
    orders["cancelled_qty"] = orders["qty"].where(orders["outcome"] == "cancelled", 0)
    orders["forecast"] = (
        _forecast(orders, finance[finance["category"] == "sale"], through,
                  history_from or through - timedelta(days=HISTORY_DAYS)).where(orders["known_order"])
        if forecast_available else float("nan")
    )
    orders.loc[orders["pending_qty"] == 0, "forecast"] = 0.0
    orders["unestimated_qty"] = orders["pending_qty"].where(orders["forecast"].isna(), 0)

    chosen = orders[orders["date"].between(date_from, date_to)]
    weekly = chosen.groupby("week")[[
        "qty", "cancelled_qty", "sold", "returned", "pending_qty", "delivered_pending",
        "transit_pending", "unestimated_qty",
    ]].sum().rename(columns={"qty": "ordered"})
    weekly["forecast"] = chosen.groupby("week")["forecast"].sum(min_count=1)
    weekly["forecast"] = weekly["forecast"].mask(
        (weekly["pending_qty"] > 0) & (weekly["pending_qty"] == weekly["unestimated_qty"])
    )

    chosen_keys = chosen.loc[chosen["known_order"], KEY].drop_duplicates()
    revenue = sales.merge(chosen_keys, on=KEY)
    articles = d.products.loc[d.products["cabinet_id"] == cabinet_id, ["sku", "article"]]
    sold_items = revenue.merge(articles, on="sku", how="left", validate="many_to_one")
    sold_items["article"] = sold_items["article"].fillna("")
    sold_items = cogs_lines(d, sold_items)
    sold_items["missing_cost"] = sold_items["qty"].abs().where(~sold_items["has_cost"], 0)
    actual = sold_items.groupby("week")[["amount", "cogs", "missing_cost"]].sum().rename(
        columns={"amount": "revenue"}
    )

    attached = matched.merge(chosen_keys, on=KEY)
    attributed_costs = attached[~attached["category"].map(line_of).isin(["ads", "excluded", "revenue"])]
    services = attributed_costs.groupby("week")["amount"].sum().rename("services")
    ads = ledger[(ledger["category"] == "ads_mp") & ledger["date"].between(date_from, date_to)]
    # Ad charges normally identify a campaign. Use an order date only when both identifiers match.
    ads = ads.merge(keys, on=KEY, how="left", suffixes=("", "_order"), validate="many_to_one")
    linked_ads = attached[attached["category"] == "ads_mp"]
    dated_ads = ads[ads["date_order"].isna()].assign(week=lambda rows: _week(rows["date"]))
    ad_cost = pd.concat([linked_ads[["week", "amount"]], dated_ads[["week", "amount"]]])
    ad_cost = ad_cost.groupby("week")["amount"].sum().rename("ads")

    # Keep weeks with ad spend even if they had no orders.
    weekly = weekly.join(ad_cost, how="outer").join(actual).join(services)
    if weekly.empty:
        return weekly.reset_index()
    for col in ("ordered", "cancelled_qty", "sold", "returned", "pending_qty", "delivered_pending",
                "transit_pending", "unestimated_qty", "revenue", "services", "ads", "cogs", "missing_cost"):
        weekly[col] = weekly[col].fillna(0)
    weekly["forecast"] = weekly["forecast"].where(weekly["pending_qty"] > 0, 0)
    if not forecast_available:
        weekly["forecast"] = float("nan")
    weekly["projected_revenue"] = (weekly["revenue"] + weekly["forecast"]).where(weekly["unestimated_qty"] == 0)
    weekly["result"] = weekly[["revenue", "services", "ads", "cogs"]].sum(axis=1).where(
        weekly["missing_cost"] == 0
    )
    denominator = weekly["projected_revenue"].where(weekly["projected_revenue"] > 0)
    weekly["drr"] = -100 * weekly["ads"] / denominator
    last_order_day = pd.Series(weekly.index + timedelta(days=6), index=weekly.index).clip(upper=date_to)
    weekly["is_open"] = (last_order_day > through - timedelta(days=MATURITY_DAYS)) | (weekly["pending_qty"] > 0)
    return weekly.sort_index(ascending=False).reset_index()
