from datetime import date

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from streamlit.testing.v1 import AppTest

from core import db
from core.models import Cabinet, CommissionTariff, SyncRun, now_msk
from pnl.tariffs import ozon_rates, wb_rates
from sync import runner, store


def test_ozon_rates_keep_the_card_and_scheme():
    rows = ozon_rates([{"offer_id": "0012", "commissions": {"sales_percent_fbo": "52",
                        "sales_percent_fbs": 51.5, "sales_percent_rfbs": "NaN", "sales_percent_fbp": ""}}])
    assert rows == [{"target": "0012", "scheme": "FBO", "percent": 52},
                    {"target": "0012", "scheme": "FBS", "percent": 51.5}]


def test_wb_rates_distinguish_fbw_from_dbs_and_skip_ambiguous_names():
    rows = wb_rates([
        {"subjectID": 1, "subjectName": "Гири", "paidStorageKgvp": 20, "kgvpMarketplace": 24, "kgvpSupplier": 17},
        {"subjectID": 2, "subjectName": "Комплекты", "paidStorageKgvp": 14},
        {"subjectID": 3, "subjectName": " комплекты ", "paidStorageKgvp": 19},
    ])
    assert {(r["target"], r["scheme"]): r["percent"] for r in rows} == {
        ("гири", "FBW"): 20, ("гири", "FBS"): 24, ("гири", "DBS/DBW"): 17,
    }


def test_wb_tariff_refresh_keeps_last_snapshot_after_a_failed_load(monkeypatch):
    class FakeWb:
        report = []

        def __init__(self, _token):
            pass

        def commission_tariffs(self):
            return self.report

    engine = create_engine("sqlite://")
    db.Base.metadata.create_all(engine)
    monkeypatch.setattr(db, "SessionLocal", sessionmaker(bind=engine, expire_on_commit=False))
    monkeypatch.setattr(runner, "WbClient", FakeWb)
    with db.session() as s:
        cab = Cabinet(name="Тест", marketplace="wb")
        s.add(cab)

    def sync():
        day = date(2026, 12, 1)
        return runner.sync_wb(cab, {"token": ""}, day, day, ("tariffs",))

    FakeWb.report = [{"subjectID": 1, "subjectName": "Гири", "paidStorageKgvp": 20, "kgvpMarketplace": 24}]
    assert sync() == {"tariffs": 2}
    FakeWb.report = [{"subjectID": 1, "subjectName": "Гири", "paidStorageKgvp": 21}]
    assert sync() == {"tariffs": 1}
    FakeWb.report = []
    assert sync() == {}
    with db.session() as s:
        rate = s.scalars(select(CommissionTariff)).one()
        assert (rate.scheme, rate.percent) == ("FBW", 21)
        assert s.scalars(select(SyncRun.status).order_by(SyncRun.id)).all() == ["ok", "ok", "error"]


def test_price_controls_read_wb_tariffs_with_numpy_cabinet_id(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    db.Base.metadata.create_all(engine)
    monkeypatch.setattr(db, "SessionLocal", sessionmaker(bind=engine))
    with db.session() as s:
        s.add(Cabinet(id=1, name="Тест", marketplace="wb"))
    rates = wb_rates([{"subjectID": 1, "subjectName": "Гири", "paidStorageKgvp": 20, "kgvpMarketplace": 24}])
    store.replace_commission_tariffs(1, rates, now_msk())
    view = AppTest.from_string("""
import numpy as np
import streamlit as st
from types import SimpleNamespace
from core.db import LEGACY_PROJECT, project_scope
from dashboard.views.pricing import _commission_inputs
row = SimpleNamespace(cabinet_id=np.int64(1), marketplace="wb", revenue=1000, commission=-170, acquiring=-20)
with project_scope(LEGACY_PROJECT):
    commission, acquiring = _commission_inputs(row, "Гири", "test")
st.text(f"{commission:.2f} + {acquiring:.2f}")
""").run()
    assert not view.exception
    assert view.text[0].value == "0.15 + 0.02"
    view.radio[0].set_value("По тарифу площадки").run()
    assert not view.exception
    assert view.text[0].value == "0.20 + 0.02"
    view.selectbox[0].set_value("FBS").run()
    assert not view.exception
    assert view.text[0].value == "0.24 + 0.02"
