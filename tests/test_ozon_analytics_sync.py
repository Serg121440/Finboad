from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core import db
from core.models import Cabinet, now_msk
from sync import ozon_analytics as sync
from sync.store import ozon_order_totals


@pytest.fixture
def shops(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'finboard.db'}")
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(db, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    db.init_db()
    with db.session() as s:
        cabinets = [Cabinet(marketplace="ozon", name=name, external_id=seller)
                    for seller, name in zip(sync.SELLERS, ("KMSsport", "Перфетто"))]
        s.add_all(cabinets)
        s.flush()
    yield [c.id for c in cabinets]
    engine.dispose()


def test_worker_claims_once_and_saves_both_cabinets(shops):
    token = sync.connect()
    end = now_msk().date() - timedelta(days=1)
    start = end - timedelta(days=1)
    assert sync.worker("x" * 43, {"action": "poll"}) == ({}, 401)
    assert sync.worker(token, {"action": "poll"}) == ({}, 200)
    sync.enqueue(start, end)
    job, status = sync.worker(token, {"action": "poll"})
    assert status == 200 and job["start"] == start.isoformat() and job["end"] == end.isoformat()
    sync.enqueue(start, end)
    assert sync.worker(token, {"action": "poll"}) == ({}, 200)
    data = {"action": "result", "job": job["job"], "amounts": {
        "181414": {start.isoformat(): "25.20", end.isoformat(): "0.00"},
        "230622": {start.isoformat(): "15.00", end.isoformat(): "7.55"},
    }}
    assert sync.worker(token, data) == ({}, 200)
    assert sync.worker(token, data) == ({}, 409)
    assert sync.connection().status == "done"
    assert ozon_order_totals(shops, start, end) == {
        shops[0]: (Decimal("25.20"), {"analytics"}), shops[1]: (Decimal("22.55"), {"analytics"}),
    }


def test_missing_cabinet_result_cannot_write_partial_amounts(shops):
    token = sync.connect()
    day = now_msk().date() - timedelta(days=1)
    sync.worker(token, {"action": "poll"})
    sync.enqueue(day, day)
    job, _ = sync.worker(token, {"action": "poll"})
    assert sync.worker(token, {"action": "result", "job": job["job"],
                               "amounts": {"181414": {day.isoformat(): "7.00"}}}) == ({}, 422)
    assert sync.connection().status == "error"
    assert ozon_order_totals(shops, day, day) == {}
    sync.connect()
    assert sync.worker(token, {"action": "poll"}) == ({}, 401)


def test_worker_progress_prevents_expiry_of_an_active_job(shops, monkeypatch):
    start = now_msk()
    monkeypatch.setattr(sync, "now_msk", lambda: start)
    token = sync.connect()
    day = start.date() - timedelta(days=1)
    sync.worker(token, {"action": "poll"})
    sync.enqueue(day, day)
    job, _ = sync.worker(token, {"action": "poll"})
    monkeypatch.setattr(sync, "now_msk", lambda: start + timedelta(minutes=4))
    assert sync.worker(token, {"action": "progress", "job": job["job"]}) == ({}, 200)
    monkeypatch.setattr(sync, "now_msk", lambda: start + timedelta(minutes=8))
    assert sync.connection().status == "running"
    monkeypatch.setattr(sync, "now_msk", lambda: start + timedelta(minutes=9))
    assert sync.connection().error == "expired"


def test_order_sync_keeps_buyer_price_separate_and_handles_missing_optional_reports(shops, monkeypatch):
    from pnl.data import load
    from sync import runner, store

    day = now_msk().date() - timedelta(days=1)

    class Seller:
        available = True

        def postings(self, a, b):
            return [{"posting_number": "p1", "status": "delivering", "in_process_at": f"{day}T08:00:00Z",
                     "products": [{"sku": "7", "price": "250", "quantity": 2}]}]

        def posting_reports(self, a, b):
            if not self.available:
                raise ValueError("unavailable")
            return ["Номер отправления;SKU;Количество;Код валюты покупателя;Оплачено покупателем\n"
                    "p1;7;2;RUB;100,01\n"]

        def ordered_units(self, a, b):
            if not self.available:
                raise ValueError("unavailable")
            return {day: 3}

    seller = Seller()
    monkeypatch.setattr(runner, "SellerClient", lambda *_: seller)
    monkeypatch.setattr(runner, "ensure_entity", lambda *_: None)
    monkeypatch.setattr(store, "unknown_skus", lambda *_: [])
    with db.session() as s:
        cab = s.get(Cabinet, shops[0])
    store.save_ozon_order_totals(cab.id, "analytics", {day: Decimal("310")})
    for available in [True, False]:
        seller.available = available
        runner.sync_ozon(cab, {"client_id": "test", "api_key": "test"}, day, day, ("orders",))
        assert ozon_order_totals(shops, day, day) == {cab.id: (Decimal("310"), {"analytics"})}
        assert store.ozon_order_units(cab.id, day, day) == {day: 3}
        assert store.ozon_order_units(shops[1], day, day) == {}
        orders = load(day, day, [cab.id]).orders
        assert len(orders) == 1
        assert orders.iloc[0]["amount"] == 500
        assert orders.iloc[0]["buyer_amount"] == pytest.approx(200.02)

    second = shops[1]
    row = dict(date=day, posting="p1", sku="7", source_key="p1:7", qty=2, buyer_amount=Decimal("10.50"))
    store.replace_ozon_orders(second, day, day, [row], {day: Decimal("10.50")})
    store.replace_ozon_orders(second, day, day, [dict(row, qty=3)])
    assert ozon_order_totals(shops, day, day) == {cab.id: (Decimal("310"), {"analytics"})}
    assert load(day, day, [second]).orders.iloc[0]["buyer_amount"] is None
