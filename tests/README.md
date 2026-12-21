# Tests

Run from the project folder:

```bash
pip install -r requirements-dev.txt
pytest tests
```

The whole suite takes under a minute. Nothing needs configuring: the app
gets a throwaway data folder and secret key, SSO runs against a local mock
provider, and push against a local stand-in service. Nothing is sent
anywhere outside your machine.

## What's covered

| File | Covers |
|---|---|
| `test_api.py` | The cellar, account settings, public pages showing only first names, admin-only settings |
| `test_auth.py` | Protection against forged requests, login rate limits behind a proxy, password changes and reset links, form uploads that name an unusual character set |
| `test_imports.py` | CSV imports (cellar and admin), size and row limits, uploads only read from people who are allowed to send them |
| `test_backup.py` | Damaged backups, staging a restore, applying or setting aside a staged restore |
| `test_push.py` | Which push addresses are allowed, the device limit, sending a reminder, stored secrets |
| `test_email.py` | Mail server timeouts and the drink-by reminder emails |
| `test_sso.py` | SSO sign-in, rejected tokens, and how unverified email addresses are handled |
| `test_startup.py` | What happens on restart: staged restores and trimming extra devices |
| `test_browser.py` | Imports and restore uploads in a real browser (optional, see below) |

Most tests share one app and database in the test process and create
their own users. The SSO and startup tests start the app in a separate
process on a free local port, because they need other settings or a
restart.

`oidc_provider.py` is the mock SSO provider and `helpers.py` starts it and
the app. Neither holds tests.

## The browser test

`test_browser.py` is skipped unless Node.js and Playwright are installed.
To include it:

```bash
cd tests/browser
npm install --no-save playwright
npx playwright install chromium
```

That creates `tests/browser/node_modules`, which can be deleted
afterwards.
