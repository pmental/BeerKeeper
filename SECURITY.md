# Security

A brief summary of the security measures in this project, not an exhaustive
audit trail.

## Authentication & sessions

- Passwords are hashed with bcrypt (per-password salt, never stored or
  logged in plain text).
- Sessions are JWTs (HS256, algorithm explicitly pinned on decode) signed
  with `CELLAR_SECRET_KEY`. If that's not set, a random key is generated
  and persisted to the data directory on first boot rather than falling
  back to a shared default - set it explicitly in production.
- Changing or resetting a password immediately invalidates any other
  token already issued for that account, so a leaked token stops working
  the moment the account is secured - not just when it naturally expires
  (tokens last 14 days). Outstanding password reset links stop working
  too, as they do when the account's email changes.
- The session token is held in an HttpOnly cookie, not browser storage,
  so a script running on the page can't read it. Requests that change
  data must also carry a CSRF token.
- Login, registration, and forgot-password are rate-limited per IP;
  forgot-password is also rate-limited per submitted email address, so
  spreading requests across many IPs can't be used to spam one inbox.
  Behind a proxy, the limit uses the address the proxy saw, so a forged
  `X-Forwarded-For` header can't be used to get around it.
- An SSO login only uses an email the provider marks `email_verified`,
  both for linking to an existing local account and for a new account's
  address, so an unverified email claim can't be used to take over
  someone's account or have mail sent to them. An admin can opt out for a
  provider they trust (`CELLAR_OIDC_TRUST_EMAIL`).
- OIDC identity is keyed on issuer *and* subject together, not subject
  alone - a provider's `sub` is only guaranteed unique within that
  provider, so switching OIDC providers can't collide a new provider's
  subject value with an old, unrelated account already on file.
- Changing your account's email requires re-entering your current
  password, and (if outgoing mail is configured) sends a notice to the
  old address.

## Application

- Every cellar/consumption/wanted-list endpoint scopes its query to the
  authenticated user - there's no way to read or modify another
  account's data by guessing an ID.
- Every API endpoint requires a valid session except the auth flow
  itself, static assets, and the deliberately public pages (Browse,
  public cellar/trade profiles).
- Public pages show only a person's first name, never the full name an
  SSO provider supplies.
- All database access goes through SQLAlchemy's parameterized query
  builder; the only raw SQL is static DDL in schema migrations, never
  built from request input.
- The frontend consistently HTML-escapes user-supplied content
  (beer/brewery names, notes, display names, etc.) before inserting it
  into the page, and has no inline scripts or inline event handlers -
  enforced by a Content-Security-Policy with `script-src 'self'`.
- User-supplied URLs that get rendered as clickable links (a beer's
  external reference link, a brewery's website) only accept `http(s)`
  schemes - a link is a real, if narrow, stored-XSS vector otherwise.
- Additional response headers: `X-Content-Type-Options: nosniff`,
  `X-Frame-Options: DENY`, `Referrer-Policy: same-origin`.
- Every request body has a size limit, and file uploads (CSV import,
  backup restore) are only read once the sender is known to be allowed.
  CSV imports also have a row limit.
- Imported CSV rows are held to the same limits as data entered through
  the app; a row that fails is reported and skipped rather than stored.
- Push notification endpoints must be public HTTPS addresses on the
  standard port, so the server can't be tricked into sending requests to
  private addresses on the network it's running in. Each account can
  register up to 10 devices.
- Full-instance backup restores are validated (integrity-checked, schema
  sanity-checked) before being accepted, and only ever applied at the
  next clean startup - never against a live, in-use database. If a staged
  restore can't be applied, the current database is kept.
- The SMTP password is encrypted at rest (a key derived from
  `CELLAR_SECRET_KEY`), so a leaked backup or a copy of just the
  database file doesn't expose it in plain text. This doesn't protect
  against a fully compromised running server, since the key lives
  alongside the encrypted data there too - for that level of isolation,
  set it via `CELLAR_SMTP_PASSWORD` instead of the admin panel, which
  never touches the database at all.
- No CORS headers are sent, so no other origin can read this app's API
  responses from a browser.
- All API responses set `Cache-Control: no-store`, so a reverse proxy or
  CDN in front of the app (e.g. Cloudflare) won't cache and misdirect a
  per-user response.
- The container runs as a non-root user.

## Dependencies

- `requirements.txt` pins direct dependencies, but not what they in
  turn depend on - FastAPI's own Starlette constraint, for example,
  has no upper bound and permits versions vulnerable to CVE-2026-48710
  ("BadHost"), an unauthenticated auth bypass. Starlette is pinned
  directly here for that reason.
- `requirements-lock.txt` pins the complete resolved dependency tree,
  transitive packages included, and is what the Docker build actually
  installs from, for reproducible builds.

## Reporting an issue

This is a self-hosted hobby project without a formal disclosure program.
If you find a real vulnerability, please open a private report (e.g. a
GitHub security advisory on the repository) rather than a public issue.
