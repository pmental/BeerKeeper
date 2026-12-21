"""Sending email, and the drink-by reminder sweep."""
import datetime as dt
import socket
import threading

import pytest

from app import email as email_module
from app import models, notifications
from app.database import SessionLocal


def test_an_unresponsive_mail_server_times_out(monkeypatch):
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    smtp = email_module.ResolvedSmtp(
        host="127.0.0.1", port=server.getsockname()[1], security="none", username="", password="",
        from_email="beerkeeper@example.com", from_name="BeerKeeper", skip_cert_verify=False, enabled=True,
    )
    monkeypatch.setattr(email_module, "_SMTP_TIMEOUT_SECONDS", 1)
    outcome = {}

    def send():
        try:
            email_module.send_email("someone@example.com", "subject", "body", smtp=smtp)
        except Exception as e:  # noqa: BLE001
            outcome["error"] = type(e).__name__

    thread = threading.Thread(target=send, daemon=True)
    thread.start()
    thread.join(6)
    server.close()
    assert not thread.is_alive(), "send_email hung on a server that never answers"
    assert outcome.get("error")


@pytest.fixture
def reminder_user(new_account):
    """An opted-in user with one bottle due soon and one far off."""
    a = new_account("reminder")
    soon = (dt.date.today() + dt.timedelta(days=5)).isoformat()
    later = (dt.date.today() + dt.timedelta(days=400)).isoformat()
    for name, best_before in (("Due Soon", soon), ("Due Later", later)):
        a.client.post(
            "/api/cellar",
            json={"beer": {"name": name, "new_brewery_name": "Reminder Brewing"}, "best_before": best_before},
            headers=a.headers,
        )
    a.client.patch("/api/account", json={"notify_drinkby_email": True, "notify_days_ahead": 30}, headers=a.headers)
    db = SessionLocal()
    db.query(models.User).filter_by(username=a.username).first().display_name = "Alice Liddell"
    db.commit()
    db.close()
    return a


@pytest.fixture
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr(notifications, "is_smtp_enabled", lambda db=None: True)
    monkeypatch.setattr(notifications, "send_email", lambda to, subject, body: sent.append((to, subject, body)))
    return sent


def _sweep():
    db = SessionLocal()
    try:
        return notifications.run_sweep(db)
    finally:
        db.close()


def test_reminders_go_out_once(reminder_user, outbox):
    _sweep()
    mine = [m for m in outbox if m[0] == reminder_user.email]
    assert len(mine) == 1
    to, subject, body = mine[0]
    assert body.startswith("Hi Alice,")
    assert "Due Soon" in body and "Due Later" not in body

    _sweep()
    assert len([m for m in outbox if m[0] == reminder_user.email]) == 1


def test_a_failed_reminder_is_tried_again(reminder_user, monkeypatch):
    monkeypatch.setattr(notifications, "is_smtp_enabled", lambda db=None: True)

    def failing(*args):
        raise OSError("mail server down")

    monkeypatch.setattr(notifications, "send_email", failing)
    _sweep()

    sent = []
    monkeypatch.setattr(notifications, "send_email", lambda to, subject, body: sent.append(to))
    _sweep()
    assert reminder_user.email in sent
