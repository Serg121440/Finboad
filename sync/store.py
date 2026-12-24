"""Idempotent writes: a re-sync of the same period replaces rows instead of duplicating them."""

from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import and_, delete, select

from core.db import session
from core.models import (
    AdCampaign, AdSpend, CommissionTariff, LedgerEntry, OrderLine, OzonDailyOrderTotal, OzonDailyOrderUnits,
    Product, SyncCursor,
)

CHUNK = 2000


def _insert(model, cabinet_id: int, rows: list[dict]) -> int:
    seen, objs = set(), []
    for r in rows:
        if r["source_key"] in seen:
            continue
        seen.add(r["source_key"])
        objs.append(dict(r, cabinet_id=cabinet_id))
    with session() as s:
        for i in range(0, len(objs), CHUNK):
            s.bulk_insert_mappings(model, objs[i:i + CHUNK])
    return len(objs)


def replace_ledger_days(cabinet_id: int, date_from: date, date_to: date, rows: list[dict],
                        source: str = "api") -> int:
    """Replace every ledger row of the cabinet in the window, whatever its source:
    API and an uploaded report for the same days must not add up."""
    with session() as s:
        s.execute(delete(LedgerEntry).where(and_(
            LedgerEntry.cabinet_id == cabinet_id,
            LedgerEntry.date >= date_from, LedgerEntry.date <= date_to)))
    return _insert(LedgerEntry, cabinet_id, [dict(r, source=source) for r in rows])


def replace_ledger_keys(cabinet_id: int, key_prefixes: list[str], rows: list[dict],
                        source: str = "api") -> int:
    """Replace rows of whole reports (WB): keys start with '<reportId>:'."""
    with session() as s:
        for p in key_prefixes:
            s.execute(delete(LedgerEntry).where(and_(
                LedgerEntry.cabinet_id == cabinet_id, LedgerEntry.source_key.like(f"{p}%"))))
    return _insert(LedgerEntry, cabinet_id, [dict(r, source=source) for r in rows])


WB_DAILY = "d"  # key prefix of rows from WB daily reports


def replace_wb_daily(cabinet_id: int, weekly_to: date | None, date_from: date, date_to: date,
                     rows: list[dict]) -> int:
    """WB daily report rows fill the days after the last weekly report. Daily rows of days a weekly
    report now covers, and of the reloaded window, are dropped so nothing counts twice."""
    with session() as s:
        daily = and_(LedgerEntry.cabinet_id == cabinet_id, LedgerEntry.source_key.like(f"{WB_DAILY}%"))
        s.execute(delete(LedgerEntry).where(daily, LedgerEntry.date >= date_from, LedgerEntry.date <= date_to))
        if weekly_to:
            s.execute(delete(LedgerEntry).where(daily, LedgerEntry.date <= weekly_to))
    keep = [r for r in rows if not weekly_to or r["date"] > weekly_to]
    return _insert(LedgerEntry, cabinet_id, [dict(r, source="api") for r in keep])


def replace_orders(cabinet_id: int, date_from: date, date_to: date, rows: list[dict]) -> int:
    with session() as s:
        s.execute(delete(OrderLine).where(and_(
            OrderLine.cabinet_id == cabinet_id, OrderLine.date >= date_from, OrderLine.date <= date_to)))
    return _insert(OrderLine, cabinet_id, rows)


def replace_ozon_orders(cabinet_id: int, start: date, end: date, rows: list[dict],
                        totals: dict[date, Decimal] | None = None, units: dict[date, int] | None = None) -> int:
    """Commit a consistent snapshot. A failed optional report must not erase known prices."""
    with session() as s:
        window = (OrderLine.cabinet_id == cabinet_id, OrderLine.date.between(start, end))
        if totals is None:
            previous = {(r.date, r.posting, r.sku, r.qty): r.buyer_amount for r in s.execute(
                select(OrderLine.date, OrderLine.posting, OrderLine.sku, OrderLine.qty,
                       OrderLine.buyer_amount).where(*window)
            )}
            changed = set()
            for row in rows:
                key = row["date"], row["posting"], row["sku"], row["qty"]
                if key not in previous:
                    changed.add(row["date"])
                row["buyer_amount"] = previous.pop(key, None)
            changed.update(key[0] for key in previous)
            if changed:
                # An earlier postings total no longer covers exactly these lines.
                model = OzonDailyOrderTotal
                s.execute(delete(model).where(model.cabinet_id == cabinet_id, model.source == "postings",
                                              model.date.in_(changed)))
        s.execute(delete(OrderLine).where(*window))
        for i in range(0, len(rows), CHUNK):
            s.bulk_insert_mappings(OrderLine, [dict(r, cabinet_id=cabinet_id) for r in rows[i:i + CHUNK]])
        if totals is not None:
            model = OzonDailyOrderTotal
            s.execute(delete(model).where(model.cabinet_id == cabinet_id, model.source == "postings",
                                          model.date.between(start, end)))
            upsert_ozon_order_totals(s, cabinet_id, "postings", totals)
        if units is not None:
            model = OzonDailyOrderUnits
            s.execute(delete(model).where(model.cabinet_id == cabinet_id, model.date.between(start, end)))
            s.add_all([model(cabinet_id=cabinet_id, date=day, qty=qty) for day, qty in units.items()])
    return len(rows)


def ozon_order_units(cabinet_id: int, start: date, end: date) -> dict[date, int]:
    model = OzonDailyOrderUnits
    with session() as s:
        return dict(s.execute(select(model.date, model.qty).where(
            model.cabinet_id == cabinet_id, model.date.between(start, end),
        )).all())


def upsert_ozon_order_totals(s, cabinet_id: int, source: str, amounts: dict[date, Decimal]) -> None:
    if not amounts:
        return
    model = OzonDailyOrderTotal
    if s.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert

    statement = insert(model).values([
        {"cabinet_id": cabinet_id, "date": day, "source": source, "amount": amount}
        for day, amount in amounts.items()
    ])
    s.execute(statement.on_conflict_do_update(
        index_elements=[model.cabinet_id, model.date, model.source],
        set_={"amount": statement.excluded.amount},
    ))


def save_ozon_order_totals(cabinet_id: int, source: str, amounts: dict[date, Decimal], *,
                           period: tuple[date, date] | None = None) -> None:
    """Replace a report window or upsert selected analytics days in one transaction."""
    model = OzonDailyOrderTotal
    with session() as s:
        upsert_ozon_order_totals(s, cabinet_id, source, amounts)
        if period:
            s.execute(delete(model).where(
                model.cabinet_id == cabinet_id, model.source == source,
                model.date.between(*period), model.date.not_in(amounts),
            ))


def ozon_order_totals(cabinet_ids: list[int], start: date, end: date) -> dict[int, tuple[Decimal, set[str]]]:
    """Prefer the cabinet's analytics export for each day, including explicit zeroes."""
    model = OzonDailyOrderTotal
    with session() as s:
        rows = s.execute(select(model.cabinet_id, model.date, model.source, model.amount).where(
            model.cabinet_id.in_(cabinet_ids), model.date.between(start, end),
        )).all()
    daily = {(cabinet, day): (source, amount) for cabinet, day, source, amount in rows if source == "postings"}
    daily.update({(cabinet, day): (source, amount) for cabinet, day, source, amount in rows if source == "analytics"})
    totals = {}
    for cabinet in cabinet_ids:
        days = [daily.get((cabinet, start + timedelta(days=i))) for i in range((end - start).days + 1)]
        if days and all(day is not None for day in days):
            totals[cabinet] = (sum(amount for _, amount in days), {source for source, _ in days})
    return totals


def replace_ads(cabinet_id: int, date_from: date, date_to: date, rows: list[dict],
                kinds: tuple[str, ...]) -> int:
    with session() as s:
        s.execute(delete(AdSpend).where(and_(
            AdSpend.cabinet_id == cabinet_id, AdSpend.kind.in_(kinds),
            AdSpend.date >= date_from, AdSpend.date <= date_to)))
    return _insert(AdSpend, cabinet_id, rows)


def upsert_products(cabinet_id: int, products: list[dict]) -> int:
    with session() as s:
        existing = {p.sku: p for p in s.scalars(select(Product).where(Product.cabinet_id == cabinet_id))}
        for p in products:
            obj = existing.get(p["sku"])
            if obj is None:
                obj = Product(cabinet_id=cabinet_id, sku=p["sku"])
                s.add(obj)
                existing[p["sku"]] = obj
            obj.article = p.get("offer_id") or obj.article or ""
            obj.name = p.get("name") or obj.name or ""
            obj.category = p.get("category") or obj.category or ""
            if p.get("card_cost") is not None:
                obj.card_cost = p["card_cost"] or None
    return len(products)


def replace_commission_tariffs(cabinet_id: int, rates: list[dict], fetched_at: datetime) -> int:
    """Replace the latest successful cabinet snapshot in one transaction."""
    if not rates:
        raise ValueError("Площадка не вернула ставки комиссии")
    unique = {}
    for row in rates:
        key = row["target"], row["scheme"]
        if key in unique and unique[key] != row:
            raise ValueError("Площадка вернула разные ставки для одного товара и схемы")
        unique[key] = row
    with session() as s:
        s.execute(delete(CommissionTariff).where(CommissionTariff.cabinet_id == cabinet_id))
        rows = [dict(row, cabinet_id=cabinet_id, fetched_at=fetched_at) for row in unique.values()]
        for i in range(0, len(rows), CHUNK):
            s.bulk_insert_mappings(CommissionTariff, rows[i:i + CHUNK])
    return len(rows)


def unknown_skus(cabinet_id: int) -> list[str]:
    """SKUs with accruals or orders but no product card."""
    with session() as s:
        known = set(s.scalars(select(Product.sku).where(Product.cabinet_id == cabinet_id)))
        used = set(s.scalars(select(LedgerEntry.sku).where(LedgerEntry.cabinet_id == cabinet_id,
                                                           LedgerEntry.sku.is_not(None)).distinct()))
        used |= set(s.scalars(select(OrderLine.sku).where(OrderLine.cabinet_id == cabinet_id).distinct()))
    return sorted(used - known - {""})


def posting_of(cabinet_id: int, sku: str) -> str | None:
    """Any posting number with this SKU: an order first, else an accrual (sale first)."""
    with session() as s:
        p = s.scalars(select(OrderLine.posting).where(OrderLine.cabinet_id == cabinet_id, OrderLine.sku == sku,
                                                      OrderLine.posting != "").limit(1)).first()
        if not p:
            p = s.scalars(select(LedgerEntry.posting).where(
                LedgerEntry.cabinet_id == cabinet_id, LedgerEntry.sku == sku, LedgerEntry.posting != "")
                .order_by(LedgerEntry.category.in_(["sale", "return"]).desc()).limit(1)).first()
    return p


def upsert_campaigns(cabinet_id: int, campaigns: dict[str, dict]) -> None:
    with session() as s:
        existing = {c.campaign_id: c for c in s.scalars(
            select(AdCampaign).where(AdCampaign.cabinet_id == cabinet_id))}
        for cid, c in campaigns.items():
            obj = existing.get(cid) or AdCampaign(cabinet_id=cabinet_id, campaign_id=cid)
            obj.name = (c.get("title") or c.get("name") or "")[:300]
            obj.type = str(c.get("advObjectType") or c.get("type") or "")
            obj.state = str(c.get("state") or c.get("status") or "")
            s.merge(obj)


def get_cursor(cabinet_id: int, stream: str) -> str:
    with session() as s:
        c = s.get(SyncCursor, (cabinet_id, stream))
        return c.value if c else ""


def set_cursor(cabinet_id: int, stream: str, value: str) -> None:
    with session() as s:
        s.merge(SyncCursor(cabinet_id=cabinet_id, stream=stream, value=value))
