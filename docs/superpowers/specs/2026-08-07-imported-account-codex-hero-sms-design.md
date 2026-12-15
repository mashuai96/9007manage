# Imported Account Codex OAuth with Hero-SMS

## Goal

Provide a manual workflow for existing OpenAI accounts:

1. Import `email----openai_password----totp_secret` records on the Accounts page.
2. Select imported accounts and explicitly start a batch Codex OAuth task.
3. Log in with the imported password and time-based OTP through a local CloakBrowser session.
4. Use one proxy per account and Hero-SMS when OpenAI requests phone verification.
5. Save and export the resulting Codex OAuth credentials.

The workflow does not create OpenAI accounts, generate mailboxes, or consume the existing email registration pool.

## Scope

### In Scope

- Accounts-page import for existing OpenAI credentials.
- Separate storage for the OpenAI password and existing `totp_secret` storage.
- Batch selection, concurrency control, status, logs, stop, and retry.
- CloakBrowser credential and TOTP login in WSL.
- Hero-SMS support through its SMS-Activate-compatible API.
- Proxy-pool normalization and exclusive per-batch assignment.
- Codex credential persistence and download through the existing Codex UI.

### Out of Scope

- Changes to automatic account registration.
- Outlook, generic-email, or other mailbox-pool import for this workflow.
- Email OTP fallback for imported accounts.
- Credential-login support for every existing browser driver in the first version.
- Live automated tests that spend Hero-SMS balance or modify real OpenAI accounts.

## User Interface

The Accounts page gets an `Import Accounts` command. It opens a modal accepting one account per line:

```text
email----openai_password----totp_secret
```

`----` is the canonical separator. A single hyphen is not accepted because passwords may contain hyphens. Blank lines and comment lines are ignored.

The import result reports inserted, updated, invalid, and skipped rows. Importing an existing email updates its OpenAI password and TOTP secret. Import never starts a network task or purchases a phone number.

Imported rows show only whether a password and TOTP secret are configured. The list API does not return either secret.

The Accounts toolbar gets a manual `Start Codex / SMS` action. The user selects accounts, chooses concurrency, and confirms the batch. The confirmation states how many accounts and proxies will be used and warns that Hero-SMS balance may be consumed. Existing log, stop, retry, Codex status, and export controls remain available.

Before confirmation, the action opens a Hero-SMS picker populated from the live `getCountries` and `getPrices` responses for service `dr`. Each option shows the Chinese country/region name, provider country code, current unit price, and available inventory. The chosen unit price is copied into an editable maximum-price field and is sent with the batch as `maxPrice`, so a price increase fails safely instead of spending above the approved ceiling. The selection is scoped to that batch and does not rewrite global SMS settings.

Imported accounts without an access token are labelled `待 Codex 授权` instead of looking like ordinary failed registrations. A real liveness-check failure remains visible; proxy connection failures are labelled as proxy failures so they are not confused with an invalid OpenAI account.

## Data Model and Security

Imported accounts use `email_source="imported_openai"` and store:

- `email`
- `openai_password`
- `totp_secret`
- import/update timestamps
- Codex task status and errors

`openai_password` is distinct from the existing Outlook mailbox `password`. Existing account JSON storage is already excluded from Git; the new field stays in that local runtime store. Hero-SMS keys and the proxy pool are saved in `.env`, which is also excluded from Git.

Password, TOTP secret, Hero-SMS key, and proxy credentials must never appear in list responses or logs. Logs may show the account email, proxy host, task state, and masked identifiers.

TOTP secrets are normalized by removing spaces and uppercasing. Import validates Base32 decoding and verifies that a current six-digit code can be generated. Invalid rows do not modify existing records.

## Proxy Pool

The proxy pool accepts both:

```text
host:port:user:password
http://user:password@host:port
socks5h://user:password@host:port
```

The four-part Cliproxy form is normalized to an authenticated HTTP proxy URL. The supplied attachment contains 1,000 valid unique credential lines on one gateway; raw credentials are not committed to the repository.

At batch start, the server takes a snapshot of normalized, deduplicated proxies and assigns one unused proxy to each account. A proxy remains fixed for the entire account task. Concurrent accounts do not share a proxy. If accounts exceed available proxies, excess accounts are skipped rather than run directly or reuse a proxy.

Proxy connectivity is checked before account login and before any Hero-SMS purchase. A failed proxy may be replaced with another unused proxy up to a bounded retry count. The chosen proxy is reserved until the account task ends.

## Credential Login

The first version uses `CODEX_OAUTH_DRIVER="cloak"` and local PKCE authorization. The batch worker loads the imported account record by ID without logging its secrets, launches an isolated CloakBrowser profile with the assigned proxy, and performs:

1. Open the Codex authorization URL.
2. Submit the imported OpenAI email.
3. Choose password login when the site offers passwordless and password alternatives.
4. Submit the imported OpenAI password.
5. When a TOTP/MFA challenge appears, generate a fresh code from `totp_secret` immediately before submission.
6. Continue through workspace selection and consent.
7. If OpenAI requests phone verification, invoke Hero-SMS.
8. Capture the localhost callback, exchange the authorization code, and persist the credential JSON.

Accounts that are social-login-only, have invalid passwords, or reject the TOTP code fail without purchasing a phone number. Email OTP fallback is intentionally excluded because this workflow does not import mailbox access.

## Hero-SMS Integration

Hero-SMS officially supports the SMS-Activate protocol at:

```text
https://hero-sms.com/stubs/handler_api.php
```

The configuration surface adds:

- `SMS_PROVIDER=hero`
- `HERO_SMS_API_BASE`
- `HERO_SMS_API_KEY`
- `HERO_SMS_SERVICE`, defaulting to the OpenAI service code `dr`
- country code
- maximum price, wait time, poll interval, and retry count

The existing provider abstraction is reused for `getNumber`, `getStatus`, and `setStatus`. Hero-specific configuration is explicit rather than presented as GrizzlySMS.

The provider also exposes a redacted country-price catalog for the WebUI. The API key stays server-side. Batch-selected `country` and `maxPrice` values are validated at the WebUI boundary and passed explicitly through the imported-account worker and browser OAuth flow to `getNumber`.

A number is purchased only after the browser reaches the phone-verification page. The worker submits the number, polls for the SMS code, submits the code, and then completes the activation. Rejected numbers and timeouts are cancelled and may be retried according to configuration. No-balance and no-number responses stop the affected account with a clear error.

## Batch Flow

1. Validate selected account IDs and imported credentials.
2. Snapshot and reserve distinct proxies.
3. Queue at most one task per selected account.
4. Start up to the requested concurrency.
5. Preflight proxy connectivity.
6. Run CloakBrowser password/TOTP login.
7. Purchase and consume Hero-SMS only if the phone page appears.
8. Save Codex credentials and update account status.
9. Release proxy reservation, close the browser, and cancel any unfinished activation.

A failure in one account does not cancel other batch tasks. Manual stop closes the browser and attempts to cancel a pending Hero-SMS activation.

## Error Handling

- Import errors include line number and a safe reason without echoing passwords or TOTP values.
- Missing Hero-SMS configuration or an empty proxy pool prevents task start. If the pool is smaller than the selection, only accounts with an exclusive proxy are started and the rest are reported as skipped.
- Proxy failures occur before phone purchase whenever possible.
- Login, password, and TOTP failures are distinct task states.
- Hero-SMS no-balance, no-number, timeout, rejected-code, and cancel failures are distinguished.
- Browser cleanup, proxy release, and activation cleanup run in `finally` paths.
- Export failures preserve the successful OAuth callback details needed for a retry without exposing tokens in logs.

## Testing

Automated tests cover:

- account-line parsing, validation, insert, and update;
- Base32 TOTP validation and generation;
- compact API redaction of imported secrets;
- proxy normalization, deduplication, exclusive allocation, and insufficient-pool behavior;
- Hero-SMS response parsing for success, wait, no balance, no numbers, timeout, completion, and cancellation;
- batch validation, status transitions, stop behavior, and per-account failure isolation;
- the rule that Hero-SMS is not called before the phone-verification page;
- the import API and Accounts-page modal behavior.

All external OpenAI, proxy, and Hero-SMS calls are mocked in automated tests. After configuration, live validation starts with one user-selected account. A larger batch is only started manually after that smoke test succeeds.

## Success Criteria

- Existing accounts can be imported without mailbox credentials.
- Import has no external side effects.
- A selected imported account can complete Codex OAuth using password, TOTP, proxy, and Hero-SMS when phone verification is required.
- The resulting Codex credential can be downloaded from the existing Codex UI.
- Batch tasks do not reuse proxies concurrently or leak sensitive values.
- Automatic registration behavior remains unchanged.
