"""The installation administrator's account registry and plan controls."""

import pandas as pd
import streamlit as st

from core import project_access
from dashboard.common import access
from dashboard.views.team import plan_label


def render():
    acc = access()
    if not acc.platform_admin:
        st.stop()
    st.title("Проекты и пользователи")
    rows = project_access.registry(acc.admin_actor)
    query = st.text_input("Поиск по логину или проекту").strip().casefold()
    found = [(account, plan) for account, plan in rows
             if query in account.login.casefold() or query in account.project_name.casefold()]
    if not found:
        st.info("Аккаунты не найдены.")
        return
    st.dataframe(pd.DataFrame([{
        "Логин": account.login,
        "Проект": account.project_name,
        "Регистрация": account.created_at.strftime("%d.%m.%Y") if account.created_at else "—",
        "Аккаунт": "Заблокирован" if account.blocked_at else "Активен",
        "Доступ к проекту": plan_label(plan),
    } for account, plan in found]), hide_index=True)
    index = {account.id: (account, plan) for account, plan in found}
    account_id = st.selectbox("Управление аккаунтом", list(index), index=None, placeholder="Выберите логин",
                              format_func=lambda key: f"{index[key][0].login} · {index[key][0].project_name}")
    if account_id is None:
        return
    account, plan = index[account_id]
    permissions, billing = st.columns(2)
    with permissions.container(border=True):
        st.subheader("Вход в Finboard")
        st.caption("При блокировке действующий вход завершится при следующем действии в Finboard.")
        blocked = bool(account.blocked_at)
        if st.button("Разблокировать" if blocked else "Заблокировать",
                     key=f"block_{account.id}", disabled=account.id == acc.admin_actor):
            project_access.set_blocked(acc.admin_actor, account.id, not blocked)
            st.rerun()
    with billing.container(border=True):
        st.subheader("Доступ по подписке")
        st.caption(plan_label(plan))
        with st.form(f"plan_{account.id}"):
            until = st.date_input("Оплачен до (включительно)", value=plan.until, format="DD.MM.YYYY")
            save = st.form_submit_button("Сохранить срок", type="primary")
            free = st.form_submit_button("Включить бесплатный доступ")
            if save or free:
                if save and until is None:
                    st.error("Укажите дату окончания доступа.")
                else:
                    project_access.set_paid_until(acc.admin_actor, account.id, until if save else None)
                    st.rerun()
