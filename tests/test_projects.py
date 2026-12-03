from datetime import date
from threading import Event

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from streamlit.testing.v1 import AppTest

from core import accounts, db
from core.crypto import decrypt
from core.models import Cabinet, CostOfGoods, ShareLink
from dashboard.common import _share_access, calc, hash_token
from sync import runner, store

PASSWORD = "fresh-project-password"
DAY = date(2026, 11, 12)


@pytest.fixture
def projects_db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'finboard.sqlite3'}")
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(db, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    db.init_db()
    yield
    engine.dispose()


def _cabinet(name):
    with db.session() as s:
        cab = Cabinet(name=name, marketplace="ozon")
        s.add(cab)
        s.flush()
        return cab.id


def test_registration_creates_a_clean_workspace(projects_db):
    _cabinet("Existing shop")
    a = accounts.register(" Seller.A ", PASSWORD, "Project A")
    b = accounts.register("seller.b", PASSWORD, "Project B")
    assert accounts.authenticate("SELLER.A", PASSWORD) == a
    assert accounts.authenticate("seller.b", "wrong-password") is None
    with pytest.raises(accounts.DuplicateLogin):
        accounts.register("seller.a", PASSWORD, "Repeated account")
    assert set(accounts.registered_projects()) == {a.project_id, b.project_id}
    with db.project_scope(a.project_id), db.session() as s:
        assert not list(s.scalars(select(Cabinet)))
    assert db.current_project() == db.LEGACY_PROJECT


def test_reports_cache_and_file_imports_are_project_scoped_with_matching_ids(projects_db):
    a = accounts.register("seller.a", PASSWORD, "Project A")
    b = accounts.register("seller.b", PASSWORD, "Project B")
    for owner, amount, unit_cost in [(a, 500, 101), (b, 900, 301)]:
        with db.project_scope(owner.project_id):
            cid = _cabinet(owner.name)
            assert cid == 1
            store.upsert_products(cid, [{"sku": "100", "offer_id": "same-article", "name": owner.name}])
            with db.session() as s:
                s.add(CostOfGoods(article="same-article", valid_from=DAY, cost=unit_cost))
            store.replace_ledger_days(cid, DAY, DAY, [
                {"date": DAY, "sku": "100", "category": "sale", "amount": amount, "qty": 1,
                 "source_key": "same-key"}], source="xlsx")
            # Identical dates, cabinet IDs and versions must hit different cache entries.
            report = calc(DAY, DAY, (1,))
            assert report.cabinets["name"].tolist() == [owner.name]
            assert report.products["name"].tolist() == [owner.name]
            assert report.facts["revenue"].sum() == amount
            assert report.facts["cogs"].sum() == -unit_cost
    with db.project_scope(a.project_id):
        assert calc(DAY, DAY, (1,)).facts["revenue"].sum() == 500


def test_share_and_background_job_use_the_issuing_project(projects_db, monkeypatch):
    a = accounts.register("seller.a", PASSWORD, "Project A")
    b = accounts.register("seller.b", PASSWORD, "Project B")
    with db.project_scope(a.project_id):
        cid = _cabinet("A")
        with db.session() as s:
            s.add(ShareLink(token_hash=hash_token("test-link"), cabinet_ids="[1]"))
    with db.project_scope(b.project_id):
        assert _cabinet("B") == cid
    assert _share_access("test-link", db.LEGACY_PROJECT) is None
    assert _share_access("test-link", b.project_id) is None
    link = _share_access("test-link", a.project_id)
    assert link.project_id == a.project_id and not link.owner and link.cabinet_ids == [cid]

    completed = Event()
    synced = []

    def fake_sync(cabinet_id, *_args):
        with db.session() as s:
            synced.append(s.get(Cabinet, cabinet_id).name)
        completed.set()

    monkeypatch.setattr(runner, "sync_cabinet", fake_sync)
    with db.project_scope(a.project_id):
        assert runner.start_background(cid)
    assert completed.wait(5)
    assert synced == ["A"]


def test_api_connection_creates_a_cabinet_in_the_signed_in_project(projects_db, monkeypatch):
    a = accounts.register("seller.a", PASSWORD, "Project A")
    b = accounts.register("seller.b", PASSWORD, "Project B")
    scheduled = []
    monkeypatch.setattr(runner, "check_keys", lambda *_: {"Finance test": "ok"})
    monkeypatch.setattr(runner, "start_background", lambda cid: scheduled.append((db.current_project(), cid)))
    view = AppTest.from_string(f"""
from core.db import project_scope
from dashboard.views.cabinets import _new_cabinet_form
with project_scope({a.project_id!r}):
    _new_cabinet_form({{}}, expanded=True)
""").run()
    view.text_input(key="new_name").set_value("API shop A")
    view.text_input(key="new_cid").set_value("49341")
    view.text_input(key="new_key").set_value("fixture-key")
    view.button[0].click().run()
    assert not view.exception
    with db.project_scope(a.project_id), db.session() as s:
        cabinet = s.scalars(select(Cabinet)).one()
        assert cabinet.name == "API shop A"
        assert decrypt(cabinet.secrets)["api_key"] == "fixture-key"
        assert scheduled == [(a.project_id, cabinet.id)]
    with db.project_scope(b.project_id), db.session() as s:
        assert not list(s.scalars(select(Cabinet)))
