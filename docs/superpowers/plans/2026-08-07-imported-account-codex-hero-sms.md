# Imported Account Codex OAuth Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the user import existing OpenAI email/password/TOTP accounts, manually run proxy-isolated CloakBrowser Codex OAuth batches with Hero-SMS phone verification, and download the resulting credentials.

**Architecture:** Keep automatic registration unchanged. Add focused modules for credential parsing, proxy normalization/leasing, and password/TOTP browser login; wire them into new Accounts-page APIs and the existing Codex worker/export pipeline. Reuse the current SMS-Activate state machine for Hero-SMS and force local PKCE only for the imported-account workflow.

**Tech Stack:** Python 3.12, Flask, unittest, pyotp, curl_cffi, CloakBrowser/Playwright through the existing Selenium adapter, vanilla HTML/CSS/JavaScript.

---

## File Map

- Create `core/imported_accounts.py`: parse and validate imported OpenAI credentials without logging secrets.
- Create `core/proxy_leases.py`: normalize proxy formats and reserve exclusive proxies across concurrent batches.
- Create `core/imported_account_login.py`: classify credential-login pages and submit password/TOTP challenges.
- Modify `core/db.py`: upsert imported credentials and preserve them through existing account updates.
- Modify `webui/app.py`: add import and imported-account batch endpoints; redact secret presence to booleans.
- Modify `webui/templates/index.html`: add the Accounts import modal and manual start action.
- Modify `config/codex.py`, `config/env_loader.py`, `.env.example`, and `webui/config_editor.py`: expose Hero-SMS settings securely.
- Modify `core/sms_provider.py`: route the SMS-Activate protocol to Hero-SMS when selected.
- Modify `core/roxy_codex_oauth.py`, `core/codex_oauth.py`, and `core/codex_retry_service.py`: run local-PKCE Cloak credential login with the assigned proxy.
- Create `tests/test_imported_accounts.py`, `tests/test_imported_accounts_webui.py`, `tests/test_proxy_leases.py`, `tests/test_hero_sms_provider.py`, `tests/test_imported_account_login.py`, and `tests/test_imported_codex_batch.py`.

### Task 1: Parse and Persist Imported OpenAI Credentials

**Files:**
- Create: `core/imported_accounts.py`
- Modify: `core/db.py`
- Test: `tests/test_imported_accounts.py`

- [ ] **Step 1: Write failing parser and database tests**

```python
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import db
from core.imported_accounts import parse_imported_account_text


class ImportedAccountTests(unittest.TestCase):
    def test_parse_normalizes_totp_and_preserves_password_hyphens(self):
        text = "user@example.com----pa-ss-word----jbswy3dpehpk3pxp"
        records, errors = parse_imported_account_text(text)
        self.assertEqual(errors, [])
        self.assertEqual(records[0].email, "user@example.com")
        self.assertEqual(records[0].openai_password, "pa-ss-word")
        self.assertEqual(records[0].totp_secret, "JBSWY3DPEHPK3PXP")

    def test_invalid_totp_reports_line_without_echoing_secret(self):
        records, errors = parse_imported_account_text("user@example.com----secret----not-base32!")
        self.assertEqual(records, [])
        self.assertEqual(errors[0]["line"], 1)
        self.assertNotIn("not-base32", errors[0]["reason"])

    def test_upsert_inserts_then_updates_credentials(self):
        with tempfile.TemporaryDirectory() as td:
            accounts = Path(td) / "accounts.json"
            accounts.write_text("[]\n", encoding="utf-8")
            records, errors = parse_imported_account_text(
                "user@example.com----first-pass----JBSWY3DPEHPK3PXP"
            )
            self.assertEqual(errors, [])
            with patch.object(db, "_ACCOUNTS_JSON", accounts), patch.object(
                db, "_LEGACY_ACCOUNTS_JSON", Path(td) / "legacy.json"
            ):
                first = db.upsert_imported_accounts(records)
                self.assertEqual(first, {"inserted": 1, "updated": 0})
                records[0] = records[0].with_password("second-pass")
                second = db.upsert_imported_accounts(records)
                self.assertEqual(second, {"inserted": 0, "updated": 1})
                row = db.get_account_by_email("user@example.com")
                self.assertEqual(row["openai_password"], "second-pass")
                self.assertEqual(row["email_source"], "imported_openai")

                db.insert_account(email="user@example.com", access_token="token-after-oauth")
                persisted = db.get_account_by_email("user@example.com")
                self.assertEqual(persisted["openai_password"], "second-pass")
                self.assertEqual(persisted["totp_secret"], "JBSWY3DPEHPK3PXP")


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run the new tests and verify the missing module failure**

Run:

```bash
.venv/bin/python -m unittest tests.test_imported_accounts -v
```

Expected: FAIL with `ModuleNotFoundError: No module named 'core.imported_accounts'`.

- [ ] **Step 3: Implement the credential parser**

```python
# core/imported_accounts.py
from __future__ import annotations

import base64
import re
from dataclasses import dataclass, replace

import pyotp

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@dataclass(frozen=True)
class ImportedAccountRecord:
    line_no: int
    email: str
    openai_password: str
    totp_secret: str

    def with_password(self, password: str) -> "ImportedAccountRecord":
        return replace(self, openai_password=password)


def normalize_totp_secret(value: str) -> str:
    secret = "".join(str(value or "").split()).upper()
    if not secret:
        raise ValueError("2FA 密钥为空")
    padded = secret + "=" * ((8 - len(secret) % 8) % 8)
    try:
        base64.b32decode(padded, casefold=True)
        code = pyotp.TOTP(secret).now()
    except Exception as exc:
        raise ValueError("2FA 密钥不是有效的 Base32 TOTP Secret") from exc
    if len(code) != 6 or not code.isdigit():
        raise ValueError("2FA 密钥无法生成六位验证码")
    return secret


def parse_imported_account_text(text: str) -> tuple[list[ImportedAccountRecord], list[dict]]:
    records: list[ImportedAccountRecord] = []
    errors: list[dict] = []
    for line_no, raw in enumerate(str(text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            email, remainder = line.split("----", 1)
            password, raw_totp = remainder.rsplit("----", 1)
            email = email.strip().lower()
            password = password.strip()
            if not _EMAIL_RE.fullmatch(email):
                raise ValueError("邮箱格式无效")
            if not password:
                raise ValueError("OpenAI 密码为空")
            records.append(ImportedAccountRecord(
                line_no=line_no,
                email=email,
                openai_password=password,
                totp_secret=normalize_totp_secret(raw_totp),
            ))
        except ValueError as exc:
            errors.append({"line": line_no, "reason": str(exc)})
    return records, errors
```

- [ ] **Step 4: Add `db.upsert_imported_accounts` and preserve the fields**

```python
def upsert_imported_accounts(records) -> dict[str, int]:
    with _LOCK:
        rows = _load_accounts()
        inserted = 0
        updated = 0
        now = _now()
        for record in records:
            row = _find_by_email(rows, record.email)
            if row is None:
                row = {
                    "id": _next_id(rows),
                    "email": record.email,
                    "created_at": now,
                    "access_token": "",
                }
                rows.append(row)
                inserted += 1
            else:
                updated += 1
            row.update({
                "email_source": "imported_openai",
                "openai_password": record.openai_password,
                "totp_secret": record.totp_secret,
                "credentials_imported_at": row.get("credentials_imported_at") or now,
                "credentials_updated_at": now,
                "updated_at": now,
            })
            row["copy_line"] = _account_line(row)
        _save_accounts(rows)
        return {"inserted": inserted, "updated": updated}
```

Keep `insert_account`'s existing merge behavior so unknown imported fields survive later token/status writes. Do not add an `openai_password` fallback from the Outlook `password` field; the regression assertion above proves the two credential domains stay separate.

- [ ] **Step 5: Run tests and commit**

Run:

```bash
.venv/bin/python -m unittest tests.test_imported_accounts -v
```

Expected: 3 tests pass.

Commit:

```bash
git add core/imported_accounts.py core/db.py tests/test_imported_accounts.py
git commit -m "feat: import existing OpenAI credentials"
```

### Task 2: Add the Secure Import API and List Redaction

**Files:**
- Modify: `webui/app.py`
- Test: `tests/test_imported_accounts_webui.py`

- [ ] **Step 1: Write failing API tests**

```python
import unittest
from unittest.mock import patch

from webui.app import create_app


class ImportedAccountWebUiTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app(auth_code="test-auth").test_client()
        self.client.environ_base["HTTP_X_AUTH_CODE"] = "test-auth"

    @patch("core.db.upsert_imported_accounts", return_value={"inserted": 1, "updated": 0})
    def test_import_endpoint_returns_safe_counts(self, upsert):
        response = self.client.post("/api/accounts/import", json={
            "text": "user@example.com----password----JBSWY3DPEHPK3PXP"
        })
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["inserted"], 1)
        self.assertEqual(body["invalid"], 0)
        self.assertNotIn("password", response.get_data(as_text=True))
        upsert.assert_called_once()

    def test_compact_account_contains_flags_not_secrets(self):
        from webui.app import _compact_account_for_list
        result = _compact_account_for_list({
            "id": 1,
            "email": "user@example.com",
            "openai_password": "secret",
            "totp_secret": "BASE32SECRET",
        })
        self.assertTrue(result["has_openai_password"])
        self.assertTrue(result["totp_enabled"])
        self.assertNotIn("openai_password", result)
        self.assertNotIn("totp_secret", result)

    @patch("webui.app.db.list_accounts", return_value=[{
        "id": 1,
        "email": "user@example.com",
        "openai_password": "secret-password",
        "totp_secret": "BASE32SECRET",
        "access_token": "secret-token",
    }])
    def test_legacy_unpaged_list_is_also_redacted(self, _list_accounts):
        response = self.client.get("/api/accounts")
        body = response.get_json()
        self.assertTrue(body[0]["has_openai_password"])
        rendered = response.get_data(as_text=True)
        self.assertNotIn("secret-password", rendered)
        self.assertNotIn("BASE32SECRET", rendered)
        self.assertNotIn("secret-token", rendered)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Verify the route fails before implementation**

Run:

```bash
.venv/bin/python -m unittest tests.test_imported_accounts_webui -v
```

Expected: route test returns 404 and compact-account test fails on `has_openai_password`.

- [ ] **Step 3: Implement API parsing, safe results, and the presence flag**

```python
from core.imported_accounts import parse_imported_account_text


@app.post("/api/accounts/import")
def api_accounts_import():
    data = request.get_json(silent=True) or {}
    records, errors = parse_imported_account_text(data.get("text") or "")
    if not records:
        return jsonify({
            "ok": False,
            "error": "未解析到有效账号",
            "inserted": 0,
            "updated": 0,
            "invalid": len(errors),
            "errors": errors,
        }), 400
    # Within one payload the last occurrence wins; earlier duplicates are skipped.
    deduped_by_email = {}
    for record in records:
        deduped_by_email[record.email] = record
    unique_records = list(deduped_by_email.values())
    counts = db.upsert_imported_accounts(unique_records)
    return jsonify({
        "ok": True,
        **counts,
        "parsed": len(unique_records),
        "invalid": len(errors),
        "skipped": len(records) - len(unique_records),
        "errors": errors,
    })
```

Add this member to `_compact_account_for_list`:

```python
"has_openai_password": bool(str(row.get("openai_password") or "").strip()),
```

Change the legacy unpaged branch of `/api/accounts` to use the same compact serializer:

```python
rows = db.list_accounts(limit=limit, archived=archived, plan_filter=plan_filter, q=q)
return jsonify([_compact_account_for_list(row) for row in rows])
```

This is required because returning the raw legacy `db.list_accounts` result would expose the newly stored password and the existing TOTP/token fields.

- [ ] **Step 4: Run API and authentication tests, then commit**

Run:

```bash
.venv/bin/python -m unittest tests.test_imported_accounts_webui tests.test_webui_auth -v
```

Expected: all tests pass.

Commit:

```bash
git add webui/app.py tests/test_imported_accounts_webui.py
git commit -m "feat: expose secure imported account API"
```

### Task 3: Build the Accounts Import Modal

**Files:**
- Modify: `webui/templates/index.html`
- Test: `tests/test_imported_accounts_webui.py`

- [ ] **Step 1: Add a failing template contract test**

```python
    def test_accounts_page_contains_import_modal_contract(self):
        response = self.client.get("/")
        html = response.get_data(as_text=True)
        self.assertIn('id="btnImportAccountsV2"', html)
        self.assertIn('id="accountsImportModal"', html)
        self.assertIn("email----OpenAI密码----TOTP密钥", html)
        self.assertIn("/api/accounts/import", html)
```

- [ ] **Step 2: Run the contract test and confirm failure**

Run:

```bash
.venv/bin/python -m unittest tests.test_imported_accounts_webui.ImportedAccountWebUiTests.test_accounts_page_contains_import_modal_contract -v
```

Expected: FAIL because the import button is absent.

- [ ] **Step 3: Add the button, modal, and submit behavior**

Add this command to the Accounts `批量` group:

```html
<button type="button" class="jobs-tb-btn jobs-tb-btn--primary" id="btnImportAccountsV2" title="导入已有 OpenAI 账号">导入账号</button>
```

Add a modal beside the existing Outlook import modal, reusing the established modal classes:

```html
<div id="accountsImportModal" class="hidden" role="dialog" aria-modal="true" aria-labelledby="accountsImportTitle">
  <div class="outlook-import-dialog" role="document">
    <div class="outlook-import-head">
      <div class="outlook-import-head-main">
        <h3 id="accountsImportTitle">导入已有 OpenAI 账号</h3>
        <p>每行格式：email----OpenAI密码----TOTP密钥。导入不会自动接码或扣费。</p>
      </div>
      <button type="button" class="outlook-import-close" id="btnCloseAccountsImport" aria-label="关闭">×</button>
    </div>
    <div class="outlook-import-body">
      <div class="outlook-import-result" id="accountsImportResult"></div>
      <label class="outlook-import-field">
        <span>账号数据</span>
        <textarea id="accountsImportText" placeholder="email----OpenAI密码----TOTP密钥"></textarea>
      </label>
    </div>
    <div class="outlook-import-foot">
      <button type="button" class="jobs-tb-btn" id="btnCancelAccountsImport">取消</button>
      <button type="button" class="jobs-tb-btn jobs-tb-btn--primary" id="btnSubmitAccountsImport">导入</button>
    </div>
  </div>
</div>
```

Add exact open, close, and submit handlers:

```javascript
function setAccountsImportOpen(open) {
  const modal = $('#accountsImportModal');
  if (!modal) return;
  modal.classList.toggle('hidden', !open);
  updateModalScrollLock();
  if (open) setTimeout(() => $('#accountsImportText')?.focus(), 50);
}

async function importExistingAccounts() {
  const text = $('#accountsImportText')?.value || '';
  if (!text.trim()) { showToast('请粘贴账号数据'); return; }
  const button = $('#btnSubmitAccountsImport');
  if (button) button.disabled = true;
  try {
    const result = await api('/api/accounts/import', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({text}),
    });
    const message = `新增 ${result.inserted || 0}，更新 ${result.updated || 0}，无效 ${result.invalid || 0}`;
    $('#accountsImportResult').innerHTML = `<div class="banner info">${esc(message)}</div>`;
    $('#accountsImportText').value = '';
    loadAccounts(); loadSummary();
    showToast(`账号导入完成：${message}`);
  } catch (error) {
    $('#accountsImportResult').innerHTML = `<div class="banner warn">${esc(error.message)}</div>`;
  } finally {
    if (button) button.disabled = false;
  }
}
```

Bind the controls and close behavior explicitly:

```javascript
bind('btnImportAccountsV2', () => setAccountsImportOpen(true));
bind('btnCloseAccountsImport', () => setAccountsImportOpen(false));
bind('btnCancelAccountsImport', () => setAccountsImportOpen(false));
bind('btnSubmitAccountsImport', importExistingAccounts);
const accountsImportModal = $('#accountsImportModal');
accountsImportModal?.addEventListener('click', event => {
  if (event.target === accountsImportModal) setAccountsImportOpen(false);
});
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !accountsImportModal?.classList.contains('hidden')) {
    setAccountsImportOpen(false);
  }
});
```

- [ ] **Step 4: Run the WebUI tests and commit**

Run:

```bash
.venv/bin/python -m unittest tests.test_imported_accounts_webui -v
```

Expected: all tests pass.

Commit:

```bash
git add webui/templates/index.html tests/test_imported_accounts_webui.py
git commit -m "feat: add imported account modal"
```

### Task 4: Normalize and Exclusively Lease Proxies

**Files:**
- Create: `core/proxy_leases.py`
- Modify: `config/proxy.py`
- Test: `tests/test_proxy_leases.py`

- [ ] **Step 1: Write failing normalization and lease tests**

```python
import unittest

from core.proxy_leases import ProxyLeaseRegistry, mask_proxy, normalize_proxy_url


class ProxyLeaseTests(unittest.TestCase):
    def test_normalize_cliproxy_form(self):
        value = normalize_proxy_url("host.example:3010:user-name:password-value")
        self.assertEqual(value, "http://user-name:password-value@host.example:3010")

    def test_credentials_are_masked(self):
        self.assertEqual(
            mask_proxy("http://user:password@host.example:3010"),
            "http://***:***@host.example:3010",
        )

    def test_leases_are_exclusive_and_shortage_returns_none(self):
        registry = ProxyLeaseRegistry(lambda: [
            "host.example:3010:user-a:pass-a",
            "host.example:3010:user-b:pass-b",
        ])
        first = registry.reserve("account-1")
        second = registry.reserve("account-2")
        self.assertNotEqual(first, second)
        self.assertIsNone(registry.reserve("account-3"))
        registry.release("account-1")
        self.assertEqual(registry.reserve("account-3"), first)

    def test_failed_preflight_rotates_before_login(self):
        registry = ProxyLeaseRegistry(lambda: [
            "host.example:3010:user-a:pass-a",
            "host.example:3010:user-b:pass-b",
        ])
        checked = []

        def checker(proxy):
            checked.append(proxy)
            return proxy.endswith("pass-b@host.example:3010")

        selected = registry.reserve_working("account-1", checker, max_attempts=2)
        self.assertEqual(selected, "http://user-b:pass-b@host.example:3010")
        self.assertEqual(len(checked), 2)


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run tests and verify the missing module failure**

Run:

```bash
.venv/bin/python -m unittest tests.test_proxy_leases -v
```

Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement normalization, masking, and thread-safe leases**

```python
# core/proxy_leases.py
from __future__ import annotations

import threading
from urllib.parse import quote, urlsplit


def normalize_proxy_url(raw: str) -> str:
    value = str(raw or "").strip()
    if not value:
        raise ValueError("代理为空")
    if "://" in value:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https", "socks5", "socks5h"}:
            raise ValueError("代理协议仅支持 http/https/socks5/socks5h")
        if not parsed.hostname or not parsed.port:
            raise ValueError("代理地址缺少主机或端口")
        return value
    parts = value.split(":", 3)
    if len(parts) != 4:
        raise ValueError("代理需为 host:port:user:password")
    host, port, user, password = (part.strip() for part in parts)
    if not host or not port.isdigit() or not user or not password:
        raise ValueError("代理字段不完整")
    return f"http://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}"


def mask_proxy(proxy: str) -> str:
    parsed = urlsplit(normalize_proxy_url(proxy))
    auth = "***:***@" if parsed.username is not None else ""
    return f"{parsed.scheme}://{auth}{parsed.hostname}:{parsed.port}"


class ProxyLeaseRegistry:
    def __init__(self, pool_loader):
        self._pool_loader = pool_loader
        self._lock = threading.RLock()
        self._leases: dict[str, str] = {}

    def reserve(self, account_key: str, excluded: set[str] | None = None) -> str | None:
        key = str(account_key)
        excluded = excluded or set()
        with self._lock:
            if key in self._leases:
                return self._leases[key]
            leased = set(self._leases.values())
            pool = list(dict.fromkeys(normalize_proxy_url(value) for value in self._pool_loader() if str(value).strip()))
            selected = next((value for value in pool if value not in leased and value not in excluded), None)
            if selected is not None:
                self._leases[key] = selected
            return selected

    def release(self, account_key: str) -> None:
        with self._lock:
            self._leases.pop(str(account_key), None)

    def reserve_working(self, account_key: str, checker, *, max_attempts: int = 3) -> str | None:
        excluded: set[str] = set()
        for _ in range(max(1, int(max_attempts))):
            candidate = self.reserve(account_key, excluded=excluded)
            if candidate is None:
                return None
            if checker(candidate):
                return candidate
            excluded.add(candidate)
            self.release(account_key)
        return None
```

Expose one global registry backed by `config.proxy.PROXY_POOL`, and make `config.proxy.pick_proxy()` normalize values before returning them. Add `preflight_proxy(proxy, timeout=10)` in this module; it performs a proxied `GET https://auth.openai.com/` with `curl_cffi.requests.Session`, returns `True` for any HTTP response below 500, catches transport errors without logging the raw URL, and always closes its temporary session. The imported batch calls `registry.reserve_working(account_id, preflight_proxy, max_attempts=3)` before submitting any browser or SMS work.

- [ ] **Step 4: Run tests and commit**

Run:

```bash
.venv/bin/python -m unittest tests.test_proxy_leases -v
```

Expected: 3 tests pass.

Commit:

```bash
git add core/proxy_leases.py config/proxy.py tests/test_proxy_leases.py
git commit -m "feat: lease one proxy per imported account"
```

### Task 5: Add Hero-SMS as an Explicit Provider

**Files:**
- Modify: `config/codex.py`
- Modify: `config/env_loader.py`
- Modify: `.env.example`
- Modify: `webui/config_editor.py`
- Modify: `webui/templates/index.html`
- Modify: `core/sms_provider.py`
- Test: `tests/test_hero_sms_provider.py`

- [ ] **Step 1: Write failing Hero-SMS adapter and config tests**

```python
import unittest
from unittest.mock import patch

from config import codex as codex_config
from config import env_loader
from core import sms_provider
from webui import config_editor


class FakeResponse:
    status_code = 200

    def __init__(self, text):
        self.text = text


class FakeHttp:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, params=None):
        self.calls.append({"url": url, "params": dict(params or {})})
        return FakeResponse(self.responses.pop(0))


class HeroSmsProviderTests(unittest.TestCase):
    def test_config_registers_hero_secret_and_fields(self):
        self.assertIn("HERO_SMS_API_KEY", env_loader.SECRET_ENV_KEYS)
        fields = {field["key"]: field for field in config_editor.EDITABLE_FIELDS}
        self.assertTrue(fields["HERO_SMS_API_KEY"]["secret"])
        self.assertIn("HERO_SMS_API_BASE", fields)

    def test_get_number_uses_hero_sms_activate_endpoint(self):
        http = FakeHttp(["ACCESS_NUMBER:act-1:12025550123"])
        with patch.object(codex_config, "SMS_PROVIDER", "hero"), patch.object(
            codex_config, "HERO_SMS_API_BASE", "https://hero-sms.com/stubs/handler_api.php"
        ), patch.object(codex_config, "HERO_SMS_API_KEY", "hero-key"), patch.object(
            codex_config, "SMS_SERVICE", "dr"
        ), patch.object(codex_config, "SMS_COUNTRY", "187"):
            activation_id, phone = sms_provider.acquire_number(http=http)
        self.assertEqual((activation_id, phone), ("act-1", "12025550123"))
        self.assertEqual(http.calls[0]["params"]["api_key"], "hero-key")
        self.assertEqual(http.calls[0]["params"]["service"], "dr")

    def test_no_balance_raises_specific_error(self):
        http = FakeHttp(["NO_BALANCE"])
        with patch.object(codex_config, "SMS_PROVIDER", "hero"), patch.object(
            codex_config, "HERO_SMS_API_BASE", "https://hero-sms.com/stubs/handler_api.php"
        ), patch.object(codex_config, "HERO_SMS_API_KEY", "hero-key"):
            with self.assertRaises(sms_provider.SmsNoBalanceError):
                sms_provider.acquire_number(http=http)

    def test_no_numbers_raises_specific_error(self):
        http = FakeHttp(["NO_NUMBERS"])
        with patch.object(codex_config, "SMS_PROVIDER", "hero"), patch.object(
            codex_config, "HERO_SMS_API_KEY", "hero-key"
        ):
            with self.assertRaises(sms_provider.SmsNoNumbersError):
                sms_provider.acquire_number(http=http)

    @patch("core.sms_provider.time.sleep", return_value=None)
    def test_wait_complete_and_cancel_use_hero_endpoint(self, _sleep):
        http = FakeHttp(["STATUS_WAIT_CODE", "STATUS_OK:123456", "ACCESS_ACTIVATION"])
        with patch.object(codex_config, "SMS_PROVIDER", "hero"), patch.object(
            codex_config, "HERO_SMS_API_BASE", "https://hero-sms.com/stubs/handler_api.php"
        ), patch.object(codex_config, "HERO_SMS_API_KEY", "hero-key"):
            code = sms_provider.wait_for_sms_code("act-1", http=http, max_wait=2, poll_interval=1)
            sms_provider.complete("act-1", http=http)
        self.assertEqual(code, "123456")
        self.assertEqual([call["params"]["action"] for call in http.calls], [
            "getStatus", "getStatus", "setStatus",
        ])

    def test_wait_timeout_is_specific(self):
        http = FakeHttp([])
        with patch.object(codex_config, "SMS_PROVIDER", "hero"), patch.object(
            codex_config, "HERO_SMS_API_KEY", "hero-key"
        ):
            with self.assertRaises(sms_provider.SmsCodeTimeout):
                sms_provider.wait_for_sms_code("act-1", http=http, max_wait=-1, poll_interval=1)

    def test_cancel_sets_status_eight(self):
        http = FakeHttp(["ACCESS_CANCEL"])
        with patch.object(codex_config, "SMS_PROVIDER", "hero"), patch.object(
            codex_config, "HERO_SMS_API_KEY", "hero-key"
        ):
            sms_provider.cancel("act-1", http=http, background=False)
        self.assertEqual(http.calls[0]["params"]["status"], "8")


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run the tests and confirm failure**

Run:

```bash
.venv/bin/python -m unittest tests.test_hero_sms_provider -v
```

Expected: missing Hero config fields and requests still target GrizzlySMS.

- [ ] **Step 3: Add secure Hero-SMS configuration**

Add defaults to `config/codex.py`:

```python
HERO_SMS_API_BASE: str = "https://hero-sms.com/stubs/handler_api.php"
HERO_SMS_API_KEY: str = env_str("HERO_SMS_API_KEY", "")
```

Add both fields to `apply_env_overrides`, add `HERO_SMS_API_KEY` to `SECRET_ENV_KEYS`, document both in `.env.example`, and add WebUI fields under the `接码平台` group. Update the provider help to `hero / grizzly / l / h` and the UI subsection mapping so `HERO_` fields render under `Hero-SMS`.

- [ ] **Step 4: Generalize the existing text-protocol request function**

```python
def _sms_activate_settings() -> tuple[str, str, str]:
    provider = _provider()
    if provider == "hero":
        return (
            str(getattr(_cfg, "HERO_SMS_API_BASE", "") or "").strip(),
            str(getattr(_cfg, "HERO_SMS_API_KEY", "") or "").strip(),
            "Hero-SMS",
        )
    return (
        str(getattr(_cfg, "SMS_API_BASE", "") or "").strip(),
        str(getattr(_cfg, "SMS_API_KEY", "") or "").strip(),
        "GrizzlySMS",
    )


def _request_sms_activate(http: CurlSession, params: dict) -> str:
    api_base, api_key, provider_name = _sms_activate_settings()
    if not api_base:
        raise SmsProviderError(f"{provider_name} API 地址为空")
    if not api_key:
        raise SmsProviderError(f"{provider_name} API Key 为空")
    request_params = {"api_key": api_key, **params}
    response = http.get(api_base, params=request_params)
    if response.status_code != 200:
        raise SmsProviderError(f"{provider_name} HTTP {response.status_code}: {(response.text or '')[:200]}")
    text = (response.text or "").strip()
    if text == "NO_BALANCE":
        raise SmsNoBalanceError(f"{provider_name} 余额不足（NO_BALANCE）")
    if text == "NO_NUMBERS":
        raise SmsNoNumbersError(f"{provider_name} 暂无可用号码（NO_NUMBERS）")
    if text in {"BAD_KEY", "BAD_ACTION", "BAD_SERVICE", "BAD_STATUS", "NO_ACTIVATION"}:
        raise SmsProviderError(f"{provider_name} 请求失败：{text}")
    return text
```

Use `_request_sms_activate` for the non-`l`/`h` branches of acquire, status polling, completion, and cancellation. Change `_do_cancel_sync` to accept an already supplied `http` session when `background=False`, so cancellation is deterministic and testable; background cancellation still creates and closes its own session. Keep every error and log message free of the API key and full request URL.

- [ ] **Step 5: Run SMS tests and commit**

Run:

```bash
.venv/bin/python -m unittest tests.test_hero_sms_provider tests.test_sms_provider_h -v
```

Expected: all Hero and existing H-provider tests pass.

Commit:

```bash
git add config/codex.py config/env_loader.py .env.example webui/config_editor.py webui/templates/index.html core/sms_provider.py tests/test_hero_sms_provider.py
git commit -m "feat: integrate Hero-SMS provider"
```

### Task 6: Implement Imported Password and TOTP Login

**Files:**
- Create: `core/imported_account_login.py`
- Modify: `core/roxy_codex_oauth.py`
- Test: `tests/test_imported_account_login.py`

- [ ] **Step 1: Write failing state and TOTP tests**

```python
import unittest
from unittest.mock import patch

from core.imported_account_login import classify_login_state, current_totp


class ImportedAccountLoginTests(unittest.TestCase):
    def test_classifies_password_and_totp_states(self):
        self.assertEqual(classify_login_state({"url": "/log-in/password", "has_password": True}), "password")
        self.assertEqual(classify_login_state({"url": "/mfa", "has_otp": True, "text": "Authenticator app"}), "totp")
        self.assertEqual(classify_login_state({"url": "/email-verification", "has_otp": True}), "email_otp_unsupported")
        self.assertEqual(classify_login_state({"url": "/add-phone"}), "accepted")

    @patch("time.time", return_value=1786089600)
    def test_current_totp_returns_six_digits(self, _time):
        code = current_totp("JBSWY3DPEHPK3PXP")
        self.assertEqual(len(code), 6)
        self.assertTrue(code.isdigit())


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run tests and verify the missing module failure**

Run:

```bash
.venv/bin/python -m unittest tests.test_imported_account_login -v
```

Expected: FAIL with `ModuleNotFoundError`.

- [ ] **Step 3: Implement state classification and browser form submission**

```python
# core/imported_account_login.py
from __future__ import annotations

import time

import pyotp


def current_totp(secret: str) -> str:
    return pyotp.TOTP(str(secret or "").strip().replace(" ", "").upper()).at(int(time.time()))


def classify_login_state(state: dict) -> str:
    url = str(state.get("url") or "").lower()
    text = str(state.get("text") or "").lower()
    if any(value in url for value in ("add-phone", "phone-verification", "workspace", "consent", "localhost:1455")):
        return "accepted"
    if state.get("has_password"):
        return "password"
    if state.get("has_otp") and "email-verification" in url:
        return "email_otp_unsupported"
    if state.get("has_otp") and any(value in f"{url} {text}" for value in ("mfa", "totp", "authenticator", "two-factor", "2fa")):
        return "totp"
    if state.get("has_otp"):
        return "email_otp_unsupported"
    if state.get("invalid_password"):
        return "invalid_password"
    return "waiting"


def login_with_imported_credentials(
    driver,
    *,
    openai_password: str,
    totp_secret: str,
    timeout: int = 90,
) -> str:
    """Drive password/TOTP pages and return the first accepted state name."""
    deadline = time.time() + max(1, int(timeout))
    submitted_password = False
    submitted_totp = False
    while time.time() < deadline:
        state = _snapshot(driver)
        kind = classify_login_state(state)
        if kind == "accepted":
            return kind
        if kind == "invalid_password":
            raise RuntimeError("OpenAI 密码无效")
        if kind == "email_otp_unsupported":
            raise RuntimeError("账号要求邮箱 OTP，当前导入格式不包含邮箱取码能力")
        if kind == "password" and not submitted_password:
            _submit_input(driver, "password", openai_password)
            submitted_password = True
        elif kind == "totp" and not submitted_totp:
            _fill_otp(driver, current_totp(totp_secret))
            submitted_totp = True
        time.sleep(0.25)
    raise RuntimeError("OpenAI 密码/TOTP 登录超时")
```

Implement `login_with_imported_credentials` using private `_snapshot`, `_visible_inputs`, `_submit_input`, and `_fill_otp` helpers. `_snapshot` returns only URL, normalized page text, and boolean field/error flags; it never returns field values. `_submit_input` requires exactly one visible matching password field and submits its nearest form. `_fill_otp` supports either one autocomplete/code input or six single-digit visible inputs. Generate `current_totp(totp_secret)` only after the classifier returns `totp`, then wait for a state transition before generating another code. Raise `RuntimeError("账号要求邮箱 OTP，当前导入格式不包含邮箱取码能力")` for `email_otp_unsupported`, `RuntimeError("OpenAI 密码无效")` for `invalid_password`, and a generic timeout that contains no credential values.

- [ ] **Step 4: Wire credential login into the shared Roxy/Cloak OAuth flow**

Extend both `run_roxy_codex_oauth` functions with:

```python
imported_credentials: dict | None = None,
auth_source_override: str | None = None,
```

Resolve the authorization source with:

```python
auth_source = str(auth_source_override or proto._codex_auth_url_source()).strip().lower()
```

Replace the login dispatch with:

```python
if imported_credentials:
    _fill_imported_account_credentials(
        driver,
        email=email,
        openai_password=str(imported_credentials["openai_password"]),
        totp_secret=str(imported_credentials["totp_secret"]),
        auth_url=auth_url,
    )
else:
    _fill_email_and_otp(driver, email, otp_provider, auth_url)
```

`_fill_imported_account_credentials` uses existing `_maybe_accept`, `_type_email_address`, and `_submit_email_step`, then calls `login_with_imported_credentials(driver, openai_password=openai_password, totp_secret=totp_secret)`. Add fake-driver tests that assert password submission, one-field TOTP submission, six-field TOTP submission, email-OTP rejection, invalid-password rejection, and that exception/log text contains neither supplied secret.

- [ ] **Step 5: Run login tests and compile the OAuth modules**

Run:

```bash
.venv/bin/python -m unittest tests.test_imported_account_login -v
.venv/bin/python -m py_compile core/imported_account_login.py core/roxy_codex_oauth.py
```

Expected: tests pass and compilation exits 0.

Commit:

```bash
git add core/imported_account_login.py core/roxy_codex_oauth.py tests/test_imported_account_login.py
git commit -m "feat: log in imported accounts with password and TOTP"
```

### Task 7: Wire Manual Imported-Account Batches to Cloak, Proxies, and Local PKCE

**Files:**
- Modify: `core/codex_oauth.py`
- Modify: `core/codex_retry_service.py`
- Modify: `webui/app.py`
- Modify: `webui/templates/index.html`
- Test: `tests/test_imported_codex_batch.py`

- [ ] **Step 1: Write failing worker and route tests**

```python
import unittest
from unittest.mock import patch

from webui.app import create_app


class ImportedCodexBatchTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app(auth_code="test-auth").test_client()
        self.client.environ_base["HTTP_X_AUTH_CODE"] = "test-auth"

    @patch("webui.app._imported_batch_config_error", return_value=None)
    @patch("core.db.get_account")
    @patch("core.proxy_leases.registry.reserve")
    def test_batch_skips_missing_credentials_and_proxy_shortage(self, reserve, get_account, _config_error):
        get_account.side_effect = [
            {"id": 1, "email": "ready@example.com", "email_source": "imported_openai", "openai_password": "p", "totp_secret": "S"},
            {"id": 2, "email": "missing@example.com", "email_source": "imported_openai", "openai_password": "", "totp_secret": "S"},
        ]
        reserve.side_effect = ["http://u:p@host:3010"]
        response = self.client.post("/api/codex/imported-bulk", json={"account_ids": [1, 2], "workers": 1})
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["started_count"], 1)
        self.assertEqual(len(body["skipped"]), 1)

    @patch("webui.app._imported_batch_config_error", return_value="Hero-SMS API Key 为空")
    @patch("core.proxy_leases.registry.reserve")
    def test_batch_rejects_missing_hero_key_before_reserving_proxy(self, reserve, _config_error):
        response = self.client.post("/api/codex/imported-bulk", json={"account_ids": [1], "workers": 1})
        self.assertEqual(response.status_code, 400)
        reserve.assert_not_called()

    @patch("core.proxy_leases.registry.reserve_working", return_value="http://u:p@host:3010")
    @patch("core.codex_oauth.run_codex_oauth")
    @patch("core.db.get_account", return_value={
        "id": 1,
        "email": "ready@example.com",
        "email_source": "imported_openai",
        "openai_password": "p",
        "totp_secret": "S",
    })
    def test_worker_forces_cloak_local_pkce_and_proxy(self, _get_account, run_oauth, _reserve_working):
        from core.codex_retry_service import run_imported_worker
        run_oauth.return_value = {"ok": True, "status": "success"}
        run_imported_worker(1, "http://u:p@host:3010")
        kwargs = run_oauth.call_args.kwargs
        self.assertEqual(kwargs["driver_override"], "cloak")
        self.assertEqual(kwargs["auth_source_override"], "local")
        self.assertEqual(kwargs["proxy"], "http://u:p@host:3010")
        self.assertEqual(kwargs["imported_account_id"], 1)

    @patch("core.proxy_leases.registry.release")
    @patch("core.proxy_leases.registry.reserve_working", return_value=None)
    @patch("core.db.get_account", return_value={"id": 1, "email": "ready@example.com"})
    def test_worker_releases_lease_when_all_proxy_preflights_fail(self, _get_account, _reserve, release):
        from core.codex_retry_service import run_imported_worker
        result = run_imported_worker(1, "http://u:p@host:3010")
        self.assertFalse(result["ok"])
        release.assert_called_once_with("1")

    def test_sms_number_is_not_acquired_before_phone_page(self):
        from core import roxy_codex_oauth

        class FakeHttp:
            def close(self):
                pass

        with patch.object(roxy_codex_oauth.sms_provider, "_http", return_value=FakeHttp()), patch.object(
            roxy_codex_oauth.sms_provider, "acquire_number"
        ) as acquire, patch.object(
            roxy_codex_oauth, "_has_strict_add_phone_form", return_value=False
        ), patch.object(
            roxy_codex_oauth, "_is_phone_code_page", return_value=False
        ), patch.object(roxy_codex_oauth.time, "time", side_effect=[0.0, 9.0]):
            roxy_codex_oauth._do_phone_verification_if_present(object())
        acquire.assert_not_called()


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 2: Run tests and verify route/function failures**

Run:

```bash
.venv/bin/python -m unittest tests.test_imported_codex_batch -v
```

Expected: route 404 and `run_imported_worker` import failure.

- [ ] **Step 3: Add explicit override parameters to `run_codex_oauth`**

Extend its signature with:

```python
imported_account_id: int | None = None,
driver_override: str | None = None,
auth_source_override: str | None = None,
```

Load and validate the imported account before driver dispatch:

```python
imported_credentials = None
if imported_account_id is not None:
    from core import db
    account = db.get_account(int(imported_account_id))
    if not account or str(account.get("email") or "").lower() != str(email).lower():
        return _codex_result(status="failed", email=email, message="导入账号不存在或邮箱不匹配")
    if not account.get("openai_password") or not account.get("totp_secret"):
        return _codex_result(status="failed", email=email, message="导入账号缺少 OpenAI 密码或 TOTP")
    imported_credentials = {
        "openai_password": account["openai_password"],
        "totp_secret": account["totp_secret"],
    }
```

Use `driver_override` instead of the global driver when supplied, and pass `imported_credentials` plus `auth_source_override` through the Cloak/Roxy branch.

- [ ] **Step 4: Add the imported-account worker with guaranteed cleanup**

```python
def run_imported_worker(account_id: int, proxy: str, *, batch_label: str | None = None) -> dict:
    account = db.get_account(int(account_id))
    if not account:
        return {"ok": False, "status": "failed", "message": "账号不存在"}
    email = str(account.get("email") or "").strip()
    try:
        from core.proxy_leases import mask_proxy, preflight_proxy, registry
        working_proxy = registry.reserve_working(str(account_id), preflight_proxy, max_attempts=3)
        if not working_proxy:
            db.update_account_codex_status(email, "failed", "代理预检失败或没有可用独占代理")
            return {"ok": False, "status": "failed", "message": "代理预检失败或没有可用独占代理"}
        logger.info("[Codex 导入账号] 代理预检通过：%s", mask_proxy(working_proxy))
        return run_worker(
            email,
            batch_label=batch_label,
            imported_account_id=int(account_id),
            proxy=working_proxy,
            driver_override="cloak",
            auth_source_override="local",
        )
    finally:
        from core.proxy_leases import registry
        registry.release(str(account_id))
```

Extend `run_worker` with `imported_account_id`, `proxy`, `driver_override`, and `auth_source_override` keyword arguments and forward them unchanged to `run_codex_oauth`. Do not include `callback_url` in its result log and do not log an OAuth code preview in `roxy_codex_oauth.py`; log only whether each value was present. Replace phone-number and SMS-code log values with masked/presence-only messages. Ensure every proxy log uses only `mask_proxy(proxy)`.

- [ ] **Step 5: Add `/api/codex/imported-bulk` and the manual UI action**

Add `_imported_batch_config_error()` returning a safe Chinese error string unless `SMS_PROVIDER == "hero"`, `HERO_SMS_API_KEY` is nonempty, and the normalized proxy pool is nonempty. The route validates integer `account_ids`, deduplicates them in request order, clamps workers to `1..20`, accepts only `email_source="imported_openai"` rows with both credential fields, calls the existing retry-service `reserve(email)` plus `proxy_leases.registry.reserve(str(account_id))`, marks accepted rows `retrying`, and submits `run_imported_worker(account_id, proxy, batch_label=batch_id)` to a bounded executor. It returns `started`, `started_count`, and safe `{id, email, reason}` skipped records. If submission fails, or email reservation succeeds but proxy reservation fails, release both reservations immediately. Each future catches and records its own failure so one account cannot cancel sibling futures.

Add this Accounts toolbar button:

```html
<button type="button" class="jobs-tb-btn jobs-tb-btn--primary" id="btnStartImportedCodexV2" disabled title="使用导入密码、TOTP、代理和 Hero-SMS 执行 Codex 授权">开始接码/授权</button>
```

Bind it to:

```javascript
async function startImportedCodexBatch() {
  const ids = Array.from(ACCOUNT_SELECTED);
  if (!ids.length) { showToast('请先选择导入账号'); return; }
  const workers = getCodexBulkWorkers();
  if (!confirm(`开始为 ${ids.length} 个导入账号执行 Codex 授权？\n\n并发：${workers}\n到达手机验证页后会消耗 Hero-SMS 余额。`)) return;
  const result = await api('/api/codex/imported-bulk', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({account_ids: ids, workers}),
  });
  showToast(result.message || `已启动 ${result.started_count || 0} 个账号`);
  loadAccounts();
  const first = (result.started || [])[0];
  if (first?.email) openRetryLog(first.email);
}
```

- [ ] **Step 6: Run batch tests and commit**

Run:

```bash
.venv/bin/python -m unittest tests.test_imported_codex_batch tests.test_imported_accounts_webui -v
```

Expected: all tests pass.

Commit:

```bash
git add core/codex_oauth.py core/codex_retry_service.py webui/app.py webui/templates/index.html tests/test_imported_codex_batch.py
git commit -m "feat: run imported Codex authorization batches"
```

### Task 8: Configure the Local Runtime and Verify End to End Without Spending Balance

**Files:**
- Modify locally only: `.env`
- Read from user attachment: `C:/Users/Mcrose/.codex/attachments/ef9c0f76-446b-4127-af16-7f18fd429e7d/pasted-text.txt`
- Modify: `README.md`

- [ ] **Step 1: Run the complete automated test suite**

Run:

```bash
.venv/bin/python -m unittest discover -s tests -v
```

Expected: all tests pass with no real OpenAI, proxy, or Hero-SMS calls.

- [ ] **Step 2: Run static validation**

Run:

```bash
.venv/bin/python -m compileall -q core config webui main.py web.py
node --check sentinel/sentinel-runner.js
git diff --check
```

Expected: all commands exit 0.

- [ ] **Step 3: Import the supplied proxy pool through the local config writer**

Read the attachment, normalize each nonempty line with `normalize_proxy_url`, confirm 1,000 valid unique values, and call `config.env_loader.write_env_values({"PROXY_POOL": "\n".join(values)})`. Do not print or commit the resulting value. Then reload configuration and assert `len(config.proxy.PROXY_POOL) == 1000`.

- [ ] **Step 4: Set non-secret workflow defaults**

Write these local values through the WebUI config API or config writer:

```text
CODEX_OAUTH_DRIVER=cloak
CODEX_AUTH_URL_SOURCE=local
SMS_PROVIDER=hero
HERO_SMS_API_BASE=https://hero-sms.com/stubs/handler_api.php
HERO_SMS_SERVICE=dr
CLOAK_HEADLESS=True
CLOAK_USE_PROXY=True
```

Leave `HERO_SMS_API_KEY` empty until the user enters it in the WebUI. The API must refuse to start a batch while it is empty.

- [ ] **Step 5: Document the manual workflow**

Add a concise README section covering account format, proxy formats, Hero-SMS settings, manual start, no-email-pool behavior, local credential storage, and the rule that import alone never consumes balance.

- [ ] **Step 6: Restart and verify the running WebUI**

Run:

```bash
bash webui.sh restart
bash webui.sh status
```

Expected: WebUI runs on `http://127.0.0.1:5000`.

Verify from Windows with an authenticated session:

- login returns the Accounts page;
- the import modal opens and fits desktop and mobile viewports;
- a test-client import writes only to a patched temporary account store;
- the real Accounts list API contains boolean secret flags, never secret values;
- starting without a Hero-SMS key returns a safe validation error before browser or SMS calls;
- the service log contains no proxy passwords, OpenAI passwords, TOTP secrets, or API keys.

- [ ] **Step 7: Commit documentation and report the live-test boundary**

Commit:

```bash
git add README.md
git commit -m "docs: explain imported Codex authorization workflow"
```

Report that one-account live authorization remains pending until the user supplies a Hero-SMS API key and imports at least one real account. Do not purchase a number or submit a real account automatically.
