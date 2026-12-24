"""Start an import from Ozon Analytics without uploading a file."""

import json

import streamlit as st

from core.db import LEGACY_PROJECT
from core.models import now_msk
from dashboard.common import access, project_bound
from sync import ozon_analytics as sync


@st.fragment(run_every=5)
@project_bound
def render(start, end):
    account = access()
    if not account.owner or not account.project_active or account.project_id != LEGACY_PROJECT:
        return

    row = sync.connection()
    if row and row.status == "done" and st.session_state.get("ozon_analytics_displayed") != row.job_id:
        st.session_state["ozon_analytics_displayed"] = row.job_id
        st.rerun(scope="app")
    online = bool(row and row.last_seen_at and now_msk() - row.last_seen_at <= sync.HEARTBEAT)
    busy = bool(row and row.status in sync.ACTIVE)
    action, settings = st.columns([3, 2], vertical_alignment="center")
    if action.button("Обновить из аналитики Ozon", icon=":material/sync:", disabled=not online or busy,
                     help="Обновляет «Заказано на сумму» для KMSsport и Перфетто за выбранный период."):
        try:
            sync.enqueue(start, end)
        except ValueError as error:
            st.error(str(error))
        else:
            st.rerun(scope="app")

    with settings.popover("Подключение загрузчика" if row else "Подключить загрузчик"):
        st.caption("Загрузчик использует сессию Ozon на вашем Mac и обновляет суммы в двух кабинетах.")
        if st.button("Заменить ключ" if row else "Создать ключ подключения"):
            try:
                st.session_state["ozon_analytics_key"] = sync.connect()
            except ValueError as error:
                st.error(str(error))
        if token := st.session_state.get("ozon_analytics_key"):
            st.download_button("Скачать ключ подключения", json.dumps({"token": token}),
                               "finboard-ozon-connection.json", "application/json", on_click="ignore")

    if busy:
        st.caption("Загрузка «Заказано на сумму» для двух кабинетов…")
    elif row and row.status == "error":
        st.warning(sync.ERRORS.get(row.error, sync.ERRORS["ozon_data"]))
    elif row and row.status == "done":
        st.caption(f"KMSsport и Перфетто · данные Ozon за {row.date_from:%d.%m.%Y}–{row.date_to:%d.%m.%Y} "
                   f"обновлены {row.updated_at:%d.%m %H:%M} МСК.")
    elif row and not online:
        st.caption("Загрузчик Ozon не на связи.")
