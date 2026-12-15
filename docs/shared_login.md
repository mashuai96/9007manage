# Shared Web Login for Port 5000

Password/TOTP account liveness and AT refresh use the login phase from
`account-login-worker`, the same phase used before its reset-2FA operation.
The adapter enables `preferEmailPasswordAlternative` and calls only
`loginChatGptWebWithPasswordTotp()`.

When offered, the one-use browser worker clicks the password choice on the
email verification page. The shared implementation transfers the updated
cookies back into the protocol session, clears stale transport cookies, and
continues password, TOTP, workspace selection and the Web callback on the
same proxy. The operation returns a Web AT. It does not reset 2FA, log out
sessions, or request a Codex refresh token.

The password choice worker uses a bounded 60-second request budget, reserving
time to click and confirm the password form. It no longer abandons the offered
choice after a fixed ten seconds when the page loads slowly. It still clicks
only a visible, enabled password option on the email page, without guessing a
password URL, clicking resend/reset, or replaying the click.

## Runtime

Both directories must remain together under `ACCOUNT_LOGIN_REFERENCE_ROOT`:

```text
account-login-worker/
third_party/gpt_auth_bridge/
```

The default is the sibling `sub9007/wuli29008` checkout. On this machine that
is `F:\code\AI\sub9007\wuli29008`, visible in WSL as
`/mnt/f/code/AI/sub9007/wuli29008`. No source copy is maintained in 5000.
Moving this application requires keeping both shared directories and their
dependencies, or setting `ACCOUNT_LOGIN_REFERENCE_ROOT` to their new root.

The reference package requires Node.js 22.19+ and its npm dependencies
(`npm ci --omit=dev` in `third_party/gpt_auth_bridge`). Python workers use
5000's current Python interpreter, with curl_cffi, Playwright and Chromium.
The reference Python dependency manifest is
`third_party/gpt_auth_bridge/requirements.txt`.

Optional settings:

- `ACCOUNT_LOGIN_REFERENCE_ROOT`: shared checkout root; WSL accepts a Windows path.
- `ACCOUNT_LOGIN_NODE`: Node executable name or path, default `node`.
- `ACCOUNT_LOGIN_TIMEOUT_SECONDS`: per-login deadline, default 240, bounded to 30-600.
- `ACCOUNT_LOGIN_CHROMIUM`: explicit browser executable for this flow when needed.
  This installation uses `/home/mashuai/.cache/ms-playwright/chromium-1248/chrome-linux64/chrome`.

Each login owns a Node process and an isolated reference flow. At most two
shared logins run at once in each WebUI process. Credentials and the selected
proxy travel through stdin; Web session results return through stdout.
Neither credentials nor Cookie storage are written to adapter files. Workers
and browser contexts are closed on success, failure and timeout.

Missing email verification, incorrect credentials, network blocks and runtime
failures remain login failures. Only the reference's structured upstream
account-deactivated/deleted/banned codes mark the account as deactivated.

The 5000 adapter passes only the URL path into the shared MFA challenge
classifier. An OAuth callback's code/state query can contain `mfa` or `2fa`
without being another challenge. The original callback URL is preserved for
session completion, and MFA errors, missing continuations, challenge pages
and returns to the login/password page still fail validation. Failure logs
include only allowlisted MFA response flags and route categories, never the
callback query, raw response, credentials or tokens.

## Verification

Run from the application directory in WSL:

```sh
node tools/reference-login.mjs /mnt/f/code/AI/sub9007/wuli29008 --check
.venv/bin/python -B -m unittest discover -s tests -p 'test_reference_account_login.py' -v
.venv/bin/python -B -m unittest discover -s tests -p 'test_account_liveness_credentials.py' -v
node --test tests/reference-login.test.mjs
```

`--check` imports the shared runtime without contacting upstream or logging in.
The reference tests `password-alternative.test.mjs` and
`password_alternative_browser_test.py` exercise Cookie bridging and real
browser clicks using local fixtures, without account credentials.
