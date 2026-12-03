"""The account's projects and the project owner's team controls."""

import pandas as pd
import streamlit as st

from core import project_access
from dashboard.common import access, cabinet_label, cabinets_df


def plan_label(plan: project_access.Plan) -> str:
    if plan.until is None:
        return "Бесплатный доступ"
    if not plan.active:
        return f"Доступ истёк {plan.until:%d.%m.%Y}"
    label = "Пробный доступ" if plan.kind == "trial" else "Оплачено"
    return f"{label} до {plan.until:%d.%m.%Y} включительно"


def projects():
    acc = access()
    if not acc.account_id:
        st.stop()
    st.title("Мои проекты")
    own = project_access.project(acc.account_id)
    if own:
        _project_card(own)
    for item in project_access.invitations_and_projects(acc.account_id):
        _project_card(item)
    with st.expander("ID аккаунта"):
        st.code(acc.account_id, language=None)


def _project_card(item: project_access.Project):
    acc = access()
    member = item.membership
    with st.container(border=True):
        st.subheader(item.name)
        role = "Владелец" if member is None else "Участник команды"
        st.caption(f"{role} · {plan_label(item.plan)}")
        if member is not None and member.accepted_at is None:
            if st.button("Принять приглашение", key=f"accept_{item.id}", type="primary"):
                try:
                    project_access.accept(item.id, acc.account_id)
                except ValueError as e:
                    st.error(str(e))
                else:
                    st.rerun()
        elif item.id == acc.project_id:
            st.caption("Текущий проект")
        elif st.button("Переключиться на проект", key=f"open_{item.id}"):
            st.session_state["selected_project"] = item.id
            st.rerun()


def _permissions(labels: dict[int, str], key: str, member: project_access.Membership | None = None):
    selected = project_access.permitted_cabinets(member) if member else []
    all_cabs = st.radio("Какие кабинеты видны", ["Выбранные", "Все кабинеты"], index=int(selected is None),
                        horizontal=True, key=f"{key}_scope") == "Все кабинеты"
    ids = None if all_cabs else st.multiselect("Кабинеты", list(labels),
                                             default=[cid for cid in (selected or []) if cid in labels],
                                             format_func=labels.__getitem__, key=f"{key}_ids")
    upload = st.checkbox("Загрузка отчётов и обновление данных по API", value=bool(member and member.upload),
                         key=f"{key}_upload")
    settings = st.checkbox("Редактирование настроек проекта", value=bool(member and member.settings and all_cabs),
                           disabled=not all_cabs, key=f"{key}_settings",
                           help="Кабинеты, налоги, себестоимость и расходы. Для изменения существующих ключей "
                                "и удаления кабинетов нужны права владельца.")
    return ids, {"upload": upload, "settings": settings and all_cabs}


def render():
    acc = access()
    if not acc.owner or not acc.project_active:
        st.stop()
    st.title("Команда проекта")
    st.caption("Пригласите коллегу по логину Finboard. Он увидит приглашение в разделе «Мои проекты».")
    labels = {int(row["id"]): cabinet_label(row) for _, row in cabinets_df(include_inactive=True).iterrows()}
    roster = project_access.team(acc.project_id, acc.account_id)
    team_tab, invite_tab = st.tabs(["Участники", "Пригласить"])
    with team_tab:
        if not roster:
            st.info("У проекта пока нет приглашённых участников.")
        else:
            _edit_team(acc, roster, labels)
    with invite_tab:
        login = st.text_input("Логин коллеги", max_chars=128, key="invite_login")
        ids, rights = _permissions(labels, "invite")
        if st.button("Пригласить", type="primary"):
            try:
                project_access.invite(acc.project_id, acc.account_id, login, ids, **rights)
            except ValueError as e:
                st.error(str(e))
            else:
                st.toast("Приглашение отправлено в Finboard.")
                st.rerun()


def _edit_team(acc, roster, labels):
    st.dataframe(pd.DataFrame([{
        "Логин": login,
        "Статус": "В команде" if member.accepted_at else "Приглашён",
        "Кабинеты": "Все" if member.selected_cabinets is None else
        ", ".join(labels[cid] for cid in project_access.permitted_cabinets(member) if cid in labels) or "—",
        "Загрузка": "Да" if member.upload else "—",
        "Настройки": "Да" if member.settings else "—",
    } for member, login in roster]), hide_index=True)
    by_login = {login: member for member, login in roster}
    login = st.selectbox("Права участника", list(by_login), index=None, placeholder="Выберите логин")
    if login is None:
        return
    member = by_login[login]
    with st.container(border=True):
        ids, rights = _permissions(labels, f"member_{member.account_id}", member)
        save, remove = st.columns(2)
        if save.button("Сохранить права", type="primary"):
            try:
                project_access.update_member(acc.project_id, acc.account_id, member.account_id, ids, **rights)
            except ValueError as e:
                st.error(str(e))
            else:
                st.toast("Права обновлены.")
                st.rerun()
        if remove.button("Отозвать доступ"):
            project_access.revoke(acc.project_id, acc.account_id, member.account_id)
            st.toast("Доступ отозван.")
            st.rerun()
