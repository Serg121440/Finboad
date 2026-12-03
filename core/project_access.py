"""Project membership, account moderation, and subscription access."""

from dataclasses import dataclass
from datetime import date
import json

from sqlalchemy import Boolean, Column, Date, DateTime, ForeignKey, String, Text, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core import config
from core.accounts import Account, identity
from core.db import AccountBase, LEGACY_PROJECT, account_session, project_scope, session
from core.models import Cabinet, now_msk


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

    @property
    def selected_cabinets(self) -> list[int] | None:
        return None if self.cabinet_grants is None else [int(k) for k in json.loads(self.cabinet_grants)]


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


def team(project_id: str, owner_id: str | None) -> list[tuple[Membership, str]]:
    _require_owner(project_id, owner_id)
    with account_session() as s:
        return list(s.execute(select(Membership, Account.login).join(Account)
                              .where(Membership.project_id == project_id).order_by(Account.login)))


def _cabinet_stamps(project_id: str, ids: list[int]) -> dict[str, str]:
    with project_scope(project_id), session() as s:
        return {str(cid): str(created) for cid, created in s.execute(
            select(Cabinet.id, Cabinet.created_at).where(Cabinet.id.in_(ids)))}


def permitted_cabinets(member: Membership) -> list[int] | None:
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


def invite(project_id: str, owner_id: str | None, login: str, ids: list[int] | None,
           *, upload: bool, settings: bool) -> None:
    _require_owner(project_id, owner_id)
    grants = _grants(project_id, ids, settings)
    with account_session() as s:
        recipient = s.scalar(select(Account).where(Account.login == login.strip().casefold()))
        if recipient is None or recipient.blocked_at:
            raise ValueError("Укажите логин действующего аккаунта Finboard.")
        if recipient.id == owner_id:
            raise ValueError("У владельца уже есть полный доступ к проекту.")
        s.add(Membership(project_id=project_id, account_id=recipient.id, cabinet_grants=grants,
                         upload=upload, settings=settings))
        try:
            s.flush()
        except IntegrityError as e:
            raise ValueError("Этот аккаунт уже приглашён в проект.") from e


def update_member(project_id: str, owner_id: str | None, account_id: str, ids: list[int] | None,
                  *, upload: bool, settings: bool) -> None:
    _require_owner(project_id, owner_id)
    grants = _grants(project_id, ids, settings)
    with account_session() as s:
        member = s.get(Membership, (project_id, account_id), with_for_update=True)
        if member is None:
            raise ValueError("Доступ этого участника уже отозван.")
        member.cabinet_grants, member.upload, member.settings = grants, upload, settings


def revoke(project_id: str, owner_id: str | None, account_id: str) -> None:
    _require_owner(project_id, owner_id)
    with account_session() as s:
        member = s.get(Membership, (project_id, account_id), with_for_update=True)
        if member:
            s.delete(member)


def is_admin(account_id: str) -> bool:
    return bool(account_id and account_id == config.PLATFORM_ADMIN_ACCOUNT_ID)


def _require_admin(actor_id: str) -> None:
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
