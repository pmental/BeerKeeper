import re
import secrets
import logging
from urllib.parse import quote

from authlib.integrations.starlette_client import OAuth
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app import config, models
from app.admin_bootstrap import promote_earliest_if_no_admin
from app.auth import create_access_token, hash_password
from app.session import start_session
from app.database import SessionLocal
from app.email import is_smtp_enabled, send_welcome_email

log = logging.getLogger("cellar.oidc")

router = APIRouter(prefix="/api/auth/oidc", tags=["oidc"])

oauth = OAuth()
if config.OIDC_ENABLED:
    oauth.register(
        name="oidc",
        server_metadata_url=f"{config.OIDC_ISSUER}/.well-known/openid-configuration",
        client_id=config.OIDC_CLIENT_ID,
        client_secret=config.OIDC_CLIENT_SECRET,
        client_kwargs={"scope": config.OIDC_SCOPES},
    )


def _require_oidc():
    if not config.OIDC_ENABLED:
        raise HTTPException(status_code=404, detail="OIDC is not enabled on this instance.")


def _sanitize_username(raw: str | None) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", raw or "")
    if len(cleaned) < 3:
        cleaned = (cleaned + "user")[:3] if cleaned else "user"
    return cleaned[:32]


def _unique_username(db: Session, base: str) -> str:
    candidate = base
    n = 2
    while db.query(models.User).filter(models.User.username == candidate).first():
        suffix = str(n)
        candidate = base[: 32 - len(suffix)] + suffix
        n += 1
    return candidate


def _placeholder_email(username: str) -> str:
    # Used when the OIDC provider doesn't release an email claim. It only
    # has to be valid and unique, since the account is never emailed. Not
    # RFC 2606's ".invalid": Pydantic's EmailStr rejects special-use TLDs
    # such as .invalid, .test and .local, so every response describing the
    # account would fail validation.
    return f"{username}@no-reply.beerkeeper.internal"


def _sanitize_avatar_url(raw: str | None) -> str | None:
    """Only accept something that's plausibly a real, loadable image URL -
    an OIDC claim is provider-controlled but not something to trust
    blindly, and a garbage value here would just be a broken <img> forever."""
    if not raw:
        return None
    raw = raw.strip()
    if not raw.startswith(("http://", "https://")) or len(raw) > 1024:
        return None
    return raw


def _find_or_create_user(
    db: Session,
    sub: str,
    email: str | None,
    email_verified: bool,
    preferred_username: str | None,
    display_name: str | None,
    avatar_url: str | None,
) -> tuple[models.User, bool]:
    user = (
        db.query(models.User)
        .filter(models.User.oidc_subject == sub, models.User.oidc_issuer == config.OIDC_ISSUER)
        .first()
    )
    if user:
        # Keep the display name and picture in sync with the provider on
        # every login (e.g. after a legal name or photo change), but don't
        # clear either just because a particular login response happened
        # to omit that claim.
        changed = False
        if display_name and user.display_name != display_name:
            user.display_name = display_name
            changed = True
        if avatar_url and user.avatar_url != avatar_url:
            user.avatar_url = avatar_url
            changed = True
        if changed:
            db.commit()
            db.refresh(user)
        return user, False

    # First-time login for this OIDC identity. An email the provider
    # hasn't verified is dropped altogether: at a permissive provider
    # anyone can type someone else's address, and keeping it would link
    # them to that person's local account, or tie the address to a new
    # account and send its mail there.
    if email and not email_verified:
        log.warning(
            "OIDC login: the provider didn't mark the email as verified, so the new account %r gets a "
            "placeholder address. Set CELLAR_OIDC_TRUST_EMAIL=true if this provider's addresses can be trusted.",
            preferred_username or sub,
        )
        email = None

    # Link to a local account with the same (verified) email.
    existing = db.query(models.User).filter(models.User.email == email).first() if email else None
    if existing:
        if not existing.oidc_subject:
            existing.oidc_subject = sub
            existing.oidc_issuer = config.OIDC_ISSUER
            if display_name:
                existing.display_name = display_name
            if avatar_url:
                existing.avatar_url = avatar_url
            db.commit()
            db.refresh(existing)
            return existing, False
        # That email is already linked to a different OIDC identity: don't
        # link, and don't reuse the email for a new account either (the
        # column's unique constraint would reject it).
        email = None

    base_username = _sanitize_username(preferred_username or (email.split("@")[0] if email else None))
    username = _unique_username(db, base_username)
    user = models.User(
        username=username,
        email=email or _placeholder_email(username),
        # OIDC-only accounts still need *some* password hash to satisfy the
        # NOT NULL column; this one is random and never handed to anyone,
        # so password login for this account will simply never succeed.
        password_hash=hash_password(secrets.token_urlsafe(32)),
        oidc_subject=sub,
        oidc_issuer=config.OIDC_ISSUER,
        display_name=display_name,
        avatar_url=avatar_url,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    promote_earliest_if_no_admin(db)
    db.refresh(user)  # pick up is_admin if this was the promotion
    return user, True


@router.get("/login")
async def oidc_login(request: Request):
    _require_oidc()
    redirect_uri = f"{config.BASE_URL}/api/auth/oidc/callback"
    try:
        return await oauth.oidc.authorize_redirect(request, redirect_uri)
    except Exception as e:
        # Most commonly a bad CELLAR_OIDC_ISSUER (unreachable, wrong path, TLS
        # issue) that broke discovery. The detail goes to the log, not the
        # browser: it can name internal hosts, ports and TLS particulars,
        # and the person looking at the login page can't act on it anyway.
        log.warning("OIDC discovery/redirect failed: %s: %s", type(e).__name__, e)
        message = "Couldn't reach the SSO provider. Check the server logs for details."
        return RedirectResponse(f"{config.BASE_URL}/#/login?oidc_error=" + quote(message, safe=""))


@router.get("/callback")
async def oidc_callback(request: Request, background_tasks: BackgroundTasks):
    _require_oidc()
    try:
        token = await oauth.oidc.authorize_access_token(request)
    except Exception as e:
        log.warning("OIDC token exchange failed: %s: %s", type(e).__name__, e)
        message = "SSO sign-in failed. Check the server logs for details."
        return RedirectResponse(f"{config.BASE_URL}/#/login?oidc_error=" + quote(message, safe=""))

    # Some providers put every claim in the ID token; others put little
    # more than `sub` there and serve the rest from the userinfo endpoint,
    # which in turn can be sparser than the token. Each field takes
    # whichever source has a non-empty value, and the signed ID token wins
    # when both do.
    id_token_info = dict(token.get("userinfo") or {})
    try:
        endpoint_info = await oauth.oidc.userinfo(token=token) or {}
    except Exception:
        endpoint_info = {}  # no userinfo endpoint, or it failed - work with whatever the ID token had

    userinfo = dict(endpoint_info)
    for key, value in id_token_info.items():
        if value not in (None, ""):
            userinfo[key] = value

    sub = userinfo.get("sub")
    if not sub:
        log.warning("OIDC login rejected: the provider returned no subject (sub) claim")
        message = "The SSO provider didn't identify the user. Check the server logs for details."
        return RedirectResponse(f"{config.BASE_URL}/#/login?oidc_error=" + quote(message, safe=""))

    email = userinfo.get("email")
    # Not bool(): some providers send these as strings, and the string
    # "false" is truthy. This decides whether a new account keeps the
    # email and whether it can link to a local account by it (see
    # _find_or_create_user), so anything but an explicit true is unverified.
    claimed = userinfo.get("email_verified")
    email_verified = (
        claimed is True
        or (isinstance(claimed, str) and claimed.strip().lower() == "true")
        or config.OIDC_TRUST_EMAIL
    )
    preferred_username = userinfo.get("preferred_username") or userinfo.get("nickname")
    # "name" is the standard OIDC claim for a full display name, but not
    # every provider sends it even when it sends the pieces - fall back to
    # combining given_name/family_name if that's all that's available.
    display_name = userinfo.get("name")
    if not display_name:
        parts = [userinfo.get("given_name"), userinfo.get("family_name")]
        joined = " ".join(p for p in parts if p)
        display_name = joined or None
    avatar_url = _sanitize_avatar_url(userinfo.get("picture"))

    db = SessionLocal()
    try:
        user, is_new = _find_or_create_user(db, sub, email, email_verified, preferred_username, display_name, avatar_url)
        jwt_token = create_access_token(user.id, user.username)
    finally:
        db.close()

    if is_new and is_smtp_enabled() and user.email and not user.email.endswith("@no-reply.beerkeeper.internal"):
        background_tasks.add_task(send_welcome_email, user.email, user.username, user.first_name)

    # For diagnosing providers whose claims arrive in an unexpected shape.
    # Logs which claim names came back and what was resolved from them,
    # but no claim values beyond the display name, since some can be
    # sensitive.
    log.info(
        "OIDC login: claims=%s resolved_display_name=%r resolved_username=%r",
        sorted(userinfo.keys()),
        display_name,
        user.username,
    )

    # The token goes in the session cookie rather than the redirect URL.
    # A fragment isn't sent to servers, but it does land in browser
    # history and is readable by script on the landing page, which is
    # exactly what the cookie is meant to avoid.
    redirect = RedirectResponse(f"{config.BASE_URL}/#/oidc-callback")
    start_session(redirect, request, jwt_token)
    return redirect
