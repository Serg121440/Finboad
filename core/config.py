"""Finboard v2 settings, read from environment variables (relaxdev panel or local .env)."""

import os
from dotenv import load_dotenv

load_dotenv()

# Empty DATABASE_URL = local SQLite file (development only).
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
SQLITE_URL = "sqlite:///finboard.db"

# Master key for encrypting marketplace API keys stored in the database.
APP_SECRET = os.getenv("APP_SECRET", "")

# Owner login. Empty = no password (only for local runs).
OWNER_PASSWORD = os.getenv("OWNER_PASSWORD", "")

PLATFORM_ADMIN_ACCOUNT_ID = os.getenv("PLATFORM_ADMIN_ACCOUNT_ID", "").strip()
ADMIN_LOGIN = os.getenv("ADMIN_LOGIN", "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
TRIAL_DAYS = max(0, int(os.getenv("FINBOARD_TRIAL_DAYS") or "0"))

TIMEZONE = os.getenv("SCHEDULER_TIMEZONE", "Europe/Moscow")
SYNC_HOUR = int(os.getenv("SYNC_HOUR", "6"))
