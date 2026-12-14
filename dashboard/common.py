"""Access control, sidebar filters, cached calculation and formatting shared by all pages."""

import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import wraps
import re

import pandas as pd
import streamlit as st
from sqlalchemy import func, select

from core import accounts, config, project_access
from core.db import LEGACY_PROJECT, cabinet_scope, current_project, is_sqlite, project_scope, session
from core.models import Cabinet, LedgerEntry, LegalEntity, ShareLink, SyncRun, now_msk
from dashboard import signin
from dashboard.theme import card
from pnl.engine import compute, summarize, NO_SKU

MP_NAMES = {"ozon": "Ozon", "wb": "Wildberries"}


# ── formatting ───────────────────────────────────────────────────────────────

def rub(v) -> str:
    if v is None or pd.isna(v):
        return "—"
    v = round(float(v))
    return f"{v + 0:,.0f}".replace(",", " ") + " ₽"


def pct(v) -> str:
    if v is None or pd.isna(v):
        return "—"
    return f"{v * 100:.1f} %".replace(".", ",")


def num(v) -> str:
    if v is None or pd.isna(v):
        return "—"
    return f"{v:,.0f}".replace(",", " ")


# ── access ───────────────────────────────────────────────────────────────────

@dataclass
class Access:
    owner: bool
    cabinet_ids: list[int] | None = None  # None = all
    hide_cogs: bool = False
    label: str = ""
    project_id: str = LEGACY_PROJECT
    project_name: str = "Текущий проект"
    account_id: str | None = None
    project_active: bool = True
    upload: bool = False
    settings: bool = False
    plan: project_access.Plan = field(default_factory=project_access.Plan)
    env_admin: bool = False

    @property
    def admin_actor(self) -> str | None:
        if self.env_admin:
            return accounts.ENV_ADMIN
        if self.account_id and project_access.is_admin(self.account_id):
            return self.account_id
        return None

    @property
    def platform_admin(self) -> bool:
        return self.admin_actor is not None

    @property
    def can_upload(self) -> bool:
        return self.project_active and (self.owner or self.upload)

    @property
    def can_manage_settings(self) -> bool:
        return self.project_active and (self.owner or self.settings)

    @property
    def allowed_cabinets(self) -> tuple[int, ...] | None:
        return None if self.cabinet_ids is None else tuple(sorted(self.cabinet_ids))


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_share_token() -> str:
    return secrets.token_urlsafe(24)


def _share_access(token: str, project: str) -> Access | None:
    if project != LEGACY_PROJECT and not re.fullmatch(r"[0-9a-f]{32}", project):
        return None
    target = project_access.project(project)
    if target is None or not target.plan.active:
        return None
    with project_scope(project), session() as s:
        link = s.scalars(select(ShareLink).where(ShareLink.token_hash == hash_token(token))).first()
        if not link or link.revoked or (link.expires_at and link.expires_at < now_msk()):
            return None
        if "share_seen" not in st.session_state:
            link.uses = (link.uses or 0) + 1
            link.last_used_at = now_msk()
            st.session_state["share_seen"] = True
        return Access(owner=False, cabinet_ids=json.loads(link.cabinet_ids or "[]") or None,
                      hide_cogs=bool(link.hide_cogs), label=link.label or "",
                      project_id=project, project_name=target.name)


OWNER_COOKIE = "fb_owner"
COOKIE_DAYS = 30


def _owner_token() -> str:
    """Signed owner token for the login cookie; changes when the password changes."""
    key = (config.APP_SECRET or config.OWNER_PASSWORD).encode()
    return hmac.new(key, ("finboard-owner:" + config.OWNER_PASSWORD).encode(), hashlib.sha256).hexdigest()


def _cookie_script(value: str, days: int) -> None:
    """Set a cookie on the app's own origin (component iframes share the origin)."""
    import streamlit.components.v1 as components
    secure = "; Secure" if (st.context.headers.get("X-Forwarded-Proto") == "https") else ""
    components.html(
        f"<script>window.parent.document.cookie = '{OWNER_COOKIE}={value}; path=/; "
        f"max-age={days * 86400}; SameSite=Lax{secure}';</script>", height=0)


def remember_login() -> None:
    """Call once per page run: writes the login cookie right after a password login."""
    if st.session_state.pop("set_owner_cookie", False):
        _cookie_script(_owner_token(), COOKIE_DAYS)


def logout() -> None:
    if st.session_state.get("owner_ok"):
        _cookie_script("", 0)
    st.session_state.clear()
    st.session_state["logged_out"] = True


def _account_access(account: accounts.Identity, project_id: str) -> Access:
    target = project_access.for_account(account.project_id, project_id)
    if target is None:
        st.session_state.pop("selected_project", None)
        target = project_access.project(account.project_id)
    member = target.membership
    cabinet_ids = project_access.permitted_cabinets(member) if member else None
    return Access(owner=member is None, cabinet_ids=cabinet_ids, project_id=target.id,
                  project_name=target.name, account_id=account.project_id, plan=target.plan,
                  project_active=target.plan.active, upload=bool(member and member.upload),
                  settings=bool(member and member.settings and cabinet_ids is None))


def require_access() -> Access:
    """Resolve access from an account, a share link, or the existing owner's sign-in."""
    query_token = st.query_params.get("share")
    if query_token:
        st.session_state["share_token"] = query_token
        st.session_state["share_project"] = st.query_params.get("project") or LEGACY_PROJECT
    token = st.session_state.get("share_token")
    if token:
        acc = _share_access(token, st.session_state.get("share_project", LEGACY_PROJECT))
        if acc is None:
            st.error("Ссылка недоступна. Уточните доступ у владельца проекта.")
            st.stop()
        return acc
    invitation = st.query_params.get("invite", "")
    if project_access.valid_invite_token(invitation):
        st.session_state["pending_invite"] = invitation
    admin_token = accounts.admin_session_token()
    if admin_token and hmac.compare_digest(st.session_state.get("admin_token", ""), admin_token):
        return Access(owner=False, project_name="Администрирование Finboard", project_active=False, env_admin=True)
    account_id = st.session_state.get("account_id")
    if account_id:
        account = accounts.identity(account_id)
        if account is not None and account.login_version == st.session_state.get("account_version", 0):
            return _account_access(account, st.session_state.get("selected_project", account_id))
        logout()
        st.warning("Сессия завершена. Войдите снова.")
    local_project = is_sqlite() and st.get_option("server.address") in ("127.0.0.1", "::1", "localhost")
    if st.session_state.get("pending_invite"):
        signin.render(local_project, inviting=True)
        st.stop()
    if st.session_state.get("owner_ok") and (config.OWNER_PASSWORD or local_project):
        return Access(owner=True)
    cookie = st.context.cookies.get(OWNER_COOKIE, "")
    if (config.OWNER_PASSWORD and cookie and not st.session_state.get("logged_out")
            and hmac.compare_digest(cookie.encode(), _owner_token().encode())):
        st.session_state["owner_ok"] = True
        return Access(owner=True)

    signin.render(local_project)
    st.stop()


def access() -> Access:
    return st.session_state["access"]


def project_bound(function):
    """Bind Streamlit dialogs and fragments, which can run without the page wrapper."""
    @wraps(function)
    def run(*args, **kwargs):
        acc = require_access()
        if acc != st.session_state.get("access"):
            st.rerun(scope="app")
        with project_scope(acc.project_id, acc.allowed_cabinets):
            return function(*args, **kwargs)

    return run


# ── reference data ───────────────────────────────────────────────────────────

def cabinets_df(include_inactive: bool = False) -> pd.DataFrame:
    stmt = select(Cabinet).order_by(Cabinet.marketplace, Cabinet.name)
    allowed = cabinet_scope()
    if allowed is not None:
        stmt = stmt.where(Cabinet.id.in_(allowed))
    with session() as s:
        cabs = s.scalars(stmt).all()
        ents = {e.id: e.name for e in s.scalars(select(LegalEntity))}
        rows = [{"id": c.id, "name": c.name, "marketplace": c.marketplace, "entity_id": c.entity_id,
                 "entity": ents.get(c.entity_id, "—"), "active": c.active,
                 "last_sync_at": c.last_sync_at} for c in cabs if include_inactive or c.active]
    df = pd.DataFrame(rows, columns=["id", "name", "marketplace", "entity_id", "entity", "active", "last_sync_at"])
    return df


def cabinet_label(row) -> str:
    return f"{MP_NAMES.get(row['marketplace'], row['marketplace'])} · {row['name']}"


# ── filters ──────────────────────────────────────────────────────────────────

PERIODS = ["Этот месяц", "Прошлый месяц", "Последние 7 дней", "Последние 30 дней",
           "С начала года", "Свой период"]
FRESH_MONTH_DAYS = 7     # until then reports open on the last month: a few days say nothing about a month


def default_period() -> str:
    return "Прошлый месяц" if date.today().day <= FRESH_MONTH_DAYS else "Этот месяц"


def _period(choice: str) -> tuple[date, date]:
    today = date.today()
    y = today - timedelta(days=1)
    if choice == "Этот месяц":
        return today.replace(day=1), max(today.replace(day=1), y)
    if choice == "Прошлый месяц":
        last = today.replace(day=1) - timedelta(days=1)
        return last.replace(day=1), last
    if choice == "Последние 7 дней":
        return y - timedelta(days=6), y
    if choice == "Последние 30 дней":
        return y - timedelta(days=29), y
    if choice == "С начала года":
        return date(today.year, 1, 1), y
    return None, None


@dataclass
class Filters:
    date_from: date
    date_to: date
    cabinet_ids: list[int]
    cabinets: pd.DataFrame


def _remembered(key: str, default, valid=None):
    """Widget state that survives switching pages (Streamlit drops it for widgets not on the page)."""
    if key not in st.session_state:
        v = st.session_state.get(f"keep_{key}", default)
        st.session_state[key] = v if valid is None or valid(v) else default


def _keep(key: str):
    st.session_state[f"keep_{key}"] = st.session_state[key]


def show_period(d0: date, d1: date, key: str = "flt"):
    """Make every report open on this period (e.g. right after loading it)."""
    st.session_state[f"keep_{key}_period"] = "Свой период"
    st.session_state[f"keep_{key}_range"] = (d0, d1)
    for k in (f"{key}_period", f"{key}_range"):
        st.session_state.pop(k, None)


def period_filters(key: str = "flt", *, single_cabinet: bool = False, marketplace: str | None = None,
                   refresh_to: date | None = None) -> Filters | None:
    """Period and cabinets on top of a report, shared by all report pages; the owner also sees
    which days are loaded and can load the period from the marketplace APIs."""
    cabs = cabinets_df()
    if marketplace is not None:
        cabs = cabs[cabs["marketplace"] == marketplace]
    if cabs.empty:
        return None
    labels = {cabinet_label(r): r["id"] for _, r in cabs.iterrows()}
    month = (date.today().replace(day=1), max(date.today().replace(day=1), date.today() - timedelta(days=1)))
    _remembered(f"{key}_period", default_period(), lambda v: v in PERIODS)
    _remembered(f"{key}_range", month, lambda v: isinstance(v, tuple) and len(v) == 2)
    acc = st.session_state.get("access")
    can_sync = acc is not None and acc.can_upload
    with card():
        c1, c2, c3, c4 = st.columns([1.3, 1.6, 2.2, 1.4] if can_sync else [1.3, 1.6, 3.6, 0.01],
                                    vertical_alignment="bottom")
        choice = c1.selectbox("Период", PERIODS, key=f"{key}_period", on_change=_keep, args=(f"{key}_period",))
        d0, d1 = _period(choice)
        if d0 is None:
            rng = c2.date_input("Даты", format="DD.MM.YYYY", key=f"{key}_range", on_change=_keep,
                                args=(f"{key}_range",))
            if not (isinstance(rng, tuple) and len(rng) == 2):
                st.caption("Выберите вторую дату периода.")
                st.stop()
            d0, d1 = rng
        else:
            c2.date_input("Даты", value=(d0, d1), format="DD.MM.YYYY", disabled=True, key=f"{key}_ro_{choice}")
        if single_cabinet:
            cab_key = f"{key}_cab"
            _remembered(cab_key, next(iter(labels)), lambda v: v in labels)
            selected = c3.selectbox("Кабинет", list(labels), key=cab_key, on_change=_keep, args=(cab_key,))
            ids = [labels[selected]]
        else:
            cab_key = f"{key}_cabs"
            _remembered(cab_key, list(labels), lambda v: all(x in labels for x in v))
            sel = c3.multiselect("Кабинеты", list(labels), key=cab_key, on_change=_keep, args=(cab_key,))
            ids = [labels[x] for x in sel] or list(labels.values())
        if can_sync and (refresh_to is None or d0 <= refresh_to):
            _load_block(c4, d0, refresh_to or d1, ids, {v: k for k, v in labels.items()})
    return Filters(d0, d1, ids, cabs)


def _loaded_intervals(streams=("accruals", "report")) -> dict[int, list[tuple[date, date]]]:
    """cabinet_id -> periods whose accruals loaded successfully: API runs and Ozon accrual reports.

    A single WB weekly report covers only Russia or only CIS, so it doesn't count."""
    out: dict[int, list[tuple[date, date]]] = {}
    with session() as s:
        for c, a, b in s.execute(select(SyncRun.cabinet_id, SyncRun.date_from, SyncRun.date_to)
                                 .where(SyncRun.stream.in_(list(streams)), SyncRun.status == "ok",
                                        SyncRun.date_from.is_not(None))):
            out.setdefault(c, []).append((a, b))
    return out


def merge_intervals(intervals: list[tuple[date, date]]) -> list[tuple[date, date]]:
    """Union of day ranges; adjacent ranges join."""
    merged: list[list[date]] = []
    for a, b in sorted(intervals):
        if merged and a <= merged[-1][1] + timedelta(days=1):
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(a, b) for a, b in merged]


def missing_days(intervals: list[tuple[date, date]], d0: date, d1: date) -> int:
    """Days of d0..d1 not covered by any interval."""
    covered = sum(max(0, (min(b, d1) - max(a, d0)).days + 1) for a, b in merge_intervals(intervals))
    return max(0, (d1 - d0).days + 1 - covered)


@st.fragment(run_every=5)
@project_bound
def _load_status(ids: list[int]):
    """While a load runs, poll it; when it finishes, recalculate the whole page."""
    from sync import runner
    running = [i for i in ids if runner.is_running(i)]
    was = st.session_state.get("load_running", False)
    st.session_state["load_running"] = bool(running)
    if running:
        st.caption("⏳ Идёт загрузка из API… Отчёт обновится сам, когда она закончится.")
    elif was:
        data_changed()
        st.rerun(scope="app")


COVERAGE = (("Начисления", ("accruals", "report")), ("Заказы", ("orders",)), ("Реклама", ("ads",)))


def coverage(d0: date, d1: date, runs: dict[str, dict[int, list]], cabinets: list[tuple[int, str, str]],
             wb_to: dict[int, date | None]) -> list[dict]:
    """Per cabinet and source, how many days of d0..d1 are loaded. runs: source -> cabinet -> intervals;
    cabinets: (id, label, marketplace). WB money comes from realization reports, so its «Начисления»
    are covered up to the end of the latest report."""
    out = []
    for cid, label, mp in cabinets:
        cells = {}
        for name, _ in COVERAGE:
            if name == "Начисления" and mp == "wb":
                last = wb_to.get(cid)
                miss = (d1 - d0).days + 1 if last is None or last < d0 else max(0, (d1 - last).days)
            else:
                miss = missing_days(runs[name].get(cid, []), d0, d1) if d0 <= d1 else 0
            cells[name] = miss
        out.append({"id": cid, "label": label, "mp": mp, **cells})
    return out


def _last_sync(ids: list[int]) -> datetime | None:
    with session() as s:
        return s.scalar(select(func.max(SyncRun.finished_at)).where(SyncRun.cabinet_id.in_(ids),
                                                                     SyncRun.status == "ok"))


def _load_block(col, d0: date, d1: date, ids: list[int], names: dict[int, str]):
    """What is loaded for the period by source and cabinet, when data last came, and a button that
    brings fresh data. The period itself applies at once."""
    from dashboard.quality import wb_report_ends
    from sync import runner
    end = min(d1, date.today() - timedelta(days=1))
    cabs = cabinets_df().set_index("id")
    rows = [(i, names[i], cabs.loc[i, "marketplace"]) for i in ids]
    runs = {n: _loaded_intervals(streams) for n, streams in COVERAGE}
    wb = [i for i, _, mp in rows if mp == "wb"]
    cov = coverage(d0, end, runs, rows, wb_report_ends(wb)) if d0 <= end else []
    gaps = any(r["Начисления"] or r["Заказы"] for r in cov)
    busy = any(runner.is_running(i) for i in ids)
    if col.button("Обновить данные", disabled=busy, use_container_width=True, icon=":material/sync:",
                  type="primary" if gaps else "secondary",
                  help=f"Загрузить из API начисления, заказы, рекламу и товары выбранных кабинетов за "
                       f"{d0:%d.%m}–{d1:%d.%m}. Повторная загрузка заменяет данные периода."):
        for i in ids:
            runner.start_background(i, d0, d1)
        st.session_state["load_running"] = True
        st.rerun()
    short = [n for n, _ in COVERAGE if any(r[n] for r in cov)]
    last = _last_sync(ids)
    state = ("неполные: " + ", ".join(n.lower() for n in short)) if short else "загружены полностью"
    a, b = st.columns([4, 1], vertical_alignment="center")
    a.caption(f"Цифры за {d0:%d.%m}–{d1:%d.%m} · данные {state}"
              + (f" · обновлено {last:%d.%m %H:%M}" if last else ""))
    if cov:
        with b.popover("По источникам", use_container_width=True):
            st.markdown("Сколько дней периода не хватает по каждому источнику. Начисления WB — по последнему "
                        "отчёту о реализации; реклама влияет только на рекламные показатели.")
            st.dataframe(pd.DataFrame([{"Кабинет": r["label"], **{n: "✓" if not r[n] else f"нет {r[n]} дн."
                                                                   for n, _ in COVERAGE}} for r in cov]),
                         hide_index=True, use_container_width=True)
    if gaps:
        st.warning("За часть периода данных нет — нажмите «Обновить данные», отчёт пересчитается сам.")
    _load_status(ids)


def picked_now(name: str, pick) -> bool:
    """A table row opens its window once: on the rerun where the selection changed. The selection
    stays after the window is closed, so without this any later click on the page opened it again."""
    key = f"_picked_{name}"
    last = st.session_state.get(key)
    st.session_state[key] = pick
    return pick is not None and pick != last


def plural(n: int, one: str, few: str, many: str) -> str:
    """«1 товар», «2 товара», «5 товаров»."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    return few if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14 else many


# ── calculation (cached) ─────────────────────────────────────────────────────

def _project_cache(**options):
    """Give every cached result an explicit project key, including callers with no version."""
    def decorate(function):
        def compute_in(project, allowed_cabinets, *args, **kwargs):
            with project_scope(project, allowed_cabinets):
                return function(*args, **kwargs)

        compute_in.__qualname__ = function.__qualname__
        cached = st.cache_data(**options)(compute_in)

        @wraps(function)
        def run(*args, **kwargs):
            return cached(current_project(), cabinet_scope(), *args, **kwargs)

        run.clear = cached.clear
        return run

    return decorate


@_project_cache(ttl=300, max_entries=6, show_spinner="Загружаю данные…")
def loaded(date_from: date, date_to: date, cabinet_ids: tuple[int, ...], version: str = ""):
    """The raw data (pnl.data.load: the period plus the year before it) read once for every view of the
    period: the P&L, the day-by-day charts and each product card. Before, each of them and every new
    card read the whole year again from the database."""
    from pnl.data import load
    return load(date_from, date_to, list(cabinet_ids))


@_project_cache(ttl=300, show_spinner="Считаю…")
def calc(date_from: date, date_to: date, cabinet_ids: tuple[int, ...], version: str = ""):
    """version changes whenever a load finishes, so new data is never hidden by the cache."""
    return compute(loaded(date_from, date_to, cabinet_ids, version))


@_project_cache(ttl=300, show_spinner="Считаю по дням…")
def daily_for(date_from: date, date_to: date, cabinet_ids: tuple[int, ...], cabinet_id: int, sku: str,
              version: str = "") -> pd.DataFrame:
    """One product by day (pnl.engine.daily) for its card, from the data already read for the page."""
    from pnl.engine import daily
    return daily(loaded(date_from, date_to, cabinet_ids, version), cabinet_id, sku)


@_project_cache(ttl=300, show_spinner="Считаю по дням…")
def daily_totals_for(date_from: date, date_to: date, cabinet_ids: tuple[int, ...], version: str = "") -> pd.DataFrame:
    """All products of the cabinets by day (pnl.engine.daily_totals): orders and ads."""
    from pnl.engine import daily_totals
    return daily_totals(loaded(date_from, date_to, cabinet_ids, version))


@_project_cache(ttl=300, show_spinner="Считаю по дням…")
def daily_results_for(date_from: date, date_to: date, cabinet_ids: tuple[int, ...], version: str = "") -> pd.DataFrame:
    """Each cabinet by day (pnl.engine.daily_results): money lines and the result before taxes."""
    from pnl.engine import daily_results
    return daily_results(loaded(date_from, date_to, cabinet_ids, version))


@_project_cache(ttl=300, show_spinner="Считаю рекламу по дням…")
def ads_daily_for(date_from: date, date_to: date, cabinet_ids: tuple[int, ...], version: str = "") -> pd.DataFrame:
    """Ads and orders per cabinet, day and product (pnl.engine.ads_daily)."""
    from pnl.engine import ads_daily
    return ads_daily(loaded(date_from, date_to, cabinet_ids, version))


def data_changed():
    """Call after edits (cost, fixed costs, settings) so pages recalculate."""
    loaded.clear()
    calc.clear()
    daily_for.clear()
    daily_totals_for.clear()
    daily_results_for.clear()
    ads_daily_for.clear()


def result_for(f: Filters):
    return calc(f.date_from, f.date_to, tuple(sorted(f.cabinet_ids)), data_version())


def data_version() -> str:
    with session() as s:
        n, last = s.execute(select(func.count(SyncRun.id), func.max(SyncRun.finished_at))).one()
    return f"{n}:{last}"


def with_names(facts: pd.DataFrame, cabinets: pd.DataFrame, products: pd.DataFrame) -> pd.DataFrame:
    df = facts.merge(cabinets[["id", "name", "marketplace"]].rename(columns={"id": "cabinet_id", "name": "cabinet"}),
                     on="cabinet_id", how="left")
    if not products.empty:
        p = products.copy()
        p["sku"] = p["sku"].astype(str)
        df = df.merge(p[["cabinet_id", "sku", "article", "name"]], on=["cabinet_id", "sku"], how="left")
    else:
        df["article"], df["name"] = "", ""
    df["article"] = df["article"].fillna("")
    df["name"] = df["name"].fillna("")
    df.loc[df["sku"] == NO_SKU, "name"] = "Без привязки к товару (общие расходы МП)"
    return df


def hide_cogs_columns(df: pd.DataFrame) -> pd.DataFrame:
    acc = st.session_state.get("access")
    if acc and acc.hide_cogs:
        drop = [c for c in df.columns if "ебестоим" in str(c) or c in ("cogs", "cost", "roi", "ROI")]
        return df.drop(columns=drop)
    return df


__all__ = ["rub", "pct", "num", "require_access", "access", "period_filters", "result_for",
           "with_names", "summarize", "data_changed", "cabinets_df", "cabinet_label", "MP_NAMES",
           "hide_cogs_columns", "new_share_token", "hash_token", "Filters", "daily_for", "data_version"]
