"""Database engine and session.

PostgreSQL in production (relaxdev internal network, no TLS). If a PostgreSQL URL
is configured but unreachable we fail loudly instead of silently writing into a
throwaway SQLite file: data written there disappears on the next deploy.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
import re

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import NullPool
from sqlalchemy.schema import CreateSchema

from core import config

Base = declarative_base()
AccountBase = declarative_base()
LEGACY_PROJECT = "legacy"
_project = ContextVar("finboard_project", default=None)
_cabinet_scope = ContextVar("finboard_cabinet_scope", default=None)

# libpq rejects these, and the relaxdev database has no TLS at all.
_DROP_PARAMS = {"schema", "pgbouncer", "connect_timeout_ms", "sslmode", "ssl", "channel_binding"}


class DatabaseUnavailable(RuntimeError):
    pass


def _build_engine(raw_url: str):
    if not raw_url:
        return create_engine(config.SQLITE_URL, hide_parameters=True)
    url = make_url(raw_url)
    if url.get_dialect().name in ("postgresql", "postgres"):
        url = url.set(drivername="postgresql+psycopg2",
                      query={k: v for k, v in url.query.items() if k not in _DROP_PARAMS})
        return create_engine(url, hide_parameters=True, pool_pre_ping=True, pool_size=5,
                             connect_args={"connect_timeout": 5, "sslmode": "disable"})
    return create_engine(url, hide_parameters=True)


engine = _build_engine(config.DATABASE_URL)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def is_sqlite() -> bool:
    return engine.dialect.name == "sqlite"


@contextmanager
def project_scope(project: str, cabinet_ids: tuple[int, ...] | None = None):
    if project != LEGACY_PROJECT:
        _schema(project)  # Only identifiers issued by the account registry are valid.
    token = _project.set(project)
    cabinet_token = _cabinet_scope.set(cabinet_ids)
    try:
        yield
    finally:
        _cabinet_scope.reset(cabinet_token)
        _project.reset(token)


def current_project() -> str:
    project = _project.get()
    if project is None:
        raise RuntimeError("Marketplace data requires an authenticated project scope")
    return project


def cabinet_scope() -> tuple[int, ...] | None:
    return _cabinet_scope.get()


def _schema(project: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{32}", project):
        raise ValueError("Invalid project identifier")
    return f"fb_project_{project}"


@lru_cache(maxsize=32)
def _project_engine(base, project: str):
    if base.dialect.name == "postgresql":
        return base.execution_options(schema_translate_map={None: _schema(project)})
    root = Path(base.url.database).resolve()
    folder = root.with_name(f"{root.name}.projects")
    folder.mkdir(mode=0o700, exist_ok=True)
    return create_engine(base.url.set(database=str(folder / f"{project}.sqlite3")), poolclass=NullPool)


def project_engine():
    project = current_project()
    return engine if project == LEGACY_PROJECT else _project_engine(engine, project)


def _create_or_update_tables(conn, schema=None, metadata=Base.metadata):
    """create_all doesn't add columns to existing tables."""
    metadata.create_all(conn)
    insp = inspect(conn)
    quote = conn.dialect.identifier_preparer.quote
    for table in metadata.sorted_tables:
        have = {c["name"] for c in insp.get_columns(table.name, schema=schema)}
        qualified = f"{quote(schema)}.{quote(table.name)}" if schema else quote(table.name)
        for col in table.columns:
            if col.name not in have:
                ddl = col.type.compile(dialect=conn.dialect)
                conn.execute(text(f"ALTER TABLE {qualified} ADD COLUMN {quote(col.name)} {ddl}"))


def provision_project(project: str, account_connection):
    """Create a fresh workspace before the new account is committed."""
    schema = _schema(project)
    if is_sqlite():
        with _project_engine(engine, project).begin() as conn:
            Base.metadata.create_all(conn)
    else:
        account_connection.execute(CreateSchema(schema))
        account_connection.execution_options(schema_translate_map={None: schema})
        try:
            Base.metadata.create_all(account_connection)
        finally:
            account_connection.execution_options(schema_translate_map=None)


def init_db():
    """Initialize the existing workspace, account registry, and registered workspaces."""
    import core.models  # noqa: F401  (registers tables)
    import core.project_access  # noqa: F401
    from core.accounts import registered_projects
    try:
        with engine.begin() as conn:
            _create_or_update_tables(conn, metadata=AccountBase.metadata)
            _create_or_update_tables(conn)
        for project in registered_projects():
            with _project_engine(engine, project).begin() as conn:
                _create_or_update_tables(conn, None if is_sqlite() else _schema(project))
    except Exception as e:  # pragma: no cover - depends on infrastructure
        raise DatabaseUnavailable(str(e)) from e


@contextmanager
def _transaction(s):
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def account_session():
    return _transaction(SessionLocal())


def session():
    project = current_project()
    return _transaction(SessionLocal() if project == LEGACY_PROJECT else SessionLocal(bind=project_engine()))
