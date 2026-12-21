"""Sessions, CSRF, rate limits, passwords and reset links."""
import codecs
import time

from app import models
from app.database import SessionLocal
from app.routers import auth as auth_router

from conftest import make_client

NEW_ENTRY = {"beer": {"name": "Session Stout", "new_brewery_name": "Session Brewing"}}


def test_changes_need_the_csrf_token(new_account):
    a = new_account("csrf")
    assert a.client.post("/api/cellar", json=NEW_ENTRY).status_code == 403
    assert a.client.post("/api/cellar", json=NEW_ENTRY, headers=a.headers).status_code == 200


def test_a_browser_added_authorization_header_doesnt_skip_csrf(new_account):
    """Browsers add cached HTTP Basic credentials on their own, so a
    cookie session with one still needs the CSRF token."""
    a = new_account("basic")
    r = a.client.post("/api/cellar", json=NEW_ENTRY, headers={"Authorization": "Basic dXNlcjpwYXNz"})
    assert r.status_code == 403


def test_bearer_only_clients_dont_need_csrf(new_account):
    a = new_account("bearer")
    token = make_client().post("/api/auth/login", data={"username": a.username, "password": a.password}).json()["access_token"]
    r = make_client().post("/api/cellar", json=NEW_ENTRY, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text


def test_login_limit_holds_against_forged_forwarded_for(new_account):
    """Behind a proxy that appends to X-Forwarded-For, only the last entry
    is the proxy's own; anything before it is the client's to make up."""
    a = new_account("ratelimit")
    codes = [
        make_client().post(
            "/api/auth/login",
            data={"username": a.username, "password": "wrong"},
            headers={"X-Forwarded-For": f"10.9.9.{n}, 203.0.113.7"},
        ).status_code
        for n in range(14)
    ]
    assert 429 in codes


def test_password_change_invalidates_older_tokens(new_account):
    a = new_account("pwchange")
    old = make_client().post("/api/auth/login", data={"username": a.username, "password": a.password}).json()["access_token"]
    time.sleep(1.1)  # tokens carry whole-second timestamps
    r = a.client.post("/api/auth/change-password", json={"current_password": a.password, "new_password": "second-password"}, headers=a.headers)
    assert r.status_code == 200, r.text
    assert make_client().get("/api/auth/me", headers={"Authorization": f"Bearer {old}"}).status_code == 401
    assert a.client.get("/api/auth/me").status_code == 200


def _reset_link_for(account) -> str:
    db = SessionLocal()
    user = db.query(models.User).filter_by(username=account.username).first()
    raw = auth_router._create_reset_token(db, user)
    db.close()
    return raw


def _reset_link_works(raw: str) -> bool:
    r = make_client().post("/api/auth/reset-password", json={"token": raw, "new_password": "attacker-password"})
    return r.status_code == 200


def test_reset_link_works_once(new_account):
    a = new_account("resetonce")
    raw = _reset_link_for(a)
    assert _reset_link_works(raw)
    assert not _reset_link_works(raw)


def test_reset_link_dies_when_the_password_changes(new_account):
    a = new_account("resetchange")
    raw = _reset_link_for(a)
    a.client.post("/api/auth/change-password", json={"current_password": a.password, "new_password": "second-password"}, headers=a.headers)
    assert not _reset_link_works(raw)


def test_reset_link_dies_when_an_admin_resets_the_password(admin, new_account):
    a = new_account("resetadmin")
    raw = _reset_link_for(a)
    admin.client.post(f"/api/admin/users/{a.id}/reset-password", json={"new_password": "admin-chosen-pw"}, headers=admin.headers)
    assert not _reset_link_works(raw)


def test_reset_link_dies_when_the_email_changes(new_account):
    a = new_account("resetemail")
    raw = _reset_link_for(a)
    r = a.client.patch("/api/account", json={"email": f"new-{a.email}", "current_password": a.password}, headers=a.headers)
    assert r.status_code == 200, r.text
    assert not _reset_link_works(raw)


def test_multipart_charset_from_the_client_is_ignored(monkeypatch):
    """Starlette before 1.11 looked up whatever charset a multipart request
    named, which an anonymous login request could use to grow a cache or
    block the server."""
    seen = []
    real_lookup = codecs.lookup
    monkeypatch.setattr(codecs, "lookup", lambda name: (seen.append(name), real_lookup(name))[1])
    body = (
        b'--b\r\nContent-Disposition: form-data; name="username"\r\n\r\nx\r\n'
        b'--b\r\nContent-Disposition: form-data; name="password"\r\n\r\ny\r\n--b--\r\n'
    )
    for n in range(3):
        make_client().post(
            "/api/auth/login",
            content=body,
            headers={"Content-Type": f"multipart/form-data; boundary=b; charset=attacker-{n}"},
        )
    assert not [name for name in seen if "attacker" in name]
