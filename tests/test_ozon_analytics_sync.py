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
