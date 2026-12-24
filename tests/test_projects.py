from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal
from threading import Event

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from streamlit.testing.v1 import AppTest

from core import accounts, config, db, project_access
from core.crypto import decrypt
from core.models import Cabinet, CostOfGoods, LegalEntity, ShareLink
from dashboard.common import _share_access, calc, hash_token
from pnl.data import load
from sync import runner, store

PASSWORD = "fresh-project-password"
DAY = date(2026, 11, 12)


@pytest.fixture
def projects_db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'finboard.sqlite3'}")
    monkeypatch.setattr(db, "engine", engine)
    monkeypatch.setattr(db, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    db.init_db()
    yield engine
    engine.dispose()


def _cabinet(name):
    with db.session() as s:
        cab = Cabinet(name=name, marketplace="ozon")
        s.add(cab)
        s.flush()
        return cab.id


def test_buyer_price_coverage_and_analytics_override_for_each_project(projects_db):
    owner = accounts.register("buyer.seller", PASSWORD, "Buyer's prices")
    other_day = DAY + timedelta(days=1)
    legacy_cabinet = _cabinet("Existing shop")
    store.save_ozon_order_totals(legacy_cabinet, "analytics", {DAY: Decimal("99.99")})
    with db.project_scope(owner.project_id):
        cabinet = _cabinet("Seller")
        assert legacy_cabinet == cabinet
        assert store.ozon_order_totals([cabinet], DAY, DAY) == {}
        store.save_ozon_order_totals(cabinet, "analytics", {DAY: Decimal(0)})
        assert store.ozon_order_totals([cabinet], DAY, other_day) == {}
        store.save_ozon_order_totals(cabinet, "postings", {DAY: Decimal("40"), other_day: Decimal("30.20")})
        assert store.ozon_order_totals([cabinet], DAY, other_day) == {
            cabinet: (Decimal("30.20"), {"analytics", "postings"}),
        }
        store.save_ozon_order_totals(cabinet, "postings", {}, period=(DAY, other_day))
        assert store.ozon_order_totals([cabinet], DAY, other_day) == {}
        assert store.ozon_order_totals([cabinet], DAY, DAY) == {cabinet: (Decimal(0), {"analytics"})}
    assert store.ozon_order_totals([legacy_cabinet], DAY, DAY) == {legacy_cabinet: (Decimal("99.99"), {"analytics"})}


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


def test_team_permissions_and_cache_are_scoped_to_the_current_grants(projects_db):
    owner = accounts.register("owner", PASSWORD, "Seller")
    email = "member@example.test"
    member = accounts.register(email, PASSWORD, "Colleague")
    with db.project_scope(owner.project_id):
        visible, private = _cabinet("Visible cabinet"), _cabinet("Private cabinet")
        with db.session() as s:
            entity = LegalEntity(name="Shared entity")
            s.add(entity)
            s.flush()
            for cid in (visible, private):
                s.get(Cabinet, cid).entity_id = entity.id
        for cid, value in [(visible, 500), (private, 900)]:
            store.replace_ledger_days(cid, DAY, DAY, [
                {"date": DAY, "sku": "100", "category": "sale", "amount": value, "qty": 1,
                 "source_key": "test-key"}], source="xlsx")
        assert load(DAY, DAY, [visible]).ledger["amount"].sum() == 1400
        calc(DAY, DAY, (visible,))

    with pytest.raises(PermissionError):
        project_access.invite(owner.project_id, member.project_id, None, upload=True, settings=True)
    with pytest.raises(ValueError):
        project_access.invite(owner.project_id, owner.project_id, [visible], upload=True, settings=True)
    invite_id, token = project_access.invite(owner.project_id, owner.project_id, [visible], upload=False, settings=False,
                                            display_name="Team Member")
    with pytest.raises(ValueError):
        project_access.update_invite(member.project_id, member.project_id, invite_id, None,
                                     upload=True, settings=True)
    project_access.update_invite(owner.project_id, owner.project_id, invite_id, [visible], upload=True, settings=False)
    assert project_access.for_account(member.project_id, owner.project_id) is None
    with pytest.raises(ValueError):
        project_access.accept_invite(token, owner.project_id)
    project_access.accept_invite(token, member.project_id)
    with pytest.raises(ValueError):
        project_access.accept_invite(token, member.project_id)
    grant = project_access.for_account(member.project_id, owner.project_id).membership
    assert grant.upload and not grant.settings
    assert grant.display_name == "Team Member"
    assert project_access.permitted_cabinets(grant) == [visible]
    with db.project_scope(owner.project_id, (visible,)):
        assert load(DAY, DAY, [visible, private]).ledger["amount"].tolist() == [500]
        assert load(DAY, DAY, [private]).ledger.empty
        assert calc(DAY, DAY, (visible,)).cabinets["name"].tolist() == ["Visible cabinet"]

    project_access.update_member(owner.project_id, owner.project_id, member.project_id, None,
                                 upload=False, settings=True)
    grant = project_access.for_account(member.project_id, owner.project_id).membership
    assert not grant.upload and grant.settings and project_access.permitted_cabinets(grant) is None
    project_access.revoke(owner.project_id, owner.project_id, member.project_id)
    assert project_access.for_account(member.project_id, owner.project_id) is None


def test_cabinet_reuse_does_not_inherit_grants(projects_db):
    owner = accounts.register("owner", PASSWORD, "Seller")
    email = "member@example.test"
    member = accounts.register(email, PASSWORD, "Colleague")
    with db.project_scope(owner.project_id):
        cid = _cabinet("Old cabinet")
    _, token = project_access.invite(owner.project_id, owner.project_id, [cid], upload=False, settings=False)
    project_access.accept_invite(token, member.project_id)
    grant = project_access.for_account(member.project_id, owner.project_id).membership
    with db.project_scope(owner.project_id), db.session() as s:
        s.delete(s.get(Cabinet, cid))
        s.flush()
        s.add(Cabinet(id=cid, name="New cabinet", marketplace="ozon", created_at=DAY))
    assert project_access.permitted_cabinets(grant) == []


def test_admin_can_block_and_restore_an_account_without_reviving_old_sessions(projects_db, monkeypatch):
    admin = accounts.register("admin", PASSWORD, "Admin")
    seller = accounts.register("seller", PASSWORD, "Seller")
    monkeypatch.setattr(config, "PLATFORM_ADMIN_ACCOUNT_ID", admin.project_id)
    with pytest.raises(PermissionError):
        project_access.registry(seller.project_id)
    with pytest.raises(PermissionError):
        project_access.set_blocked(seller.project_id, admin.project_id, True)
    assert {a.login for a, _ in project_access.registry(admin.project_id)} == {"admin", "seller"}
    project_access.set_blocked(admin.project_id, seller.project_id, True)
    assert accounts.authenticate("seller", PASSWORD) is None
    assert accounts.identity(seller.project_id) is None
    project_access.set_blocked(admin.project_id, seller.project_id, False)
    restored = accounts.authenticate("seller", PASSWORD)
    assert restored.project_id == seller.project_id
    assert restored.login_version > seller.login_version


def test_trial_and_paid_access_apply_to_owners_members_links_and_sync(projects_db, monkeypatch):
    monkeypatch.setattr(project_access, "now_msk", lambda: datetime(2026, 11, 12))
    monkeypatch.setattr(accounts, "now_msk", project_access.now_msk)
    admin = accounts.register("admin", PASSWORD, "Admin")
    monkeypatch.setattr(config, "PLATFORM_ADMIN_ACCOUNT_ID", admin.project_id)
    monkeypatch.setattr(config, "TRIAL_DAYS", 7)
    owner = accounts.register("owner", PASSWORD, "Seller")
    email = "member@example.test"
    member = accounts.register(email, PASSWORD, "Colleague")
    assert project_access.project(owner.project_id).plan == project_access.Plan("trial", date(2026, 11, 18))
    _, token = project_access.invite(owner.project_id, owner.project_id, None, upload=False, settings=False)
    project_access.accept_invite(token, member.project_id)
    with db.project_scope(owner.project_id), db.session() as s:
        s.add(ShareLink(token_hash=hash_token("paid-project-link")))
    with pytest.raises(PermissionError):
        project_access.set_paid_until(member.project_id, owner.project_id, DAY)
    project_access.set_paid_until(admin.project_id, owner.project_id, DAY)
    assert project_access.for_account(member.project_id, owner.project_id).plan.active
    assert _share_access("paid-project-link", owner.project_id)
    assert owner.project_id in project_access.active_projects()
    monkeypatch.setattr(project_access, "now_msk", lambda: datetime(2026, 11, 13))
    assert not project_access.for_account(owner.project_id, owner.project_id).plan.active
    assert not project_access.for_account(member.project_id, owner.project_id).plan.active
    assert _share_access("paid-project-link", owner.project_id) is None
    assert owner.project_id not in project_access.active_projects()
    assert accounts.authenticate("owner", PASSWORD) == owner
    project_access.set_paid_until(admin.project_id, owner.project_id, None)
    assert project_access.project(owner.project_id).plan.active


def test_existing_registry_migrates_without_requiring_new_logins(projects_db):
    owner = accounts.register("owner", PASSWORD, "Seller")
    with projects_db.begin() as conn:
        for col in ("created_at", "blocked_at", "login_version"):
            conn.exec_driver_sql(f"ALTER TABLE fb_account DROP COLUMN {col}")
    db.init_db()
    assert accounts.authenticate("owner", PASSWORD) == owner
    assert project_access.project(owner.project_id).plan == project_access.Plan()


def test_environment_admin_signs_in_without_a_registered_account(projects_db, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_LOGIN", "store-admin")
    monkeypatch.setattr(config, "ADMIN_PASSWORD", "long-test-admin-password")
    monkeypatch.setattr(config, "OWNER_PASSWORD", "legacy-owner")
    assert accounts.authenticate_admin("store-admin", "legacy-owner") is None
    monkeypatch.setattr(config, "OWNER_PASSWORD", "")
    view = AppTest.from_string("""
import streamlit as st
from dashboard.common import require_access
acc = require_access()
st.write(acc.admin_actor)
assert acc.platform_admin and not acc.owner and not acc.can_upload and not acc.project_active
""").run()
    view.text_input[0].set_value("store-admin")
    view.text_input[1].set_value("long-test-admin-password")
    view.button[0].click().run()
    assert not view.exception
    assert view.markdown[0].value == accounts.ENV_ADMIN
    assert project_access.registry(accounts.ENV_ADMIN) == []
    monkeypatch.setattr(config, "ADMIN_PASSWORD", "rotated-test-admin-password")
    view.run()
    assert any(field.label == "Логин" for field in view.text_input)


def test_invitation_links_share_five_places(projects_db, monkeypatch):
    today = datetime(2026, 11, 12)
    monkeypatch.setattr(project_access, "now_msk", lambda: today)
    project = db.LEGACY_PROJECT

    def invite():
        return project_access.invite(project, None, None, upload=False, settings=False)

    links = [invite() for _ in range(project_access.TEAM_LIMIT)]
    with pytest.raises(ValueError, match="до пяти"):
        invite()
    member = accounts.register("member0", PASSWORD, "Colleague")
    assert project_access.accept_invite(links[0][1], member.project_id) == project
    with pytest.raises(ValueError, match="до пяти"):
        invite()
    with pytest.raises(ValueError, match="уже в команде"):
        project_access.accept_invite(links[1][1], member.project_id)
    project_access.revoke_invite(project, None, links[1][0])
    with pytest.raises(ValueError, match="отозвано"):
        project_access.accept_invite(links[1][1], member.project_id)
    _, last_token = invite()
    assert len(project_access.team(project, None)) == 5
    monkeypatch.setattr(project_access, "now_msk",
                        lambda: today + timedelta(days=project_access.INVITATION_DAYS))
    with pytest.raises(ValueError, match="истекло"):
        project_access.accept_invite(last_token, member.project_id)
    invite()
    assert len(project_access.team(project, None)) == 2


def test_concurrent_invitations_cannot_take_the_same_last_place(projects_db):
    def invite(i):
        try:
            project_access.invite(db.LEGACY_PROJECT, None, None, upload=False, settings=False,
                                  display_name=f"Member {i}")
        except ValueError as exc:
            assert "до пяти" in str(exc)
            return False
        return True

    for i in range(4):
        assert invite(i)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(invite, (4, 5))) == 1
    assert len(project_access.team(db.LEGACY_PROJECT, None)) == 5


def test_link_invite_from_registration_to_the_allowed_project(projects_db, monkeypatch):
    monkeypatch.setattr(config, "OWNER_PASSWORD", "")
    owner = accounts.register("owner", PASSWORD, "Seller")
    with db.project_scope(owner.project_id):
        granted = _cabinet("Granted")
        _cabinet("Private")
    owner_view = AppTest.from_string(f"""
import streamlit as st
from core import db
from dashboard.common import Access
from dashboard.views import team
project = {owner.project_id!r}
st.session_state["access"] = Access(owner=True, project_id=project, account_id=project)
with db.project_scope(project):
    team.render()
""").run()
    owner_view.multiselect(key="invite_ids").set_value([granted])
    owner_view.selectbox(key="invite_role_False").set_value((True, False))
    next(button for button in owner_view.button if button.label == "Создать ссылку").click().run()
    assert not owner_view.exception
    _, token = owner_view.session_state["team_invite_link"]
    assert owner_view.code[0].value.endswith(f"?invite={token}")

    view = AppTest.from_file("../dashboard/app.py")
    view.query_params["invite"] = token
    view.run()
    view.text_input(key="new_account_login").set_value("colleague")
    view.text_input(key="new_account_password").set_value(PASSWORD)
    next(field for field in view.text_input if field.label == "Повторите пароль").set_value(PASSWORD)
    next(button for button in view.button if button.label == "Зарегистрироваться").click().run()
    assert not view.exception
    view.button(key="accept_team_invite").click().run()
    assert not view.exception
    member_access = view.session_state["access"]
    assert member_access.project_id == owner.project_id and member_access.cabinet_ids == [granted]
    assert member_access.can_upload and not member_access.can_manage_settings
    assert "invite" not in view.query_params
