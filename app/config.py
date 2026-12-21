import logging
import os
import re
import warnings


def _bool_env(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _ensure_scheme(raw: str, var_name: str) -> str:
    """A bare domain (no http:// or https://) is a common copy-paste mistake
    that would otherwise crash deep inside authlib/httpx with a cryptic
    error at login time. Auto-correct it (https
    is the right assumption for the vast majority of real providers) and
    say so loudly, so it's obvious what happened and how to override it."""
    raw = raw.strip().rstrip("/")
    if raw and not re.match(r"^https?://", raw, re.IGNORECASE):
        warnings.warn(
            f"{var_name}='{raw}' has no http:// or https:// scheme - assuming 'https://{raw}'. "
            f"Set it explicitly (e.g. https://{raw}, or http://{raw} for a plain-HTTP-only "
            f"instance) to avoid this warning."
        )
        raw = "https://" + raw
    return raw


# Set true only when this app genuinely sits behind a reverse proxy or
# tunnel that sets X-Forwarded-For. Without it the rate limiter sees
# the proxy's address for every request and buckets all users together, so
# one person hitting the login limit locks everyone out. With it wrongly
# set on a directly-exposed instance, anyone could send a fake header and
# sidestep the limit entirely - hence off by default.
TRUST_PROXY_HEADERS = _bool_env("CELLAR_TRUST_PROXY_HEADERS", False)

PASSWORD_AUTH_ENABLED = _bool_env("CELLAR_PASSWORD_AUTH_ENABLED", True)
# For demo/showcase instances: lets an admin disable self-service password
# changes (change-password, forgot-password, reset-password) without
# disabling login itself, so demo accounts keep working with known
# credentials. Deliberately doesn't affect the admin's own "reset another
# user's password" endpoint - that's an administrative action, not a
# self-service one, and a demo's admin should still be able to use it.
PASSWORD_CHANGE_ENABLED = _bool_env("CELLAR_PASSWORD_CHANGE_ENABLED", True)

APP_NAME = "BeerKeeper"
# The number after "0." goes up by one per release (0.98, 0.99, 0.100,
# ...) until told to bump the major version instead.
APP_VERSION = "0.107"

OIDC_ENABLED = _bool_env("CELLAR_OIDC_ENABLED", False)
OIDC_ISSUER = _ensure_scheme(os.environ.get("CELLAR_OIDC_ISSUER", ""), "CELLAR_OIDC_ISSUER")
OIDC_CLIENT_ID = os.environ.get("CELLAR_OIDC_CLIENT_ID", "").strip()
OIDC_CLIENT_SECRET = os.environ.get("CELLAR_OIDC_CLIENT_SECRET", "").strip()
OIDC_SCOPES = os.environ.get("CELLAR_OIDC_SCOPES", "openid email profile").strip()
OIDC_BUTTON_LABEL = os.environ.get("CELLAR_OIDC_BUTTON_LABEL", "Continue with SSO").strip()
BASE_URL = _ensure_scheme(os.environ.get("CELLAR_BASE_URL", ""), "CELLAR_BASE_URL")
# Treat every email the SSO provider sends as verified, even without an
# email_verified claim saying so. Some providers never send one (Microsoft
# Entra ID, OneLogin by default), and without it a new SSO account gets a
# placeholder address and no email features. Only for a provider whose
# users can't set an arbitrary address, such as one you run yourself: it
# also lets a first SSO login link to a local account with the same email.
OIDC_TRUST_EMAIL = _bool_env("CELLAR_OIDC_TRUST_EMAIL", False)

if OIDC_ENABLED and not (OIDC_ISSUER and OIDC_CLIENT_ID and OIDC_CLIENT_SECRET and BASE_URL):
    warnings.warn(
        "CELLAR_OIDC_ENABLED is true but CELLAR_OIDC_ISSUER, CELLAR_OIDC_CLIENT_ID, "
        "CELLAR_OIDC_CLIENT_SECRET, and CELLAR_BASE_URL must all be set. "
        "Disabling OIDC until they are."
    )
    OIDC_ENABLED = False

if not PASSWORD_AUTH_ENABLED and not OIDC_ENABLED:
    warnings.warn(
        "CELLAR_PASSWORD_AUTH_ENABLED is false and OIDC is not configured/enabled - "
        "nobody will be able to log in. Enable one of them."
    )

# Comma/whitespace-separated usernames that should always be admins,
# re-applied on every boot. A recovery lever for an instance that has
# lost access to every admin account, so nobody has to edit the database
# by hand.
ADMIN_USERNAMES = [
    u.strip() for u in re.split(r"[,\s]+", os.environ.get("CELLAR_ADMIN_USERNAMES", "")) if u.strip()
]

# --- SMTP (password reset + welcome emails) ---------------------------
SMTP_HOST = os.environ.get("CELLAR_SMTP_HOST", "").strip()


def _int_env(name: str, default: int) -> int:
    """An int from the environment, or the default if it isn't one.

    Read at import time, so raising here would stop the app from starting
    at all. A mistyped port leaves email broken until it's corrected,
    which is recoverable and visible on the admin page; a crash loop isn't.
    """
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logging.getLogger("cellar.config").warning(
            "%s is not a number (%r); falling back to %s.", name, raw, default
        )
        return default


SMTP_PORT = _int_env("CELLAR_SMTP_PORT", 587)
SMTP_USERNAME = os.environ.get("CELLAR_SMTP_USERNAME", "").strip()
SMTP_PASSWORD = os.environ.get("CELLAR_SMTP_PASSWORD", "")
# "starttls" (default, typically port 587): connect plain, then upgrade.
# "ssl": implicit TLS from the first byte (typically port 465).
# "none": no encryption at all - only for a trusted local relay.
SMTP_SECURITY = os.environ.get("CELLAR_SMTP_SECURITY", "starttls").strip().lower()
SMTP_FROM_EMAIL = os.environ.get("CELLAR_SMTP_FROM_EMAIL", "").strip()
SMTP_FROM_NAME = os.environ.get("CELLAR_SMTP_FROM_NAME", APP_NAME).strip()

SMTP_ENABLED = bool(SMTP_HOST and SMTP_FROM_EMAIL)

# For an internal relay using a self-signed cert. Off (secure, verified) by
# default; only turn this on if you know why you need to.
SMTP_SKIP_CERT_VERIFY = _bool_env("CELLAR_SMTP_SKIP_CERT_VERIFY", False)

if SMTP_ENABLED and SMTP_SECURITY not in ("starttls", "ssl", "none"):
    warnings.warn(
        f"CELLAR_SMTP_SECURITY='{SMTP_SECURITY}' is not one of starttls/ssl/none - assuming starttls."
    )
    SMTP_SECURITY = "starttls"

if SMTP_ENABLED and not BASE_URL:
    warnings.warn(
        "CELLAR_SMTP_HOST and CELLAR_SMTP_FROM_EMAIL are set but CELLAR_BASE_URL isn't - "
        "password reset links would be broken without it. Disabling email until it's set."
    )
    SMTP_ENABLED = False

