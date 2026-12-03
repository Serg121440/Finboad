import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
# Tests run on a throwaway SQLite file, never on the production database.
os.environ["DATABASE_URL"] = "sqlite:///" + os.path.join(ROOT, "tests", "private", "test.db")
os.environ.setdefault("APP_SECRET", "test-secret")


@pytest.fixture(autouse=True)
def _legacy_project_scope():
    from core.db import LEGACY_PROJECT, project_scope

    with project_scope(LEGACY_PROJECT):
        yield
