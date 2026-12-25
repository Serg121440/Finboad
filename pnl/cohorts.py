"""Ozon order cohorts. Actual money stays on the accrual date in the P&L."""

from datetime import date, timedelta

import pandas as pd

from pnl.categories import line_of
from pnl.engine import Data, cogs_lines, order_outcome

HISTORY_DAYS = 90
MATURITY_DAYS = 14
MIN_ORDER_SAMPLE = 10
MIN_COST_SAMPLE = 3
KEY = ["posting", "sku"]
LEVELS = ("sku", "category", "cabinet_id")
OZON_NEW_PRICES = date(2026, 12, 1)
SERVICE_GROUPS = {
    "commission": "commission", "stars": "commission", "acquiring": "acquiring",
    "logistics": "delivery", "logistics_return": "delivery", "partner_services": "delivery",
    "service_discount": "adjustment",
}
SERVICE_COLUMNS = ["commission", "acquiring", "delivery", "adjustment"]
FORECAST_COLUMNS = ["profit_forecast_revenue", "forecast_services", "forecast_cogs"]
BUYER_COLUMNS = ["buyer_amount", "cancelled_amount", "open_amount", "unestimated_amount"]


def _week(days: pd.Series) -> pd.Series:
    return pd.to_datetime(days).dt.to_period("W-SUN").dt.start_time.dt.date


def order_reconciliation(weeks: pd.DataFrame, ordered_amount: float | None) -> pd.DataFrame:
    """Walk from the independent control total to revenue, without allocating its residual to orders."""
    columns = ["Расчёт", "Изменение, ₽", "Сумма, ₽"]
    if weeks.empty or weeks["unpriced_qty"].sum() or not weeks["ordered"].sum():
        return pd.DataFrame(columns=columns)
    postings = weeks["buyer_amount"].sum()
    cancelled = weeks["cancelled_amount"].sum()
    pending = weeks["open_amount"].sum()
    refunds = weeks["refund_amount"].sum()
    booked = weeks["revenue"].sum()
    rows = []
    if ordered_amount is not None:
        rows.append(("Заказано на сумму", None, ordered_amount))
        rows.append(("Разница между отправлениями и суммой заказов", postings - ordered_amount, postings))
    else:
        rows.append(("По отчёту об отправлениях", None, postings))
    closed = postings - cancelled - pending
    rows.extend([
        ("Отмены и отказы без продажи", -cancelled, postings - cancelled),
        ("Пока без начислений", -pending, closed),
        ("Разница между ценой покупателя и начислением за продажу", booked - refunds - closed, booked - refunds),
        ("Возвраты", refunds, booked),
    ])
    future = weeks["forecast"].sum(min_count=1)
    if pd.notna(future) and weeks["pending_qty"].sum() > weeks["unestimated_qty"].sum():
        label = "Прогноз по части открытых заказов" if weeks["unestimated_qty"].sum() else "Прогноз по открытым заказам"
        rows.append((label, future, booked + future))
    return pd.DataFrame(rows, columns=columns)


def _forecast(orders, sales, through, history_from, assume_all_kept: bool):
    """Use a known order price in the new scheme, otherwise recent booked sales."""
    transit = orders["outcome"] == "transit"
    source = pd.Series("", index=orders.index)
    if assume_all_kept:
        chance = pd.Series(1.0, index=orders.index).where(transit)
        source.loc[transit] = "full"
    else:
        mature = orders[orders["known_order"] & orders["date"].between(history_from, through - timedelta(days=21))]
        chance = pd.Series(float("nan"), index=orders.index)
        for level in LEVELS:
            stats = mature.groupby(level)[["qty", "kept"]].sum()
            rates = (stats["kept"] / stats["qty"]).where(stats["qty"] >= MIN_ORDER_SAMPLE)
            rate = orders[level].map(rates)
            use = transit & chance.isna() & rate.notna()
            chance.loc[use] = rate[use]
            source.loc[use] = level

    price_from = through - timedelta(days=29)
    if through >= OZON_NEW_PRICES:
        price_from = max(price_from, OZON_NEW_PRICES)
    recent = sales[(sales["date"] >= price_from) & (sales["qty"] > 0) & (sales["amount"] > 0)]
    values = recent.groupby("sku")[["amount", "qty"]].sum()
    prices = values["amount"] / values["qty"]

    chance = chance.mask(orders["outcome"] == "delivered", 1.0)
    source.loc[orders["outcome"] == "delivered"] = "delivered"
    chance = chance.where(orders["date"] >= through - timedelta(days=45))
    expected_qty = orders["pending_qty"] * chance
    unit_price = orders["buyer_amount"] / orders["qty"]
    use_buyer = orders["new_scheme"] & unit_price.gt(0)
    price = unit_price.where(use_buyer, orders["sku"].map(prices))
    return expected_qty, expected_qty * price, use_buyer, price, source.where(chance.notna(), "")


def _service_plan(sample, open_orders):
    """Keep SKU unit rates. Scale pooled percentage fees to the pending item's own price."""
    plan = open_orders.copy()
    plan[SERVICE_COLUMNS] = float("nan")
    plan["service_source"] = ""
    for level in LEVELS:
        missing = plan["service_source"].eq("")
        if not missing.any():
            break
        keys = [level, "new_scheme"]
        stats = sample.groupby(keys)[["qty", "kept", "gross_sales", *SERVICE_COLUMNS]].sum()
        stats = stats[(stats["kept"] >= MIN_COST_SAMPLE) & (stats[SERVICE_COLUMNS].abs().sum(axis=1) > 0)]
        if stats.empty:
            continue
        rates = stats[SERVICE_COLUMNS].div(stats["kept"], axis=0)
        for service in ("delivery", "acquiring"):
            rates[service] = stats[service] / stats["qty"]
        if level != "sku":
            rates["base_price"] = stats["gross_sales"].where(stats["gross_sales"] > 0) / stats["qty"]
        candidates = plan.loc[missing, keys + ["unit_price"]].join(rates, on=keys)
        if level != "sku":
            # Delivery is per item. Commission, adjustments and acquiring depend on price.
            scale = candidates["unit_price"] / candidates["base_price"]
            for service in ("commission", "adjustment", "acquiring"):
                candidates[service] *= scale
        valid = candidates[SERVICE_COLUMNS].dropna()
        plan.loc[valid.index, SERVICE_COLUMNS] = valid
        plan.loc[valid.index, "service_source"] = level
    return plan


def _forecast_costs(d, orders, open_orders, matched, sales, articles, through, history_from):
    """Estimate the remaining cost of a line, net of its charges already booked."""
    paid = matched[matched["category"].isin(SERVICE_GROUPS)].copy()
    paid["group"] = paid["category"].map(SERVICE_GROUPS)
    booked = paid.groupby([*KEY, "group"])["amount"].sum().unstack()
    booked = booked.reindex(columns=SERVICE_COLUMNS, fill_value=0).fillna(0)

    sale_dates = sales[sales["sold"] > 0].groupby(KEY).agg(
        first=("date", "min"), last=("date", "max"), gross_sales=("amount", "sum"),
    )
    sample = orders.join(sale_dates, on=KEY).join(booked, on=KEY).dropna(subset=["first", "last"])
    sample = sample[
        (sample["sold"] >= sample["qty"])
        & (sample["date"] >= history_from)
        & (sample["first"] >= through - timedelta(days=29))
        & (sample["last"] <= through - timedelta(days=2))
    ]
    plan = _service_plan(sample, open_orders)
    charged = booked.reindex(pd.MultiIndex.from_frame(plan[KEY])).fillna(0)
    charged.index = plan.index
    # Delivery and payment can cost money even on orders that will not be kept.
    # Commission and its correction are estimated for the units expected to be kept.
    retained = plan["kept"] + plan["expected_qty"]
    target = plan[SERVICE_COLUMNS].mul(retained, axis=0)
    for service in ("delivery", "acquiring"):
        target[service] = plan[service] * plan["qty"]
    remaining = target - charged
    remaining[["commission", "acquiring", "delivery"]] = remaining[
        ["commission", "acquiring", "delivery"]
    ].clip(upper=0)
    adjustment = remaining["adjustment"]
    remaining["adjustment"] = adjustment.clip(lower=0).where(
        target["adjustment"] > 0, adjustment.clip(upper=0).where(target["adjustment"] < 0, 0)
    )

    units = plan[["cabinet_id", "sku", "expected_qty"]].reset_index(names="_order_row")
    units = units.merge(articles, on="sku", how="left", validate="many_to_one")
    units["article"] = units["article"].fillna("")
    units["date"] = through
    units["qty"] = units["expected_qty"]
    costed = cogs_lines(d, units).set_index("_order_row")
    cogs = costed["cogs"].where(costed["has_cost"] | costed["qty"].eq(0))
    services = remaining.sum(axis=1, min_count=len(SERVICE_COLUMNS))
    valid = plan["forecast"].notna() & services.notna() & cogs.notna()
    estimates = pd.DataFrame({
        "profit_forecast_revenue": plan["forecast"],
        "forecast_services": services,
        "forecast_cogs": cogs,
    }).where(valid, axis=0)
    estimates["service_source"] = plan["service_source"]
    estimates["cost_missing"] = cogs.isna() & plan["forecast"].notna()
    estimates["article"] = units.set_index("_order_row")["article"]
    return estimates.join(remaining.add_prefix("future_").where(valid, axis=0))


def cohort_report(d: Data, cabinet_id: int, date_from: date, date_to: date, through: date,
                  *, forecast_available: bool, history_from: date | None = None,
                  assume_all_kept: bool = False) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Weekly results and the exact open lines used to explain estimates for one cabinet."""
    orders = d.orders[d.orders["cabinet_id"] == cabinet_id].copy()
    orders = orders[(orders["qty"] > 0) & (orders["date"] <= through)]
    products = d.products[d.products["cabinet_id"] == cabinet_id]
    articles = products[["sku", "article"]]
    categories = products.reindex(columns=["sku", "category"]).set_index("sku")["category"]
    orders["category"] = orders["sku"].map(categories).replace("", None)
    orders["outcome"] = order_outcome(orders)
    orders["week"] = _week(orders["date"])
    orders["new_scheme"] = orders["date"] >= OZON_NEW_PRICES
    orders["known_order"] = orders["posting"].fillna("").ne("") & orders["sku"].fillna("").ne("")
    if "buyer_amount" not in orders:
        orders["buyer_amount"] = float("nan")
    orders["buyer_amount"] = orders["buyer_amount"].astype(float).where(orders["known_order"])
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
    # A cancelled posting with a sale and reversal is a return, not a second loss.
    orders["cancelled_qty"] = remaining - orders["pending_qty"]
    history_from = history_from or through - timedelta(days=HISTORY_DAYS)
    if forecast_available:
        expected_qty, forecast, use_buyer, price, buyout_source = _forecast(
            orders, finance[finance["category"] == "sale"], through, history_from, assume_all_kept,
        )
        orders["expected_qty"] = expected_qty.where(orders["known_order"])
        orders["unit_price"] = price
        orders["buyout_source"] = buyout_source
        orders["forecast"] = forecast.where(orders["known_order"])
        orders["priced_qty"] = orders["pending_qty"].where(use_buyer & orders["forecast"].notna(), 0)
    else:
        orders["expected_qty"] = orders["forecast"] = float("nan")
        orders["priced_qty"] = 0
    orders.loc[orders["pending_qty"] == 0, "forecast"] = 0.0
    orders["unestimated_qty"] = orders["pending_qty"].where(orders["forecast"].isna(), 0)

    chosen = orders[orders["date"].between(date_from, date_to)].copy()
    price = chosen["buyer_amount"] / chosen["qty"]
    chosen["cancelled_amount"] = price * chosen["cancelled_qty"]
    chosen["open_amount"] = price * chosen["pending_qty"]
    chosen["unestimated_amount"] = price * chosen["unestimated_qty"]
    chosen["unpriced_qty"] = chosen["qty"].where(price.isna(), 0)
    open_orders = chosen[chosen["pending_qty"] > 0]
    details = pd.DataFrame()
    chosen[FORECAST_COLUMNS] = 0.0
    chosen.loc[open_orders.index, FORECAST_COLUMNS] = float("nan")
    if forecast_available and not open_orders.empty:
        estimates = _forecast_costs(d, orders, open_orders, matched, sales, articles, through, history_from)
        chosen.loc[estimates.index, FORECAST_COLUMNS] = estimates[FORECAST_COLUMNS]
        details = open_orders[["sku", "pending_qty", "expected_qty", "buyout_source", "forecast"]].join(estimates)
    chosen["profit_unestimated_qty"] = chosen["pending_qty"].where(chosen["profit_forecast_revenue"].isna(), 0)
    weekly = chosen.groupby("week")[[
        "qty", "cancelled_qty", "sold", "returned", "pending_qty", "delivered_pending",
        "transit_pending", "unestimated_qty", "profit_unestimated_qty", "priced_qty", "unpriced_qty",
        *BUYER_COLUMNS,
    ]].sum().rename(columns={"qty": "ordered"})
    weekly = weekly.join(chosen.groupby("week")[["forecast", *FORECAST_COLUMNS]].sum(min_count=1))
    weekly["forecast"] = weekly["forecast"].mask(
        (weekly["pending_qty"] > 0) & (weekly["pending_qty"] == weekly["unestimated_qty"])
    )
    no_profit_estimate = (weekly["pending_qty"] > 0) & (weekly["pending_qty"] == weekly["profit_unestimated_qty"])
    weekly.loc[no_profit_estimate, FORECAST_COLUMNS] = float("nan")

    chosen_keys = chosen.loc[chosen["known_order"], KEY].drop_duplicates()
    revenue = sales.merge(chosen_keys, on=KEY)
    sold_items = revenue.merge(articles, on="sku", how="left", validate="many_to_one")
    sold_items["article"] = sold_items["article"].fillna("")
    sold_items = cogs_lines(d, sold_items)
    sold_items["refund_amount"] = sold_items["amount"].where(sold_items["category"] == "return", 0)
    sold_items["missing_cost"] = sold_items["qty"].abs().where(~sold_items["has_cost"], 0)
    actual = sold_items.groupby("week")[["amount", "refund_amount", "cogs", "missing_cost"]].sum().rename(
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
        return weekly.reset_index(), details
    for col in ("ordered", "cancelled_qty", "sold", "returned", "pending_qty", "delivered_pending",
                "transit_pending", "unestimated_qty", "profit_unestimated_qty", "revenue", "services",
                "ads", "cogs", "missing_cost", "priced_qty", "unpriced_qty", "refund_amount", *BUYER_COLUMNS):
        weekly[col] = weekly[col].fillna(0)
    weekly.loc[weekly["unpriced_qty"] > 0, BUYER_COLUMNS] = float("nan")
    weekly.loc[weekly["pending_qty"] == 0, ["forecast", *FORECAST_COLUMNS]] = 0.0
    if not forecast_available:
        weekly[["forecast", *FORECAST_COLUMNS]] = float("nan")
    weekly["projected_revenue"] = (weekly["revenue"] + weekly["forecast"]).where(weekly["unestimated_qty"] == 0)
    weekly["result"] = weekly[["revenue", "services", "ads", "cogs"]].sum(axis=1).where(
        weekly["missing_cost"] == 0
    )
    weekly["forecast_expenses"] = -weekly["forecast_services"] - weekly["forecast_cogs"]
    weekly["forecast_result"] = weekly["result"] + weekly["profit_forecast_revenue"] - weekly["forecast_expenses"]
    denominator = weekly["projected_revenue"].where(weekly["projected_revenue"] > 0)
    weekly["drr"] = -100 * weekly["ads"] / denominator
    last_order_day = pd.Series(weekly.index + timedelta(days=6), index=weekly.index).clip(upper=date_to)
    weekly["is_open"] = (last_order_day > through - timedelta(days=MATURITY_DAYS)) | (weekly["pending_qty"] > 0)
    return weekly.sort_index(ascending=False).reset_index(), details


def weekly_cohorts(*args, **kwargs) -> pd.DataFrame:
    """Weekly summary for callers that do not need the per-order breakdown."""
    return cohort_report(*args, **kwargs)[0]
