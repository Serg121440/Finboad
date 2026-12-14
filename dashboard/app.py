"""Finboard — Streamlit entry point.

Show pages according to project access and the signed-in account's permissions.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import streamlit as st

from core.db import DatabaseUnavailable, init_db, is_sqlite, project_scope
from core import config
from dashboard.common import logout, remember_login, require_access
from dashboard.theme import inject_css, theme_toggle_sidebar
from dashboard.views import (
    access as access_view, admin, ads, cabinets, cohorts, cogs, fixed, pnl_months, products, summary, team, tools,
    uploads,
)

STATIC = Path(__file__).parent / "static"
ICON = STATIC / "logo_icon.svg"

st.set_page_config(page_title="Finboard — финансы маркетплейсов", page_icon=ICON, layout="wide",
                   initial_sidebar_state="expanded")


@st.cache_resource
def _boot():
    """Once per server process: tables and the daily sync at SYNC_HOUR MSK."""
    init_db()
    from apscheduler.schedulers.background import BackgroundScheduler
    from sync.runner import sync_all
    sched = BackgroundScheduler(timezone=config.TIMEZONE)
    sched.add_job(sync_all, "cron", hour=config.SYNC_HOUR, minute=0, id="daily_sync",
                  max_instances=1, coalesce=True, misfire_grace_time=3600)
    sched.start()
    return sched


try:
    _boot()
except DatabaseUnavailable as e:
    st.error("База данных недоступна. Проверьте переменную DATABASE_URL в панели и что PostgreSQL запущен. "
             "Без SSL-параметров: база доступна только во внутренней сети.")
    st.caption(str(e)[:500])
    st.stop()

inject_css()
acc = require_access()
previous_access = st.session_state.get("access")
if previous_access and previous_access != acc:
    auth_keys = {"account_id", "account_version", "admin_token", "selected_project", "owner_ok", "set_owner_cookie",
                 "logged_out", "share_token", "share_project", "share_seen", "pending_invite"}
    for key in list(st.session_state):
        if key not in auth_keys:
            del st.session_state[key]
st.session_state["access"] = acc
remember_login()

st.logo(str(STATIC / "logo.svg"), size="large", icon_image=str(ICON))
with st.sidebar:
    st.text(acc.project_name)
    if acc.owner and is_sqlite():
        st.caption("⚠️ Локальная база SQLite (DATABASE_URL не задан)")
    if acc.account_id:
        st.caption(team.plan_label(acc.plan))
    if not acc.owner and not acc.account_id and not acc.env_admin:
        st.caption(f"Просмотр по ссылке{': ' + acc.label if acc.label else ''}")
    elif st.button("Выйти", key="logout"):
        logout()
        if acc.account_id or acc.env_admin or not config.OWNER_PASSWORD:
            st.rerun()
        st.info("Вы вышли. Обновите страницу, чтобы войти снова.")
        st.stop()
theme_toggle_sidebar()

page_by_path = {}


def _page(fn, **kw):
    """st.Page that other reports can open by its url_path (dashboard.nav.go)."""
    page_by_path[kw["url_path"]] = p = st.Page(fn, **kw)
    return p


pages = {}
if acc.project_active:
    pages["Отчёты"] = [
        _page(summary.render, title="Финансовый результат", icon=":material/monitoring:",
              url_path="summary", default=True),
        _page(pnl_months.render, title="ОПиУ по месяцам", icon=":material/table_chart:", url_path="pnl"),
        _page(products.render, title="Товары", icon=":material/inventory_2:", url_path="products"),
        _page(ads.render, title="Реклама", icon=":material/campaign:", url_path="ads"),
    ]
    pages["Доп. инструменты"] = [
        _page(cohorts.render, title="Выручка по неделям заказа", icon=":material/calendar_month:", url_path="cohorts"),
    ]
if acc.can_manage_settings:
    pages.setdefault("Данные", []).extend([
        _page(cogs.render, title="Себестоимость", icon=":material/sell:", url_path="cogs"),
        _page(fixed.render, title="Постоянные расходы", icon=":material/receipt_long:", url_path="fixed"),
        _page(cabinets.render, title="Кабинеты и налоги", icon=":material/storefront:", url_path="cabinets"),
    ])
    pages.setdefault("Доп. инструменты", []).insert(0,
        _page(tools.render, title="Инструменты", icon=":material/construction:", url_path="tools"),
    )
if acc.can_upload:
    pages.setdefault("Данные", []).append(
        _page(uploads.render, title="Загрузка отчётов", icon=":material/upload_file:", url_path="uploads"))
if acc.owner and acc.project_active:
    pages.setdefault("Данные", []).append(
        _page(access_view.render, title="Доступ по ссылке", icon=":material/share:", url_path="access"))
    pages.setdefault("Доступ", []).append(
        _page(team.render, title="Команда проекта", icon=":material/group:", url_path="team"))
if acc.account_id:
    pages.setdefault("Доступ", []).append(
        _page(team.projects, title="Мои проекты", icon=":material/folder_open:", url_path="projects",
              default=not acc.project_active))
if acc.platform_admin:
    pages["Администрирование"] = [
        _page(admin.render, title="Проекты и пользователи", icon=":material/manage_accounts:", url_path="admin"),
    ]

st.session_state["_pages"] = page_by_path
if not acc.project_active and not acc.env_admin:
    st.warning("Доступ к отчётам проекта истёк. Для продления обратитесь к администратору Finboard.")
elif acc.allowed_cabinets is not None:
    st.caption("Показатели и налоги рассчитаны по доступным кабинетам.")
with project_scope(acc.project_id, acc.allowed_cabinets):
    page = st.navigation(pages, position="sidebar", expanded=True)
    if acc.account_id and st.session_state.get("pending_invite"):
        team.accept_invitation()
    page.run()
