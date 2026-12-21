"""SSO sign-in against a mock OpenID provider (tests/oidc_provider.py),
with the app running in its own process."""
import os
import sqlite3
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
import pytest

from helpers import running_app, running_provider


@pytest.fixture(scope="module")
def mode_file(tmp_path_factory):
    path = tmp_path_factory.mktemp("sso") / "mode"
    path.write_text("good")
    return str(path)


@pytest.fixture(scope="module")
def issuer(mode_file):
    with running_provider(mode_file) as url:
        yield url


def sso_env(issuer, **extra):
    return {
        "CELLAR_OIDC_ENABLED": "true",
        "CELLAR_OIDC_ISSUER": issuer,
        "CELLAR_OIDC_CLIENT_ID": "beerkeeper",
        "CELLAR_OIDC_CLIENT_SECRET": "s3cret-client",
        **extra,
    }


@pytest.fixture(scope="module")
def app(issuer, tmp_path_factory):
    data_dir = str(tmp_path_factory.mktemp("sso-app"))
    with running_app(data_dir, sso_env(issuer)) as (base, log_path):
        yield base, log_path, data_dir


def sign_in(base, mode_file, mode, forge_state=False):
    """Runs the whole login. Returns (where the callback sent the browser,
    the /api/auth/me response afterwards)."""
    with open(mode_file, "w") as f:
        f.write(mode)
    with httpx.Client(follow_redirects=False, timeout=20) as browser:
        to_provider = browser.get(base + "/api/auth/oidc/login").headers["location"]
        callback = httpx.get(to_provider, follow_redirects=False).headers["location"]
        if forge_state:
            parts = urlparse(callback)
            query = {k: v[0] for k, v in parse_qs(parts.query).items()}
            query["state"] = "forged"
            callback = parts._replace(query=urlencode(query)).geturl()
        landing = browser.get(callback).headers.get("location", "")
        return landing, browser.get(base + "/api/auth/me")


def test_good_sign_in(app, mode_file):
    base, _, _ = app
    landing, me = sign_in(base, mode_file, "good")
    assert landing.endswith("/#/oidc-callback")
    assert me.status_code == 200
    assert me.json()["display_name"] == "Mary-Jane Watson"
    assert me.json()["email"] == "mj@example.com"


@pytest.mark.parametrize("mode", ["badsig", "wrong_aud", "wrong_nonce", "hs256_pubkey"])
def test_bad_tokens_are_rejected(app, mode_file, mode):
    base, _, _ = app
    landing, me = sign_in(base, mode_file, mode)
    assert "oidc_error=" in landing
    assert me.status_code == 401


def test_a_forged_state_is_rejected(app, mode_file):
    base, _, _ = app
    landing, me = sign_in(base, mode_file, "good", forge_state=True)
    assert "oidc_error=" in landing
    assert me.status_code == 401


def test_an_unverified_email_isnt_stored(app, mode_file):
    base, log_path, _ = app
    _, me = sign_in(base, mode_file, "unverified")
    assert me.json()["email"].endswith("@no-reply.beerkeeper.internal")
    assert "CELLAR_OIDC_TRUST_EMAIL" in open(log_path).read()


def test_email_verified_sent_as_a_string(app, mode_file):
    base, _, _ = app
    _, me = sign_in(base, mode_file, "string_true")
    assert me.json()["email"] == "stringtrue@example.com"
    _, me = sign_in(base, mode_file, "string_false")
    assert me.json()["email"].endswith("@no-reply.beerkeeper.internal")


def _forget_sso_user(data_dir, subject):
    con = sqlite3.connect(os.path.join(data_dir, "cellar.db"))
    con.execute("DELETE FROM users WHERE oidc_subject = ?", (subject,))
    con.commit()
    con.close()


def test_an_unverified_email_never_links_to_a_local_account(app, mode_file):
    base, _, data_dir = app
    _forget_sso_user(data_dir, "user-456")
    httpx.post(base + "/api/auth/register", json={"username": "localvictim", "email": "victim@example.com", "password": "local-password"})
    _, me = sign_in(base, mode_file, "unverified")
    assert me.json()["username"] != "localvictim"


def test_trusting_the_providers_email(issuer, mode_file, tmp_path):
    with running_app(str(tmp_path), sso_env(issuer, CELLAR_OIDC_TRUST_EMAIL="true")) as (base, _):
        _, me = sign_in(base, mode_file, "unverified")
        assert me.json()["email"] == "victim@example.com"

        # ...and linking to a local account with the same address.
        _forget_sso_user(str(tmp_path), "user-456")
        httpx.post(base + "/api/auth/register", json={"username": "linkme", "email": "victim@example.com", "password": "local-password"})
        _, me = sign_in(base, mode_file, "unverified")
        assert me.json()["username"] == "linkme"
