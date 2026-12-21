from app import logsetup  # noqa: F401  (first, so the log level is set before anything else logs)

import asyncio
import math
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware

from app import auth, config
from app.deps import get_current_user
from app.database import Base, engine, run_migrations, SessionLocal
from app import models  # also registers every table before create_all below
from app.backup import apply_pending_restore_if_any
from app.brewery_seed import seed_breweries_if_needed
from app.beer_styles import migrate_beer_styles_if_needed, seed_beer_styles_if_needed
from app.email import encrypt_existing_smtp_password_if_needed
from app.admin_bootstrap import ensure_instance_settings, ensure_admin_exists
from app.notifications import trim_push_devices
from app.routers import auth as auth_router
from app.routers import push as push_router
from app.routers import beers, cellar, consumption, account, public, import_export, oidc, beer_styles, wanted, admin

# Must run before create_all/engine touches the database file at all - a
# staged restore (see app/backup.py) replaces that file outright, and
# swapping it out from under an already-open connection is exactly the
# kind of thing that corrupts data. This is why the swap only ever
# happens here, at a clean startup, never from a live request.
apply_pending_restore_if_any()

Base.metadata.create_all(bind=engine)
run_migrations()

_seed_db = SessionLocal()
try:
    seed_breweries_if_needed(_seed_db)
    migrate_beer_styles_if_needed(_seed_db)
    seed_beer_styles_if_needed(_seed_db)
    ensure_instance_settings(_seed_db)
    ensure_admin_exists(_seed_db)
    encrypt_existing_smtp_password_if_needed(_seed_db)
    trim_push_devices(_seed_db)
finally:
    _seed_db.close()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Run the drink-by reminder loop for as long as the app is up.

    Started here rather than at import time so it attaches to the running
    event loop. It sends nothing unless a user has opted in.
    """
    from app.notifications import sweep_loop

    # Held in a variable: the event loop keeps only a weak reference to
    # tasks, so an unreferenced one can be garbage-collected mid-run.
    sweep = asyncio.create_task(sweep_loop())
    try:
        yield
    finally:
        sweep.cancel()


# Every request body is capped as it arrives. Upload routes raise the cap
# for themselves (see app/uploads.py); everything else sends small JSON
# or form bodies.
app = FastAPI(
    title=config.APP_NAME,
    version=config.APP_VERSION,
    lifespan=lifespan,
    max_body_size=1024 * 1024,
)

# Only used to hold the short-lived state/nonce for the OIDC handshake (a
# few seconds, during the redirect to and back from the identity provider).
# It is unrelated to the app's own login session, which is a separate
# HttpOnly cookie set in app/session.py.
app.add_middleware(
    SessionMiddleware,
    secret_key=auth.SECRET_KEY,
    same_site="lax",
    https_only=config.BASE_URL.startswith("https://"),
)

# Compresses response bodies (the JS/CSS bundle, JSON API responses) when
# the client supports it - pure transfer-size/speed win, no behavior
# change and nothing security-relevant here: it only touches the
# response body, not headers, auth, or anything else.
app.add_middleware(GZipMiddleware, minimum_size=500)


_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    # Many templates use inline style="..." attributes, so style-src
    # allows them. script-src does not: that's the directive that matters
    # for XSS (it also covers inline handlers like onclick=, not just
    # <script> tags), and the app has no inline scripts or handlers.
    "style-src 'self' 'unsafe-inline'; "
    # OIDC profile pictures are hosted by whatever the identity provider
    # is (Google, a self-hosted IdP, ...), not this app - 'self' alone
    # would block every one of them. Loosening only this directive is
    # deliberate and safe: an <img> tag can't execute script the way an
    # allowed script-src origin could, so this doesn't reopen the XSS
    # surface script-src is there to close.
    "img-src 'self' https:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "object-src 'none'"
)


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = _CSP
    response.headers["Referrer-Policy"] = "same-origin"
    # Every asset URL already carries a ?v=<app version> query string
    # (see the __APP_VERSION__ substitution below), so a new release
    # naturally serves a brand new URL - there's no risk of a browser
    # holding onto stale JS/CSS across an update. That's what makes it
    # safe to tell it to cache aggressively rather than revalidate on
    # every single page load.
    if request.url.path.startswith("/assets/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif request.url.path.startswith("/api/"):
        # Explicit, not just "no header set" - a reverse proxy or CDN
        # sitting in front of this app (nginx, Cloudflare Tunnel, etc.)
        # has no way to know these responses are per-user and
        # authorization-dependent unless told outright. Without this,
        # a cache that doesn't vary by the Authorization header could
        # serve one person's response - success or failure - to someone
        # else entirely.
        response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(request: Request, exc: RequestValidationError):
    """Return validation failures as JSON even when the rejected value
    can't be represented in JSON.

    FastAPI echoes the offending input back in the error body, and a value
    like infinity can't be serialized, which would turn a 422 into a 500.
    Non-finite values are replaced with their string form.
    """
    safe = []
    for err in exc.errors():
        err = dict(err)
        value = err.get("input")
        if isinstance(value, float) and not math.isfinite(value):
            err["input"] = str(value)
        err.pop("ctx", None)
        safe.append(err)
    return JSONResponse(status_code=422, content={"detail": safe})


app.include_router(auth_router.router)
app.include_router(oidc.router)
app.include_router(beers.router)
app.include_router(beers.brewery_router)
app.include_router(cellar.router)
app.include_router(consumption.router)
app.include_router(account.router)
app.include_router(public.router)
app.include_router(import_export.router)
app.include_router(beer_styles.router)
app.include_router(wanted.router)
app.include_router(admin.router)
app.include_router(push_router.router)


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/version")
def version(_user: models.User = Depends(get_current_user)):
    return {"name": config.APP_NAME, "version": config.APP_VERSION}


STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")


@app.get("/sw.js")
def service_worker():
    """Serve the push service worker from the site root.

    A worker's scope is limited to the directory it's served from, so one
    under /assets/ could only control /assets/ - useless for handling
    notification clicks that navigate into the app. Registered before the
    SPA catch-all, same as /favicon.ico, or it'd be handed index.html.
    """
    return FileResponse(
        os.path.join(STATIC_DIR, "sw.js"),
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


app.mount("/assets", StaticFiles(directory=STATIC_DIR), name="assets")


@app.get("/favicon.ico")
def favicon():
    # Browsers (and crawlers, RSS readers, etc.) probe /favicon.ico at the
    # domain root directly, independent of the <link rel="icon"> tags in
    # index.html - without this, the SPA catch-all below would swallow
    # that request and hand back the HTML page instead of an icon. Must be
    # registered before the catch-all route to take precedence.
    return FileResponse(os.path.join(STATIC_DIR, "icons", "favicon.ico"))


@app.get("/{full_path:path}")
def serve_frontend(full_path: str):
    """Single-page app: hand every non-API path the same index.html and let the
    client-side router figure out what to show.

    Asset URLs in index.html carry a ?v=<version> query string (substituted
    here, so it's always automatically correct - never hand-maintained) so
    that bumping APP_VERSION forces browsers to fetch fresh JS/CSS instead
    of quietly continuing to serve a stale cached copy after an upgrade.
    The HTML document itself is served with no-cache so that substitution
    is always seen, even before the browser gets to the versioned assets.
    """
    if full_path.startswith("api/"):
        raise HTTPException(status_code=404, detail="Not found.")
    with open(os.path.join(STATIC_DIR, "index.html"), "r", encoding="utf-8") as f:
        html = f.read().replace("__APP_VERSION__", config.APP_VERSION)
    return HTMLResponse(content=html, headers={"Cache-Control": "no-cache"})
