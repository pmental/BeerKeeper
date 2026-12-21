"""Push endpoints, the device limit, sending, and the secrets push and
email rely on."""
import base64
import os
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import http_ece
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from app import crypto, models, push
from app.database import SessionLocal


@pytest.fixture
def resolves_to(monkeypatch):
    """Makes every hostname resolve to the address set in the returned dict."""
    answer = {"ip": "8.8.8.8"}

    def fake_getaddrinfo(host, port, *args, **kwargs):
        ip = answer["ip"]
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(push.socket, "getaddrinfo", fake_getaddrinfo)
    return answer


@pytest.mark.parametrize(
    "ip, allowed",
    [
        ("8.8.8.8", True),
        ("2606:4700::1111", True),
        ("10.0.0.1", False),
        ("127.0.0.1", False),
        ("169.254.169.254", False),
        ("100.64.1.1", False),  # shared address space (Tailscale, carrier-grade NAT)
        ("100.100.100.100", False),
        ("64:ff9b::7f00:1", False),  # NAT64 for 127.0.0.1, which Python counts as global
        ("::ffff:127.0.0.1", False),
        ("fd00::1", False),
    ],
)
def test_endpoint_addresses(resolves_to, ip, allowed):
    resolves_to["ip"] = ip
    assert (push.endpoint_rejection_reason("https://push.example.com/x") is None) is allowed


@pytest.mark.parametrize(
    "url, allowed",
    [
        ("https://push.example.com/x", True),
        ("https://push.example.com:443/x", True),
        ("http://push.example.com/x", False),
        ("https://push.example.com:8443/x", False),
        ("https://push.example.com:99999/x", False),
        ("https://push.example.com:abc/x", False),
        ("https://user:pw@push.example.com/x", False),
    ],
)
def test_endpoint_urls(resolves_to, url, allowed):
    assert (push.endpoint_rejection_reason(url) is None) is allowed


KEYS = {"p256dh": "B" + "a" * 86, "auth": "b" * 22}


def _subscribe(account, endpoint):
    return account.client.post("/api/push/subscribe", json={"endpoint": endpoint, "keys": KEYS}, headers=account.headers)


def test_at_most_ten_devices_newest_kept(new_account, resolves_to):
    a = new_account("devices")
    for n in range(12):
        assert _subscribe(a, f"https://push.example.com/ep{n}").status_code == 200
    db = SessionLocal()
    endpoints = [s.endpoint for s in db.query(models.PushSubscription).filter_by(user_id=a.id)]
    db.close()
    assert len(endpoints) == push.MAX_DEVICES_PER_USER
    assert "https://push.example.com/ep11" in endpoints and "https://push.example.com/ep0" not in endpoints


def test_adding_devices_is_rate_limited(new_account, resolves_to):
    a = new_account("devicerate")
    codes = [_subscribe(a, f"https://push.example.com/more{n}").status_code for n in range(25)]
    assert codes[:20] == [200] * 20 and codes[20:] == [429] * 5
    # Refreshing a device already on file doesn't count.
    assert _subscribe(a, "https://push.example.com/more19").status_code == 200


def test_private_endpoints_are_refused_at_subscribe(new_account):
    a = new_account("privatepush")
    assert _subscribe(a, "https://127.0.0.1/x").status_code == 400


@pytest.fixture
def push_service(monkeypatch):
    """A local push service answering 201, 410 or a redirect by path, with
    the address check switched off so it can be reached."""
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            seen[self.path] = ({k.lower(): v for k, v in self.headers.items()}, body)
            code = {"/ok": 201, "/gone": 410, "/redirect": 302}[self.path]
            self.send_response(code)
            if code == 302:
                self.send_header("Location", "http://169.254.169.254/latest")
            self.send_header("Content-Length", "0")
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(push, "endpoint_rejection_reason", lambda raw: None)
    yield f"http://127.0.0.1:{server.server_address[1]}", seen
    server.shutdown()


def test_sending_a_push(push_service):
    base, seen = push_service
    receiver = ec.generate_private_key(ec.SECP256R1())
    public = receiver.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    auth = os.urandom(16)

    def b64(b):
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

    def subscription(path):
        return {"endpoint": base + path, "keys": {"p256dh": b64(public), "auth": b64(auth)}}

    assert push.send_push(subscription("/ok"), {"title": "t", "body": "Ölbryggeriet", "url": "/#/cellar"}) == "sent"
    headers, body = seen["/ok"]
    plain = http_ece.decrypt(body, private_key=receiver, auth_secret=auth, version="aes128gcm")
    assert "Ölbryggeriet".encode() in plain or b"\\u00d6lbryggeriet" in plain
    assert headers["authorization"].lower().startswith(("vapid", "webpush"))

    assert push.send_push(subscription("/gone"), {"title": "t"}) == "gone"
    assert push.send_push(subscription("/redirect"), {"title": "t"}) == "failed"


# Encrypted with the test suite's CELLAR_SECRET_KEY (see conftest.py), so
# a stored SMTP password from an earlier version still has to decrypt.
STORED_SECRET = "gAAAAABrKTQ52msp_v-y1l3cgtzxhSPVcEUURBHAsv4rfr9kPluCd6m1F4KHQOzNgu-WmbpkrABr2409WSY7Q_MzONfc66O63w=="


def test_stored_secrets_still_decrypt():
    assert crypto.decrypt_secret(STORED_SECRET) == "smtp-pässword"
    assert crypto.decrypt_secret(crypto.encrypt_secret("round trip")) == "round trip"
