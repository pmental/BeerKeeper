"""Shared setup for the test suite.

The app reads its configuration from the environment when it's imported,
so this sets a throwaway data directory and settings first. Every test in
the run shares that one app and database: tests create their own users
with unique names rather than relying on a clean slate.

Tests that need different settings (SSO, a restart) start the app in a
separate process instead; see helpers.py.
"""
import atexit
import itertools
import os
import shutil
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_DATA_DIR = tempfile.mkdtemp(prefix="beerkeeper-tests-")
atexit.register(shutil.rmtree, _DATA_DIR, ignore_errors=True)

os.environ.update(
    CELLAR_DATA_DIR=_DATA_DIR,
    CELLAR_SECRET_KEY="test-suite-secret-key-0123456789abcdef",
    CELLAR_LOG_LEVEL="critical",
    CELLAR_TRUST_PROXY_HEADERS="true",
)

from fastapi.testclient import TestClient  # noqa: E402

from app import rate_limit  # noqa: E402
from app.main import app  # noqa: E402

_names = itertools.count(1)


@pytest.fixture(autouse=True)
def _fresh_rate_limits():
    """Each test starts with empty rate-limit buckets, so registrations
    and logins in one test don't count against the next."""
    rate_limit._buckets.clear()
    yield


def make_client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


class Account:
    """A registered user with a logged-in client."""

    def __init__(self, username: str, email: str, password: str):
        self.username = username
        self.email = email
        self.password = password
        self.client = make_client()
        r = self.client.post("/api/auth/register", json={"username": username, "email": email, "password": password})
        assert r.status_code == 200, r.text

    @property
    def headers(self) -> dict:
        return {"X-CSRF-Token": self.client.cookies.get("cellar_csrf")}

    @property
    def id(self) -> int:
        return self.client.get("/api/auth/me").json()["id"]


@pytest.fixture
def anon() -> TestClient:
    return make_client()


@pytest.fixture
def new_account():
    """Registers a fresh user with a unique name."""

    def make(prefix: str = "user", password: str = "first-password") -> Account:
        n = next(_names)
        return Account(f"{prefix}{n}", f"{prefix}{n}@example.com", password)

    return make


@pytest.fixture(scope="session", autouse=True)
def admin() -> Account:
    """The first account registered in the run, so an admin. Created
    before any test runs, so no other account can be first."""
    account = Account("admin0", "admin0@example.com", "admin-password")
    assert account.client.get("/api/auth/me").json()["is_admin"] is True
    return account
