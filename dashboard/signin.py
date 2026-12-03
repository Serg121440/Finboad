"""The signed-out start page."""

from collections import OrderedDict, deque
import hmac
from html import escape
import logging
from threading import Lock
from time import monotonic

import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

from core import accounts, config
from dashboard.theme import ACCENT, LINE, MUTED, SHADOW, SURFACE


def _style() -> None:
    st.html(f"""
    <style>
      .block-container:has(.st-key-fb-auth) {{
        max-width: 1120px; padding: clamp(44px, 9vh, 105px) 28px 36px;
      }}
      .st-key-fb-auth {{
        overflow: hidden; background: {SURFACE}; border: 1px solid {LINE};
        border-radius: 24px; box-shadow: {SHADOW};
      }}
      .st-key-fb-auth > [data-testid="stHorizontalBlock"] {{ align-items: stretch; }}
      .st-key-fb-auth [data-testid="stColumn"]:has(.fb-auth-brand) {{
        background: #1c302c;
        min-height: 490px;
      }}
      .fb-auth-brand {{ color: #fff; padding: 34px 38px; }}
      .fb-auth-wordmark {{ font-size: 21px; font-weight: 720; }}
      .fb-auth-brand h1 {{
        color: #fff; font-size: clamp(33px, 3.65vw, 49px) !important; font-weight: 650 !important;
        line-height: 1.06; letter-spacing: -.045em; margin: 18px 0 10px; padding: 0;
      }}
      .fb-auth-brand p {{ margin: 0; font-size: 15px; line-height: 1.5; color: #ecede2; }}
      .fb-auth-logo {{
        display: block; position: relative; overflow: hidden; aspect-ratio: 1.42;
        width: min(100%, 320px); margin: 24px 0 0; border-radius: 12px; background: #f3efe4;
      }}
      .fb-auth-logo img {{
        position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; transform: scale(1.15);
      }}
      .st-key-fb-auth-form {{ padding: 34px clamp(22px, 3.4vw, 48px) 40px; }}
      .fb-auth-title {{ margin: 0; padding: 0; font-size: 28px !important; line-height: 1.15; }}
      .st-key-fb-auth [role="tablist"] {{
        display: grid; grid-auto-flow: column; grid-auto-columns: minmax(0, 1fr);
        gap: 3px; border: 0; padding: 4px; background: var(--fb-soft); border-radius: 12px;
      }}
      .st-key-fb-auth [role="tab"] {{
        justify-content: center; align-items: center; min-height: 40px; border: 0 !important;
        border-radius: 8px; padding: 4px 5px !important; white-space: normal; text-align: center;
        color: inherit; background: transparent !important;
      }}
      .st-key-fb-auth [role="tab"] p {{ font-size: 13px; font-weight: 600; line-height: 1.25; }}
      .st-key-fb-auth [role="tab"][aria-selected="true"] {{
        color: light-dark(#352985, #e0d9ff) !important; background: {SURFACE} !important;
        box-shadow: 0 1px 3px color-mix(in srgb, currentColor 16%, transparent);
      }}
      .st-key-fb-auth [data-baseweb="tab-highlight"], .st-key-fb-auth [data-baseweb="tab-border"] {{ display: none; }}
      .st-key-fb-auth [role="tabpanel"] {{ padding-top: 16px; }}
      .st-key-fb-auth [data-testid="stForm"] {{ padding: 0; }}
      .st-key-fb-auth [data-testid="stTextInput"] input {{ min-height: 44px; }}
      .st-key-fb-auth [data-testid="stFormSubmitButton"] button {{ min-height: 44px; font-weight: 650; }}
      .st-key-fb-auth button:focus-visible {{ outline: 2px solid {ACCENT}; outline-offset: 2px; }}
      .fb-auth-note {{ margin: 0; color: {MUTED}; font-size: 14px; line-height: 1.45; }}
      @media (max-width: 740px) {{
        .block-container:has(.st-key-fb-auth) {{ padding: 68px 16px 26px; }}
        .st-key-fb-auth {{ border-radius: 18px; }}
        .st-key-fb-auth > [data-testid="stHorizontalBlock"] {{ flex-direction: column; gap: 0; }}
        .st-key-fb-auth > [data-testid="stHorizontalBlock"] > [data-testid="stColumn"] {{
          flex: 0 0 auto; width: 100%; min-width: 0;
        }}
        .st-key-fb-auth [data-testid="stColumn"]:has(.fb-auth-brand) {{ min-height: 0; }}
        .fb-auth-brand {{
          display: grid; grid-template-columns: minmax(0, 1fr) clamp(90px, 30vw, 155px);
          align-items: center; gap: 12px; padding: 22px 18px;
        }}
        .fb-auth-brand h1 {{ font-size: clamp(18px, 5.35vw, 29px) !important; margin: 10px 0 7px; }}
        .fb-auth-brand p {{ font-size: 12px; }}
        .fb-auth-wordmark {{ font-size: 17px; }}
        .fb-auth-logo {{ width: 100%; margin: 0; border-radius: 8px; }}
        .st-key-fb-auth-form {{ padding: 23px 18px 26px; }}
        .fb-auth-title {{ font-size: 23px !important; }}
      }}
    </style>
    """)


@st.cache_resource
def _attempts():
    return Lock(), OrderedDict()


def _allow_attempt(action: str, limit: int, window: int) -> bool:
    lock, attempts = _attempts()
    key = (action, st.context.ip_address or "")
    with lock:
        now = monotonic()
        times = attempts.setdefault(key, deque())
        while times and now - times[0] >= window:
            times.popleft()
        attempts.move_to_end(key)
        if len(attempts) > 1024:
            attempts.popitem(last=False)
        if len(times) >= limit:
            return False
        times.append(now)
        return True


def _personal_login():
    with st.form("account_login", clear_on_submit=True, border=False):
        login = st.text_input("Логин", max_chars=128)
        password = st.text_input("Пароль", type="password", max_chars=256)
        if st.form_submit_button("Войти", type="primary", width="stretch"):
            if accounts.admin_session_token() and login.strip().casefold() == config.ADMIN_LOGIN.casefold():
                if not _allow_attempt("admin", 12, 60):
                    st.error("Слишком много попыток. Повторите вход через минуту.")
                    return
                token = accounts.authenticate_admin(login, password)
                if token:
                    st.session_state["admin_token"] = token
                    st.rerun()
            account = accounts.authenticate(login, password)
            if account is not None:
                _enter_account(account)
            st.error("Вход не выполнен. Проверьте логин и пароль или повторите попытку позже.")


def _enter_account(account: accounts.Identity):
    st.session_state["account_id"] = account.project_id
    st.session_state["account_version"] = account.login_version
    st.rerun()


def _register(*, inviting: bool):
    with st.form("account_register", clear_on_submit=True, border=False):
        name = "Личный проект" if inviting else st.text_input("Название проекта", max_chars=100)
        login = st.text_input("Логин", key="new_account_login", max_chars=128)
        password = st.text_input("Пароль", key="new_account_password", type="password", max_chars=256,
                                 help="От 12 символов.")
        repeat = st.text_input("Повторите пароль", type="password", max_chars=256)
        if st.form_submit_button("Зарегистрироваться", type="primary", width="stretch"):
            if repeat != password:
                st.error("Пароли должны совпадать.")
                return
            if not _allow_attempt("register", 8, 600):
                st.error("Слишком много попыток. Попробуйте через несколько минут.")
                return
            try:
                account = accounts.register(login, password, name)
            except ValueError as e:
                st.error(str(e))
            except (SQLAlchemyError, OSError):
                logging.getLogger(__name__).exception("Registration could not create the workspace")
                st.error("Не удалось создать проект. Попробуйте позже.")
            else:
                _enter_account(account)


def _existing_project(local_project: bool):
    if config.OWNER_PASSWORD:
        with st.form("login", clear_on_submit=True, border=False):
            st.html('<p class="fb-auth-note">Введите прежний пароль Finboard, чтобы открыть действующие кабинеты.</p>')
            password = st.text_input("Пароль владельца", type="password")
            if st.form_submit_button("Войти в текущий проект", type="primary", width="stretch"):
                if not hmac.compare_digest(password.encode(), config.OWNER_PASSWORD.encode()):
                    st.error("Неверный пароль")
                    return
                st.session_state["owner_ok"] = True
                st.session_state["set_owner_cookie"] = True
                st.session_state.pop("logged_out", None)
                st.rerun()
    elif local_project and st.button("Открыть текущий проект SQLite", width="stretch"):
        st.session_state["owner_ok"] = True
        st.rerun()


def render(local_project: bool, *, inviting: bool = False) -> None:
    base = st.get_option("server.baseUrlPath").strip("/")
    static = escape(f"/{base}/app/static" if base else "/app/static", quote=True)
    _style()
    with st.container(key="fb-auth"):
        brand, panel = st.columns([1, 1.05], gap=None)
        brand.html(f"""
        <section class="fb-auth-brand">
          <div>
            <div class="fb-auth-wordmark">Finboard</div>
            <h1>Финансы<br>маркетплейсов</h1>
            <p>Отчёты и юнит-экономика<br>Ozon и Wildberries.</p>
          </div>
          <figure class="fb-auth-logo"><img src="{static}/stone-bear.jpg" alt="Stone Bear"></figure>
        </section>
        """)
        with panel.container(key="fb-auth-form"):
            st.html('<h2 class="fb-auth-title">Доступ к проекту</h2>')
            if inviting:
                st.caption("Войдите или зарегистрируйтесь, чтобы принять приглашение в команду.")
                if st.button("Закрыть приглашение", type="tertiary"):
                    st.query_params.pop("invite", None)
                    st.session_state.pop("pending_invite", None)
                    st.rerun()
            labels = ["Войти", "Регистрация"]
            if not inviting and (config.OWNER_PASSWORD or local_project):
                labels.append("Текущий проект")
            login, signup, *existing = st.tabs(labels)
            with login:
                _personal_login()
            with signup:
                _register(inviting=inviting)
            if existing:
                with existing[0]:
                    _existing_project(local_project)
