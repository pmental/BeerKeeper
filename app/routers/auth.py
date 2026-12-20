import datetime as dt
import hashlib
import secrets

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import config, models, schemas
from app.admin_bootstrap import promote_earliest_if_no_admin
from app.auth import create_access_token, hash_password, verify_password
from app.database import get_db
from app.session import end_session, start_session
from app.deps import get_current_user
from app.email import is_smtp_enabled, send_password_reset_email, send_welcome_email
from app.rate_limit import rate_limit, rate_limit_by_key

router = APIRouter(prefix="/api/auth", tags=["auth"])

RESET_TOKEN_LIFETIME = dt.timedelta(hours=1)


def _require_password_auth():
    if not config.PASSWORD_AUTH_ENABLED:
        raise HTTPException(status_code=403, detail="Password-based authentication is disabled on this instance.")


def _require_password_change_enabled():
    if not config.PASSWORD_CHANGE_ENABLED:
        raise HTTPException(status_code=403, detail="Password changes are disabled on this instance.")


def _get_instance_settings(db: Session) -> models.InstanceSettings:
    settings = db.query(models.InstanceSettings).filter(models.InstanceSettings.id == 1).first()
    if not settings:
        # Should always exist by the time a request comes in (seeded at
        # startup), but don't let a request 500 if it's somehow missing.
        settings = models.InstanceSettings(id=1, registration_enabled=True)
        db.add(settings)
        db.commit()
        db.refresh(settings)
    return settings


def _hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def revoke_reset_tokens(db: Session, user: models.User) -> None:
    """Make every outstanding reset link for this user stop working.

    Called whenever the password or the account email changes. A link
    issued before that was sent for the old situation, and if it leaked
    it shouldn't outlive the change meant to lock someone out. Not
    committed here, so it lands in the same transaction as the change.
    """
    db.query(models.PasswordResetToken).filter(models.PasswordResetToken.user_id == user.id).delete()


def _create_reset_token(db: Session, user: models.User) -> str:
    # A fresh request supersedes any previous outstanding one, so only the
    # most recently requested link is ever valid.
    revoke_reset_tokens(db, user)
    raw_token = secrets.token_urlsafe(32)
    db.add(
        models.PasswordResetToken(
            user_id=user.id,
            token_hash=_hash_token(raw_token),
            expires_at=models.utcnow() + RESET_TOKEN_LIFETIME,
        )
    )
    db.commit()
    return raw_token


@router.get("/config", response_model=schemas.AuthConfigOut)
def auth_config(db: Session = Depends(get_db)):
    return schemas.AuthConfigOut(
        password_auth_enabled=config.PASSWORD_AUTH_ENABLED,
        password_change_enabled=config.PASSWORD_CHANGE_ENABLED,
        oidc_enabled=config.OIDC_ENABLED,
        oidc_button_label=config.OIDC_BUTTON_LABEL,
        registration_enabled=_get_instance_settings(db).registration_enabled,
        smtp_enabled=is_smtp_enabled(db),
    )


@router.post("/register", response_model=schemas.TokenOut)
def register(
    request: Request,
    response: Response,
    payload: schemas.RegisterIn,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    rate_limit(request, "register", max_attempts=10, window_seconds=600)
    _require_password_auth()
    if not _get_instance_settings(db).registration_enabled:
        raise HTTPException(status_code=403, detail="New registrations are disabled on this instance.")
    user = models.User(
        username=payload.username,
        email=payload.email,
        password_hash=hash_password(payload.password),
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=400, detail="That username or email is already taken.")
    db.refresh(user)
    promote_earliest_if_no_admin(db)
    db.refresh(user)  # pick up is_admin if this was the promotion
    if is_smtp_enabled(db):
        background_tasks.add_task(send_welcome_email, user.email, user.username, user.first_name)
    token = create_access_token(user.id, user.username)
    start_session(response, request, token)
    return schemas.TokenOut(access_token=token)


@router.post("/login", response_model=schemas.TokenOut)
def login(request: Request, response: Response, form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    rate_limit(request, "login", max_attempts=10, window_seconds=300)
    _require_password_auth()
    if len(form_data.password) > 200:
        # OAuth2PasswordRequestForm has no length constraint of its own
        # (unlike PasswordStr, used by every password-setting path), so
        # an oversized guess would otherwise reach verify_password()
        # before being rejected. No legitimate password could ever be
        # this long - PasswordStr caps every one at 200 chars when set -
        # so reject up front rather than let it flow further in.
        raise HTTPException(status_code=401, detail="Incorrect username or password.")
    user = db.query(models.User).filter(models.User.username == form_data.username).first()
    if not user or not verify_password(form_data.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Incorrect username or password.")
    token = create_access_token(user.id, user.username)
    start_session(response, request, token)
    return schemas.TokenOut(access_token=token)


@router.post("/logout")
def logout(response: Response):
    """Clear the session cookie.

    Done server-side because an HttpOnly cookie is by definition
    something the page's own script can't delete, which is the whole
    point of it. Deliberately unauthenticated - logging out should work
    even if the token has already expired or been invalidated, and there
    is nothing to protect here beyond removing a cookie the caller
    already holds.
    """
    end_session(response)
    return {"ok": True}


@router.get("/me", response_model=schemas.AccountOut)
def me(current_user: models.User = Depends(get_current_user)):
    return current_user


@router.post("/change-password", response_model=schemas.TokenOut)
def change_password(
    request: Request,
    response: Response,
    payload: schemas.ChangePasswordIn,
    current_user: models.User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_password_auth()
    _require_password_change_enabled()
    if not verify_password(payload.current_password, current_user.password_hash):
        raise HTTPException(status_code=400, detail="Current password is incorrect.")
    current_user.password_hash = hash_password(payload.new_password)
    # Invalidate any other token issued before this moment (e.g. one that
    # leaked) without also logging out the session that just made this
    # request - that one gets a freshly issued, still-valid token below.
    # Both use the exact same timestamp (see create_access_token's note on
    # why) so the new token can never be older than its own cutoff.
    now = models.utcnow().replace(microsecond=0)
    current_user.token_valid_after = now
    revoke_reset_tokens(db, current_user)
    db.commit()
    token = create_access_token(current_user.id, current_user.username, issued_at=now)
    start_session(response, request, token)
    return schemas.TokenOut(access_token=token)


@router.post("/forgot-password")
def forgot_password(
    payload: schemas.ForgotPasswordIn, request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db)
):
    rate_limit(request, "forgot-password", max_attempts=5, window_seconds=600)
    # Per-IP alone can't stop someone spreading requests across many IPs
    # at one target's inbox; this is keyed by the submitted email itself,
    # applied before checking whether it actually matches an account, so
    # it can't become a second way to tell which emails are registered.
    rate_limit_by_key("forgot-password-email", payload.email, max_attempts=5, window_seconds=600)
    _require_password_auth()
    _require_password_change_enabled()
    if not is_smtp_enabled(db):
        raise HTTPException(
            status_code=403, detail="Email isn't configured on this instance - ask an admin to reset your password."
        )
    # Always the same response whether or not the email matches an account,
    # so this can't be used to check which emails have accounts here.
    user = db.query(models.User).filter(models.User.email == payload.email).first()
    if user:
        raw_token = _create_reset_token(db, user)
        background_tasks.add_task(send_password_reset_email, user.email, user.username, raw_token, user.first_name)
    return {"ok": True, "detail": "If that email is registered, a reset link has been sent."}


@router.post("/reset-password", response_model=schemas.TokenOut)
def reset_password(request: Request, response: Response, payload: schemas.ResetPasswordIn, db: Session = Depends(get_db)):
    _require_password_auth()
    _require_password_change_enabled()
    token_hash = _hash_token(payload.token)
    reset = db.query(models.PasswordResetToken).filter(models.PasswordResetToken.token_hash == token_hash).first()
    # A used link is deleted along with the user's others; `used` is only
    # still set on links from before that.
    if not reset or reset.used or reset.expires_at < models.utcnow():
        raise HTTPException(status_code=400, detail="This reset link is invalid or has expired. Request a new one.")

    user = db.query(models.User).filter(models.User.id == reset.user_id).first()
    if not user:
        raise HTTPException(status_code=400, detail="This reset link is invalid or has expired. Request a new one.")

    user.password_hash = hash_password(payload.new_password)
    now = models.utcnow().replace(microsecond=0)
    user.token_valid_after = now
    revoke_reset_tokens(db, user)
    db.commit()
    token = create_access_token(user.id, user.username, issued_at=now)
    start_session(response, request, token)
    return schemas.TokenOut(access_token=token)
