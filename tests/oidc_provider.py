"""A minimal mock OpenID Connect provider, for the SSO tests.

Usage: oidc_provider.py PORT MODE_FILE

MODE_FILE holds one word that decides what the next ID token looks like,
so a test can change it between logins:

  good           a valid token for user-123 with a verified email
  badsig         signed with a key the provider doesn't publish
  wrong_aud      issued for a different client
  wrong_nonce    doesn't carry the nonce from the login request
  hs256_pubkey   HMAC-signed with the provider's public key (algorithm confusion)
  unverified     user-456 with an unverified email
  string_true    user-789, email_verified sent as the string "true"
  string_false   user-790, email_verified sent as the string "false"
"""
import base64
import hashlib
import hmac
import json
import secrets
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

from joserfc import jwt
from joserfc.jwk import RSAKey

PORT, MODE_FILE = int(sys.argv[1]), sys.argv[2]
ISSUER = f"http://127.0.0.1:{PORT}"
CLIENT_ID, CLIENT_SECRET = "beerkeeper", "s3cret-client"
KEY = RSAKey.generate_key(2048, parameters={"kid": "k1"})
OTHER_KEY = RSAKey.generate_key(2048, parameters={"kid": "k1"})
codes: dict[str, str | None] = {}

IDENTITIES = {
    "unverified": {"sub": "user-456", "email": "victim@example.com", "email_verified": False},
    "string_true": {"sub": "user-789", "email": "stringtrue@example.com", "email_verified": "true"},
    "string_false": {"sub": "user-790", "email": "stringfalse@example.com", "email_verified": "false"},
}


def mode() -> str:
    with open(MODE_FILE) as f:
        return f.read().strip()


def b64url(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def id_token(nonce: str | None) -> str:
    m = mode()
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "sub": "user-123",
        "aud": "someone-else" if m == "wrong_aud" else CLIENT_ID,
        "iat": now,
        "exp": now + 300,
        "nonce": "not-the-nonce" if m == "wrong_nonce" else nonce,
        "email": "mj@example.com",
        "email_verified": True,
        "name": "Mary-Jane Watson",
    }
    claims.update(IDENTITIES.get(m, {}))
    if m == "hs256_pubkey":
        # Built by hand: joserfc rightly refuses to sign this way.
        signing_input = b64url(json.dumps({"alg": "HS256", "kid": "k1"}).encode()) + b"." + b64url(json.dumps(claims).encode())
        signature = hmac.new(KEY.as_pem(private=False), signing_input, hashlib.sha256).digest()
        return (signing_input + b"." + b64url(signature)).decode()
    return jwt.encode({"alg": "RS256", "kid": "k1"}, claims, OTHER_KEY if m == "badsig" else KEY)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/.well-known/openid-configuration":
            return self.send_json({
                "issuer": ISSUER,
                "authorization_endpoint": ISSUER + "/authorize",
                "token_endpoint": ISSUER + "/token",
                "userinfo_endpoint": ISSUER + "/userinfo",
                "jwks_uri": ISSUER + "/jwks",
                "response_types_supported": ["code"],
                "subject_types_supported": ["public"],
                "id_token_signing_alg_values_supported": ["RS256"],
            })
        if url.path == "/jwks":
            return self.send_json({"keys": [KEY.as_dict(private=False)]})
        if url.path == "/authorize":
            code = secrets.token_urlsafe(16)
            codes[code] = query.get("nonce")
            self.send_response(302)
            self.send_header("Location", query["redirect_uri"] + "?" + urlencode({"code": code, "state": query["state"]}))
            return self.end_headers()
        if url.path == "/userinfo":
            identity = {"sub": "user-123", "preferred_username": "mj", "email": "mj@example.com", "email_verified": True}
            extra = IDENTITIES.get(mode())
            if extra:
                identity = {**extra, "preferred_username": extra["sub"].replace("user-", "sso")}
            return self.send_json(identity)
        self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
        if urlparse(self.path).path != "/token":
            return self.send_json({"error": "not found"}, 404)
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Basic "):
            client = tuple(base64.b64decode(auth[6:]).decode().split(":", 1))
        else:
            client = (form.get("client_id"), form.get("client_secret"))
        if client != (CLIENT_ID, CLIENT_SECRET):
            return self.send_json({"error": "invalid_client"}, 401)
        if form.get("code") not in codes:
            return self.send_json({"error": "invalid_grant"}, 400)
        nonce = codes.pop(form["code"])
        self.send_json({
            "access_token": secrets.token_urlsafe(16),
            "token_type": "Bearer",
            "expires_in": 300,
            "id_token": id_token(nonce),
        })


ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
