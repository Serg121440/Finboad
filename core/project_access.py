"""Project membership, account moderation, and subscription access."""

from dataclasses import dataclass
from datetime import date, timedelta
from hashlib import sha256
import json
import re
from secrets import token_urlsafe

from sqlalchemy import Boolean, Column, Date, DateTime, ForeignKey, String, Text, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from core import config
from core.accounts import ENV_ADMIN, Account, admin_session_token, identity
from core.db import AccountBase, LEGACY_PROJECT, account_session, project_scope, session
from core.models import Cabinet, now_msk

TEAM_LIMIT = 5
INVITATION_DAYS = 7


class Membership(AccountBase):
    __tablename__ = "fb_membership"

    project_id = Column(String(32), primary_key=True)
    account_id = Column(String(32), ForeignKey(Account.id), primary_key=True, index=True)
    # NULL allows all cabinets, including future ones. Explicit grants include the
    # creation timestamp so a reused SQLite cabinet ID cannot inherit access.
    cabinet_grants = Column(Text)
    upload = Column(Boolean, nullable=False, default=False)
    settings = Column(Boolean, nullable=False, default=False)
    accepted_at = Column(DateTime)
    display_name = Column(String(100))


class TeamLock(AccountBase):
    __tablename__ = "fb_team_lock"

    project_id = Column(String(32), primary_key=True)


class TeamInvitation(AccountBase):
    __tablename__ = "fb_team_invitation"

    token_hash = Column(String(64), primary_key=True)
    project_id = Column(String(32), nullable=False, index=True)
    expires_at = Column(DateTime, nullable=False)
    cabinet_grants = Column(Text)
    upload = Column(Boolean, nullable=False, default=False)
    settings = Column(Boolean, nullable=False, default=False)
    display_name = Column(String(100))


class ProjectPlan(AccountBase):
    __tablename__ = "fb_project_plan"

    project_id = Column(String(32), ForeignKey(Account.id), primary_key=True)
    kind = Column(String(10), nullable=False)
    until = Column(Date, nullable=False)


@dataclass(frozen=True)
class Plan:
    kind: str = "free"
    until: date | None = None

    @property
    def active(self) -> bool:
        return self.until is None or self.until >= now_msk().date()


@dataclass(frozen=True)
class Project:
    id: str
    name: str
    membership: Membership | None = None
    plan: Plan = Plan()


def _plan(row: ProjectPlan | None) -> Plan:
    return Plan(row.kind, row.until) if row else Plan()


def project(project_id: str) -> Project | None:
    if project_id == LEGACY_PROJECT:
        return Project(LEGACY_PROJECT, "Текущий проект")
    with account_session() as s:
        owner = s.get(Account, project_id)
        if owner is None:
            return None
        return Project(owner.id, owner.project_name, plan=_plan(s.get(ProjectPlan, owner.id)))


def active_projects() -> list[str]:
    with account_session() as s:
        return list(s.scalars(select(Account.id).outerjoin(ProjectPlan).where(
            or_(ProjectPlan.until.is_(None), ProjectPlan.until >= now_msk().date()))))


def for_account(account_id: str, project_id: str) -> Project | None:
    if project_id == account_id:
        return project(project_id)
    with account_session() as s:
        member = s.get(Membership, (project_id, account_id))
        if member is None or member.accepted_at is None:
            return None
        if project_id == LEGACY_PROJECT:
            return Project(project_id, "Текущий проект", member)
        owner = s.get(Account, project_id)
        if owner is None:
            return None
        return Project(project_id, owner.project_name, member, _plan(s.get(ProjectPlan, project_id)))


def invitations_and_projects(account_id: str) -> list[Project]:
    with account_session() as s:
        return [Project(member.project_id, name or "Текущий проект", member, _plan(plan))
                for member, name, plan in s.execute(
                    select(Membership, Account.project_name, ProjectPlan)
                    .outerjoin(Account, Account.id == Membership.project_id)
                    .outerjoin(ProjectPlan, ProjectPlan.project_id == Membership.project_id)
                    .where(Membership.account_id == account_id)
                    .order_by(Account.project_name, Membership.project_id))]


def accept(project_id: str, account_id: str) -> None:
    with account_session() as s:
        member = s.get(Membership, (project_id, account_id), with_for_update=True)
        if member is None:
            raise ValueError("Приглашение больше не действует.")
        if member.accepted_at is None:
            member.accepted_at = now_msk()


def _require_owner(project_id: str, owner_id: str | None) -> None:
    # The existing project authenticates with its own owner password.
    if project_id != (owner_id or LEGACY_PROJECT):
        raise PermissionError("Только владелец проекта управляет командой.")


def team(project_id: str, owner_id: str | None) -> list[tuple[Membership | TeamInvitation, str]]:
    _require_owner(project_id, owner_id)
    with account_session() as s:
        members = list(s.execute(select(Membership, Account.login).join(Account)
                                 .where(Membership.project_id == project_id).order_by(Account.login)))
        invites = s.scalars(select(TeamInvitation).where(
            TeamInvitation.project_id == project_id, TeamInvitation.expires_at > now_msk()
        ).order_by(TeamInvitation.expires_at))
        return members + [(invitation, "") for invitation in invites]


def _cabinet_stamps(project_id: str, ids: list[int]) -> dict[str, str]:
    with project_scope(project_id), session() as s:
        return {str(cid): str(created) for cid, created in s.execute(
            select(Cabinet.id, Cabinet.created_at).where(Cabinet.id.in_(ids)))}


def permitted_cabinets(member: Membership | TeamInvitation) -> list[int] | None:
    if member.cabinet_grants is None:
        return None
    granted = json.loads(member.cabinet_grants)
    current = _cabinet_stamps(member.project_id, [int(cid) for cid in granted])
    return sorted(int(cid) for cid, stamp in current.items() if stamp == granted.get(cid))


def _grants(project_id: str, ids: list[int] | None, settings: bool) -> str | None:
    if ids is None:
        return None
    if settings:
        raise ValueError("Для редактирования настроек нужен доступ ко всем кабинетам.")
    if not ids:
        raise ValueError("Выберите хотя бы один кабинет.")
    stamps = _cabinet_stamps(project_id, ids)
    if len(stamps) != len(set(ids)):
        raise ValueError("Список кабинетов изменился. Выберите доступные кабинеты ещё раз.")
    return json.dumps(stamps)


def _lock_team(s: Session, project_id: str) -> None:
    # Serialize seat changes even before the project has any members. The insert
    # starts the write transaction on SQLite, whose SELECT has no FOR UPDATE.
    insert = pg_insert if s.get_bind().dialect.name == "postgresql" else sqlite_insert
    s.execute(insert(TeamLock).values(project_id=project_id).on_conflict_do_nothing())
    s.get(TeamLock, project_id, with_for_update=True)


def _seat_count(s: Session, project_id: str) -> int:
    members = select(func.count()).select_from(Membership).where(Membership.project_id == project_id)
    pending = select(func.count()).select_from(TeamInvitation).where(
        TeamInvitation.project_id == project_id, TeamInvitation.expires_at > now_msk())
    return s.scalar(select(members.scalar_subquery() + pending.scalar_subquery()))


def _invitation_digest(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def valid_invite_token(token: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{43}", token))


def _display_name(value: str) -> str:
    name = value.strip()
    if len(name) > 100:
        raise ValueError("Имя должно содержать до 100 символов.")
    return name


def invite(project_id: str, owner_id: str | None, ids: list[int] | None,
           *, upload: bool, settings: bool, display_name: str = "") -> tuple[str, str]:
    _require_owner(project_id, owner_id)
    name = _display_name(display_name)
    grants = _grants(project_id, ids, settings)
    target = project(project_id)
    if target is None or not target.plan.active:
        raise ValueError("Доступ к проекту истёк.")
    token = token_urlsafe(32)
    digest = _invitation_digest(token)
    with account_session() as s:
        _lock_team(s, project_id)
        s.execute(delete(TeamInvitation).where(
            TeamInvitation.project_id == project_id, TeamInvitation.expires_at <= now_msk()))
        if _seat_count(s, project_id) >= TEAM_LIMIT:
            raise ValueError("В проект можно пригласить до пяти коллег. Освободите место в команде.")
        s.add(TeamInvitation(project_id=project_id, token_hash=digest,
                             expires_at=now_msk() + timedelta(days=INVITATION_DAYS),
                             cabinet_grants=grants, upload=upload, settings=settings, display_name=name))
    return digest, token


def accept_invite(token: str, account_id: str) -> str:
    message = "Приглашение истекло или было отозвано. Попросите владельца отправить новое."
    if not valid_invite_token(token):
        raise ValueError(message)
    digest = _invitation_digest(token)
    with account_session() as s:
        # Find the project before locking its seats. Re-read after locking in case
        # another session revoked or used the invitation while we were waiting.
        project_id = s.scalar(select(TeamInvitation.project_id).where(TeamInvitation.token_hash == digest))
        if project_id is None:
            raise ValueError(message)
        _lock_team(s, project_id)
        invitation = s.get(TeamInvitation, digest, with_for_update=True)
        if invitation is None or invitation.expires_at <= now_msk():
            raise ValueError(message)
        account = s.get(Account, account_id)
        if account is None or account.blocked_at:
            raise ValueError("Войдите в Finboard, чтобы принять приглашение.")
        if account.id == project_id:
            raise ValueError("У владельца уже есть полный доступ к проекту.")
        if s.get(Membership, (project_id, account_id)) is not None:
            raise ValueError("Вы уже в команде проекта.")
        s.add(Membership(project_id=project_id, account_id=account_id, accepted_at=now_msk(),
                         cabinet_grants=invitation.cabinet_grants, upload=invitation.upload,
                         settings=invitation.settings, display_name=invitation.display_name))
        s.delete(invitation)
    return project_id


def update_invite(project_id: str, owner_id: str | None, invite_id: str, ids: list[int] | None,
                  *, upload: bool, settings: bool, display_name: str | None = None) -> None:
    _require_owner(project_id, owner_id)
    grants = _grants(project_id, ids, settings)
    with account_session() as s:
        invitation = s.get(TeamInvitation, invite_id, with_for_update=True)
        if invitation is None or invitation.project_id != project_id or invitation.expires_at <= now_msk():
            raise ValueError("Приглашение больше не действует. Обновите список команды.")
        invitation.cabinet_grants, invitation.upload, invitation.settings = grants, upload, settings
        if display_name is not None:
            invitation.display_name = _display_name(display_name)


def revoke_invite(project_id: str, owner_id: str | None, invite_id: str) -> None:
    _require_owner(project_id, owner_id)
    with account_session() as s:
        _lock_team(s, project_id)
        invitation = s.get(TeamInvitation, invite_id, with_for_update=True)
        if invitation and invitation.project_id == project_id:
            s.delete(invitation)
        else:
            raise ValueError("Приглашение уже принято или отозвано. Обновите список команды.")


def update_member(project_id: str, owner_id: str | None, account_id: str, ids: list[int] | None,
                  *, upload: bool, settings: bool, display_name: str | None = None) -> None:
    _require_owner(project_id, owner_id)
    grants = _grants(project_id, ids, settings)
    with account_session() as s:
        member = s.get(Membership, (project_id, account_id), with_for_update=True)
        if member is None:
            raise ValueError("Доступ этого участника уже отозван.")
        member.cabinet_grants, member.upload, member.settings = grants, upload, settings
        if display_name is not None:
            member.display_name = _display_name(display_name)


def revoke(project_id: str, owner_id: str | None, account_id: str) -> None:
    _require_owner(project_id, owner_id)
    with account_session() as s:
        _lock_team(s, project_id)
        member = s.get(Membership, (project_id, account_id), with_for_update=True)
        if member:
            s.delete(member)


def is_admin(account_id: str) -> bool:
    return bool(account_id and account_id == config.PLATFORM_ADMIN_ACCOUNT_ID)


def _require_admin(actor_id: str) -> None:
    if actor_id == ENV_ADMIN and admin_session_token():
        return
    if not is_admin(actor_id) or identity(actor_id) is None:
        raise PermissionError("Требуются права администратора Finboard.")


def registry(actor_id: str) -> list[tuple[Account, Plan]]:
    _require_admin(actor_id)
    with account_session() as s:
        return [(account, _plan(plan)) for account, plan in s.execute(
            select(Account, ProjectPlan).outerjoin(ProjectPlan).order_by(Account.login))]


def _locked_account(s: Session, account_id: str) -> Account:
    account = s.get(Account, account_id, with_for_update=True)
    if account is None:
        raise ValueError("Аккаунт не найден.")
    return account


def set_blocked(actor_id: str, account_id: str, blocked: bool) -> None:
    _require_admin(actor_id)
    if actor_id == account_id:
        raise ValueError("Свой аккаунт заблокировать нельзя.")
    with account_session() as s:
        account = _locked_account(s, account_id)
        if blocked != bool(account.blocked_at):
            account.blocked_at = now_msk() if blocked else None
            account.login_version = (account.login_version or 0) + 1


def set_paid_until(actor_id: str, project_id: str, until: date | None) -> None:
    _require_admin(actor_id)
    with account_session() as s:
        _locked_account(s, project_id)
        plan = s.get(ProjectPlan, project_id)
        if until is None:
            if plan:
                s.delete(plan)
        elif plan:
            plan.kind, plan.until = "paid", until
        else:
            s.add(ProjectPlan(project_id=project_id, kind="paid", until=until))
