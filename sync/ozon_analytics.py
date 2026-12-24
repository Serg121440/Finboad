"""One connection and one active Ozon Analytics request for the current project."""

import hashlib
import hmac
import re
import secrets
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import select

from core.db import LEGACY_PROJECT, current_project, project_scope, session
from core.models import Cabinet, OzonAnalyticsSync, now_msk
from sync.store import upsert_ozon_order_totals

SELLERS = ("181414", "230622")
API_PATH = "/api/ozon-analytics"
ACTIVE = {"waiting", "running"}
TIMEOUT = timedelta(minutes=5)
HEARTBEAT = timedelta(seconds=90)
ERRORS = {
    "expired": "Загрузчик не завершил запрос. Запустите обновление ещё раз.",
    "ozon_login": "Ozon запросил повторный вход в свою учётную запись в браузере загрузчика.",
    "ozon_data": "Ozon не вернул полные данные по двум кабинетам. Попробуйте обновить позже.",
    "browser": "Загрузчик не смог открыть браузер Ozon. Проверьте Chrome на Mac.",
}


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _lock(s) -> OzonAnalyticsSync | None:
    return s.get(OzonAnalyticsSync, 1, populate_existing=True, with_for_update=True)


def _cabinets(s) -> dict[str, int]:
    rows = s.execute(select(Cabinet.external_id, Cabinet.id).where(
        Cabinet.marketplace == "ozon", Cabinet.active.is_(True), Cabinet.external_id.in_(SELLERS),
    )).all()
    if len(rows) != len(SELLERS) or {seller for seller, _ in rows} != set(SELLERS):
        raise ValueError("В проекте должны быть подключены оба кабинета Ozon: KMSsport и Перфетто.")
    return dict(rows)


def _expire(row, now) -> None:
    if row and row.status in ACTIVE and now - row.updated_at >= TIMEOUT:
        row.status, row.error, row.updated_at = "error", "expired", now


def connection() -> OzonAnalyticsSync | None:
    if current_project() != LEGACY_PROJECT:
        return None
    with session() as s:
        row = s.get(OzonAnalyticsSync, 1)
        # A stale status can be shown without locking the table every time the page polls.
        if row and row.status in ACTIVE and now_msk() - row.updated_at >= TIMEOUT:
            row = _lock(s)
            _expire(row, now_msk())
        return row


def connect() -> str:
    if current_project() != LEGACY_PROJECT:
        raise ValueError("Загрузчик привязан к текущему проекту.")
    token = secrets.token_urlsafe(32)
    with session() as s:
        _cabinets(s)
        row = _lock(s)
        if row is None:
            s.add(OzonAnalyticsSync(id=1, token_hash=_digest(token)))
        else:
            row.token_hash, row.last_seen_at = _digest(token), None
            row.status, row.job_id, row.error, row.updated_at = "idle", None, None, now_msk()
    return token


def enqueue(start: date, end: date) -> None:
    now = now_msk()
    end = min(end, now.date() - timedelta(days=1))
    if start > end or (end - start).days >= 366:
        raise ValueError("Выберите период до вчерашнего дня включительно, не более года.")
    if current_project() != LEGACY_PROJECT:
        raise ValueError("Загрузчик привязан к текущему проекту.")
    with session() as s:
        row = _lock(s)
        _expire(row, now)
        if not row or not row.last_seen_at or now - row.last_seen_at > HEARTBEAT:
            raise ValueError("Загрузчик Ozon не на связи. Проверьте, что Mac включён.")
        _cabinets(s)
        if row.status not in ACTIVE:
            row.job_id, row.date_from, row.date_to = uuid4().hex, start, end
            row.status, row.updated_at, row.error = "waiting", now, None


def _amounts(data, start: date, end: date) -> dict[date, Decimal]:
    days = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
    if not isinstance(data, dict) or set(data) != set(days):
        raise ValueError("Incomplete daily data")
    amounts = {}
    for day, value in data.items():
        if not isinstance(value, str) or not re.fullmatch(r"\d{1,16}(?:\.\d{1,2})?", value):
            raise ValueError("Invalid daily amount")
        amounts[date.fromisoformat(day)] = Decimal(value)
    return amounts


def worker(token: str, payload: dict) -> tuple[dict, int]:
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        return {}, 401
    with project_scope(LEGACY_PROJECT), session() as s:
        # Reject invalid keys before taking a write lock, then recheck after locking.
        row = s.get(OzonAnalyticsSync, 1)
        if not row or not hmac.compare_digest(_digest(token), row.token_hash):
            return {}, 401
        row = _lock(s)
        if not row or not hmac.compare_digest(_digest(token), row.token_hash):
            return {}, 401
        now = now_msk()
        row.last_seen_at = now
        _expire(row, now)
        if payload.get("action") == "poll":
            if row.status != "waiting":
                return {}, 200
            row.status, row.updated_at = "running", now
            return {"job": row.job_id, "start": row.date_from.isoformat(), "end": row.date_to.isoformat()}, 200
        if row.job_id != payload.get("job") or row.status != "running":
            return {}, 409
        if payload["action"] == "progress":
            row.updated_at = now
            return {}, 200
        error = payload.get("error")
        if isinstance(error, str) and error in ERRORS:
            row.status, row.error, row.updated_at = "error", error, now
            return {}, 200
        data = payload.get("amounts")
        try:
            if not isinstance(data, dict) or set(data) != set(SELLERS):
                raise ValueError("Invalid cabinet set")
            amounts = {seller: _amounts(data[seller], row.date_from, row.date_to) for seller in SELLERS}
            cabinets = _cabinets(s)
        except ValueError:
            row.status, row.error, row.updated_at = "error", "ozon_data", now
            return {}, 422
        for seller in SELLERS:
            upsert_ozon_order_totals(s, cabinets[seller], "analytics", amounts[seller])
        row.status, row.updated_at = "done", now
        return {}, 200
