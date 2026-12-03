"""The account's projects and the project owner's team controls."""

from urllib.parse import urlsplit

import pandas as pd
import streamlit as st

from core import project_access
from dashboard.common import access, cabinet_label, cabinets_df

ROLES = {
    (False, False): "Просмотр отчётов",
    (True, False): "Загрузка данных",
    (False, True): "Настройки проекта",
    (True, True): "Настройки и загрузка",
}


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


def _clear_invitation():
    st.query_params.pop("invite", None)
    st.session_state.pop("pending_invite", None)


def accept_invitation():
    with st.container(border=True):
        st.subheader("Приглашение в команду")
        actions = st.container(horizontal=True)
        if actions.button("Принять приглашение", key="accept_team_invite", type="primary"):
            try:
                project_id = project_access.accept_invite(st.session_state["pending_invite"], access().account_id)
            except ValueError as e:
                st.error(str(e))
            else:
                _clear_invitation()
                st.session_state["selected_project"] = project_id
                st.rerun()
        if actions.button("Закрыть приглашение", key="close_team_invite"):
            _clear_invitation()
            st.rerun()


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


def _permissions(labels: dict[int, str], key: str,
                 member: project_access.Membership | project_access.TeamInvitation | None = None):
    selected = project_access.permitted_cabinets(member) if member else []
    all_cabs = st.radio("Какие кабинеты видны", ["Выбранные", "Все кабинеты"], index=int(selected is None),
                        horizontal=True, key=f"{key}_scope") == "Все кабинеты"
    ids = None if all_cabs else st.multiselect("Кабинеты", list(labels),
                                             default=[cid for cid in (selected or []) if cid in labels],
                                             format_func=labels.__getitem__, key=f"{key}_ids")
    roles = [role for role in ROLES if all_cabs or not role[1]]
    previous = (bool(member and member.upload), bool(member and member.settings and all_cabs))
    upload, settings = st.selectbox("Роль", roles, index=roles.index(previous), format_func=ROLES.__getitem__,
                                    key=f"{key}_role_{all_cabs}",
                                    help="Загрузка включает отчёты из файлов и обновление по API. "
                                         "Настройки доступны при доступе ко всем кабинетам.")
    return ids, {"upload": upload, "settings": settings}


def _invite_url(token: str) -> str:
    current_url = st.context.url
    page = urlsplit(current_url if isinstance(current_url, str) else "")
    origin = "https://finboad.relaxdev.ru"
    if page.scheme in ("http", "https") and page.hostname and not page.username:
        origin = f"{page.scheme}://{page.netloc}"
    base = st.get_option("server.baseUrlPath").strip("/")
    return f"{origin}/{base + '/' if base else ''}?invite={token}"


def render():
    acc = access()
    if not acc.owner or not acc.project_active:
        st.stop()
    st.title("Команда проекта")
    labels = {int(row["id"]): cabinet_label(row) for _, row in cabinets_df(include_inactive=True).iterrows()}
    roster = project_access.team(acc.project_id, acc.account_id)
    limit = project_access.TEAM_LIMIT
    st.caption(f"Занято мест {len(roster)} из {limit} · участники и действующие приглашения")
    draft = st.session_state.get("team_invite_link")
    if draft and any(isinstance(entry, project_access.TeamInvitation) and entry.token_hash == draft[0]
                     for entry, _ in roster):
        with st.container(border=True):
            st.markdown("**Ссылка для коллеги**")
            st.code(_invite_url(draft[1]), language=None)
            st.caption(f"Скопируйте ссылку и передайте коллеге. Её можно принять один раз в течение "
                       f"{project_access.INVITATION_DAYS} дней.")
    elif draft:
        st.session_state.pop("team_invite_link", None)
    team_tab, invite_tab = st.tabs(["Участники", "Пригласить"])
    with team_tab:
        if not roster:
            st.info("У проекта пока нет приглашённых участников.")
        else:
            _edit_team(acc, roster, labels)
    with invite_tab:
        if len(roster) >= limit:
            st.info("Все места заняты. Отзовите доступ или приглашение, чтобы освободить место.")
            return
        name = st.text_input("Имя коллеги (необязательно)", max_chars=100, key="invite_name")
        ids, rights = _permissions(labels, "invite")
        if st.button("Создать ссылку", type="primary"):
            try:
                draft = project_access.invite(acc.project_id, acc.account_id, ids, display_name=name, **rights)
            except ValueError as e:
                st.error(str(e))
            else:
                st.session_state["team_invite_link"] = draft
                st.rerun()


def _edit_team(acc, roster, labels):
    query = st.text_input("Поиск по имени или логину").strip().casefold()
    roster = [(entry, login) for entry, login in roster
              if query in login.casefold() or query in (entry.display_name or "").casefold()]
    if not roster:
        st.info("По этому запросу никого не нашли.")
        return
    st.dataframe(pd.DataFrame([{
        "Имя": entry.display_name or "—",
        "Логин": login or "—",
        "Статус": "В команде" if isinstance(entry, project_access.Membership) and entry.accepted_at else "Ожидает принятия",
        "Роль": ROLES[bool(entry.upload), bool(entry.settings)],
        "Кабинеты": "Все" if entry.cabinet_grants is None else
        ", ".join(labels[cid] for cid in project_access.permitted_cabinets(entry) if cid in labels) or "—",
    } for entry, login in roster]), hide_index=True)
    entries, names = {}, {}
    for number, (entry, login) in enumerate(roster, 1):
        pending = isinstance(entry, project_access.TeamInvitation)
        key = entry.token_hash if pending else entry.account_id
        entries[key] = entry
        names[key] = f"{entry.display_name} · {login}" if entry.display_name and login else (
            entry.display_name or login or f"Приглашение {number}")
    recipient = st.selectbox("Изменить права", list(entries), format_func=names.__getitem__,
                             index=None, placeholder="Выберите участника или приглашение")
    if recipient is None:
        return
    entry = entries[recipient]
    pending = isinstance(entry, project_access.TeamInvitation)
    key = f"access_{recipient}"
    update = project_access.update_invite if pending else project_access.update_member
    revoke = project_access.revoke_invite if pending else project_access.revoke
    with st.container(border=True):
        name = st.text_input("Имя коллеги", value=entry.display_name or "", max_chars=100, key=f"{key}_name")
        ids, rights = _permissions(labels, key, entry)
        save, remove = st.columns(2)
        if save.button("Сохранить права", type="primary"):
            try:
                update(acc.project_id, acc.account_id, recipient, ids, display_name=name, **rights)
            except ValueError as e:
                st.error(str(e))
            else:
                st.toast("Права обновлены.")
                st.rerun()
        if remove.button("Отозвать приглашение" if pending else "Отозвать доступ"):
            try:
                revoke(acc.project_id, acc.account_id, recipient)
            except ValueError as e:
                st.error(str(e))
            else:
                st.toast("Приглашение отозвано." if pending else "Доступ отозван.")
                st.rerun()
