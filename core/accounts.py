"""Login registry. Marketplace data lives in the account's separate workspace."""

import hmac
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import pbkdf2_hmac, sha256
import re
from secrets import token_bytes
from uuid import uuid4

from sqlalchemy import Column, DateTime, Integer, String, select
from sqlalchemy.exc import IntegrityError

from core import config
from core.db import AccountBase, account_session, provision_project
from core.models import now_msk

PASSWORD_ITERATIONS = 600_000
ENV_ADMIN = "env-admin"


class Account(AccountBase):
    __tablename__ = "fb_account"

    id = Column(String(32), primary_key=True)
    login = Column(String(128), nullable=False, unique=True)
    project_name = Column(String(100), nullable=False)
    password_salt = Column(String(32), nullable=False)
    password_digest = Column(String(64), nullable=False)
    failed_attempts = Column(Integer, nullable=False, default=0)
    locked_until = Column(DateTime(timezone=True))
    created_at = Column(DateTime, default=now_msk)
    blocked_at = Column(DateTime)
    login_version = Column(Integer, default=0)


@dataclass(frozen=True)
class Identity:
    project_id: str
    name: str
    login_version: int = 0


def _identity(account: Account) -> Identity:
    return Identity(account.id, account.project_name, account.login_version or 0)


class DuplicateLogin(ValueError):
    pass


def _digest(password: str, salt: bytes) -> str:
    return pbkdf2_hmac("sha256", password.encode(), salt, PASSWORD_ITERATIONS).hex()


def register(login: str, password: str, project_name: str) -> Identity:
    from core.project_access import ProjectPlan

    login, project_name = login.strip().casefold(), project_name.strip()
    if not re.fullmatch(r"[\w.@+-]{3,128}", login):
        raise ValueError("Логин должен содержать от 3 до 128 символов без пробелов.")
    if not 1 <= len(project_name) <= 100:
        raise ValueError("Введите название проекта (до 100 символов).")
    if not 12 <= len(password) <= 256:
        raise ValueError("Пароль должен содержать от 12 до 256 символов.")
    project_id = uuid4().hex
    salt = token_bytes(16)
    with account_session() as s:
        s.add(Account(id=project_id, login=login, project_name=project_name,
                      password_salt=salt.hex(), password_digest=_digest(password, salt)))
        try:
            s.flush()
        except IntegrityError as e:
            raise DuplicateLogin("Логин уже занят.") from e
        provision_project(project_id, s.connection())
        if config.TRIAL_DAYS:
            s.add(ProjectPlan(project_id=project_id, kind="trial",
                              until=now_msk().date() + timedelta(days=config.TRIAL_DAYS - 1)))
    return Identity(project_id, project_name)


def admin_session_token() -> str | None:
    if not config.ADMIN_LOGIN or len(config.ADMIN_PASSWORD) < 16:
        return None
    return hmac.new(config.ADMIN_PASSWORD.encode(), f"finboard:admin:{config.ADMIN_LOGIN}".encode(), sha256).hexdigest()


def authenticate_admin(login: str, password: str) -> str | None:
    token = admin_session_token()
    if token and hmac.compare_digest(login.strip().casefold().encode(), config.ADMIN_LOGIN.casefold().encode()):
        if hmac.compare_digest(password.encode(), config.ADMIN_PASSWORD.encode()):
            return token
    return None


def authenticate(login: str, password: str) -> Identity | None:
    if len(login) > 128 or len(password) > 256:
        return None
    with account_session() as s:
        account = s.scalar(select(Account).where(Account.login == login.strip().casefold()).with_for_update())
        now = datetime.now(timezone.utc)
        if account and account.locked_until:
            locked_until = account.locked_until
            if locked_until.tzinfo is None:  # SQLite returns a naive timestamp.
                locked_until = locked_until.replace(tzinfo=timezone.utc)
            if locked_until > now:
                return None
            account.failed_attempts = 0
            account.locked_until = None
        salt = bytes.fromhex(account.password_salt) if account else bytes(16)
        digest = _digest(password, salt)
        if account is None or account.blocked_at:
            return None
        if not hmac.compare_digest(account.password_digest, digest):
            account.failed_attempts += 1
            if account.failed_attempts >= 8:
                account.locked_until = now + timedelta(minutes=10)
            return None
        account.failed_attempts = 0
        return _identity(account)


def identity(account_id: str) -> Identity | None:
    with account_session() as s:
        account = s.get(Account, account_id)
        return _identity(account) if account and not account.blocked_at else None


def registered_projects() -> list[str]:
    with account_session() as s:
        return list(s.scalars(select(Account.id)))
