# Hero-SMS Country and Price Picker Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let an imported-account Codex batch choose a live Hero-SMS country and maximum price before any number is purchased, while making pre-authorization account status unambiguous.

**Architecture:** Add a server-side Hero-SMS catalog function and authenticated JSON endpoint so the API key never reaches the browser. Validate batch-scoped SMS options at the route, pass them explicitly through the imported worker and OAuth browser path, and use them in `getNumber`. Reuse the existing modal style for a searchable/sortable picker and keep real liveness failures visible with clearer labels.

**Tech Stack:** Python 3.12, Flask, curl_cffi, unittest, vanilla HTML/CSS/JavaScript.

---

### Task 1: Hero-SMS Catalog and Maximum Price

**Files:**
- Modify: `core/sms_provider.py`
- Modify: `webui/app.py`
- Test: `tests/test_hero_sms_provider.py`
- Test: `tests/test_imported_codex_batch.py`

- [ ] **Step 1: Write failing provider and endpoint tests**

Add tests that provide fake `getCountries` and `getPrices` JSON responses, then assert that `list_hero_sms_options(service="dr")` returns only priced countries with `country`, `name`, `price`, `count`, and `physical_count`. Add a WebUI test asserting `GET /api/sms/hero-options` returns the safe catalog without an API key.

- [ ] **Step 2: Run tests and verify the missing behavior**

Run: `.venv/bin/python -m unittest tests.test_hero_sms_provider tests.test_imported_codex_batch -v`

Expected: failures because `list_hero_sms_options` and `/api/sms/hero-options` do not exist.

- [ ] **Step 3: Implement the provider catalog and endpoint**

Implement:

```python
def list_hero_sms_options(service: str | None = None, http: CurlSession | None = None) -> list[dict]:
    service_code = str(service or _cfg.HERO_SMS_SERVICE or "dr").strip()
    countries = json.loads(_request_sms_activate(http, {"action": "getCountries"}))
    prices = json.loads(_request_sms_activate(http, {"action": "getPrices", "service": service_code}))
    # Join by country code, normalize safe fields, and sort by price/name.
```

Expose the result from `GET /api/sms/hero-options`; reject non-Hero configuration or a missing key before making requests.

- [ ] **Step 4: Add an explicit `max_price` argument to number acquisition**

Change the signature to:

```python
def acquire_number(http=None, service=None, country=None, max_price=None):
```

Use the explicit value when provided and otherwise preserve `SMS_MAX_PRICE` behavior.

- [ ] **Step 5: Run focused tests**

Run: `.venv/bin/python -m unittest tests.test_hero_sms_provider tests.test_imported_codex_batch -v`

Expected: all focused tests pass.

### Task 2: Pass Batch-Scoped SMS Options to the Phone Purchase

**Files:**
- Modify: `webui/app.py`
- Modify: `core/codex_retry_service.py`
- Modify: `core/codex_oauth.py`
- Modify: `core/roxy_codex_oauth.py`
- Test: `tests/test_imported_codex_batch.py`

- [ ] **Step 1: Write failing route and propagation tests**

Post `sms_country="187"` and `sms_max_price="0.22"` to `/api/codex/imported-bulk`, run the deferred batch, and assert the worker receives both values. Add propagation tests from `run_imported_worker` through `run_worker`, `run_codex_oauth`, and `run_roxy_codex_oauth`, ending with:

```python
acquire.assert_called_once_with(http, service="dr", country="187", max_price="0.22")
```

Add invalid country/price tests that assert no account or proxy reservation occurs.

- [ ] **Step 2: Run the propagation tests and verify failure**

Run: `.venv/bin/python -m unittest tests.test_imported_codex_batch -v`

Expected: failures because the batch parameters are not accepted or forwarded.

- [ ] **Step 3: Implement explicit propagation**

Add `sms_service`, `sms_country`, and `sms_max_price` keyword arguments to the imported batch worker, shared worker, OAuth entry, Roxy/Cloak OAuth entry, and phone-verification helper. Log only the non-secret service, country, and ceiling. Call:

```python
sms_provider.acquire_number(
    http,
    service=sms_service,
    country=sms_country,
    max_price=sms_max_price,
)
```

- [ ] **Step 4: Run focused tests**

Run: `.venv/bin/python -m unittest tests.test_imported_codex_batch tests.test_hero_sms_provider -v`

Expected: all focused tests pass.

### Task 3: Picker Modal and Accurate Imported-Account Status

**Files:**
- Modify: `webui/templates/index.html`
- Test: `tests/test_imported_accounts_webui.py`

- [ ] **Step 1: Write failing HTML contract tests**

Assert that the Accounts page contains `heroSmsPickerModal`, `/api/sms/hero-options`, `heroSmsCountry`, `heroSmsMaxPrice`, and batch JSON fields `sms_country` and `sms_max_price`. Assert that imported rows can render `待 Codex 授权` and proxy errors can render `查活: 代理失败`.

- [ ] **Step 2: Run tests and verify the picker contract is absent**

Run: `.venv/bin/python -m unittest tests.test_imported_accounts_webui -v`

Expected: the new contract assertions fail.

- [ ] **Step 3: Implement the modal and status presentation**

Open the modal from `startImportedCodexBatch`, load the live catalog, provide search plus a country select/table, populate the maximum-price number input from the selected row, and submit only after the user confirms. On imported rows without a token, render `待 Codex 授权`; retain actual liveness failures and classify proxy connection messages as `查活: 代理失败`.

- [ ] **Step 4: Run WebUI and focused tests**

Run: `.venv/bin/python -m unittest tests.test_imported_accounts_webui tests.test_imported_codex_batch tests.test_hero_sms_provider -v`

Expected: all focused tests pass.

### Task 4: Verification and Local Restart

**Files:**
- Verify all modified files.

- [ ] **Step 1: Run the complete test suite**

Run: `.venv/bin/python -m unittest discover -s tests -v`

Expected: all tests pass without purchasing a real number.

- [ ] **Step 2: Run static checks**

Run: `.venv/bin/python -m compileall -q core config webui main.py web.py && git diff --check`

Expected: exit code 0.

- [ ] **Step 3: Restart the local WSL service**

Run: `bash webui.sh restart && bash webui.sh status`

Expected: WebUI reports running on `http://127.0.0.1:5000`.

- [ ] **Step 4: Verify the live catalog without purchasing a number**

Load the authenticated Accounts page, select the imported account, open the picker, and confirm that regions, prices, and inventory render. Do not submit the authorization batch during verification.
