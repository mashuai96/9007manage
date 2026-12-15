from __future__ import annotations

import logging
import time
from urllib.parse import urlsplit

import pyotp

logger = logging.getLogger(__name__)


_TRANSIENT_NAVIGATION_ERRORS = (
    "execution context was destroyed",
    "most likely because of a navigation",
    "frame was detached",
)
_AUTHORIZE_WAIT_REFRESH_SECONDS = 8.0
_AUTHORIZE_WAIT_PROXY_ROTATE_SECONDS = 60.0
_PASSWORD_RETRY_SECONDS = 15.0
_PASSWORD_TRANSITION_REFRESH_SECONDS = 8.0
_PASSWORD_TRANSITION_PROXY_ROTATE_SECONDS = 45.0


def _is_transient_navigation_error(exc: BaseException) -> bool:
    text = str(exc or "").lower()
    return any(value in text for value in _TRANSIENT_NAVIGATION_ERRORS)


def current_totp(secret: str) -> str:
    normalized = "".join(str(secret or "").split()).upper()
    return pyotp.TOTP(normalized).at(int(time.time()))


def classify_login_state(state: dict) -> str:
    url = str(state.get("url") or "").lower()
    parsed_url = urlsplit(url)
    hostname = str(parsed_url.hostname or "").lower()
    path = str(parsed_url.path or "").lower()
    text = str(state.get("text") or "").lower()
    challenge = state.get("challenge") or any(
        value in f"{url} {text}"
        for value in (
            "just a moment",
            "checking your browser",
            "verify you are human",
            "cloudflare",
            "请稍候",
            "お待ちください",
        )
    )
    if state.get("invalid_password"):
        return "invalid_password"
    if state.get("invalid_otp"):
        return "invalid_totp"
    if any(
        value in path
        for value in (
            "add-phone",
            "phone-verification",
            "/workspace",
        )
    ) or (
        hostname in {"localhost", "127.0.0.1"}
        and parsed_url.port == 1455
    ) or (
        (hostname == "chatgpt.com" or hostname.endswith(".chatgpt.com"))
        and not path.startswith("/auth/")
        and not challenge
        and not state.get("has_password")
        and not state.get("has_otp")
    ):
        return "accepted"
    if (
        state.get("accepted_hint")
        and not challenge
        and hostname == "auth.openai.com"
        and any(value in path for value in ("oauth", "authorize", "consent"))
    ):
        return "authorize"
    if state.get("has_password"):
        return "password"
    if state.get("has_password_option"):
        return "choose_password"
    if state.get("has_email"):
        return "email"
    if state.get("has_otp") and (
        "email-verification" in url
        or any(value in text for value in ("check your email", "sent to your email", "发送到您的邮箱"))
    ):
        return "email_otp_unsupported"
    if state.get("has_otp") and any(
        value in f"{url} {text}"
        for value in ("/mfa", "totp", "authenticator", "two-factor", "2fa", "验证器")
    ):
        return "totp"
    if state.get("has_otp"):
        return "email_otp_unsupported"
    return "waiting"


def _snapshot(driver) -> dict:
    result = driver.execute_script(
        r"""
        /* imported-account-snapshot */
        const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
          && getComputedStyle(el).visibility !== 'hidden'
          && getComputedStyle(el).display !== 'none'
          && !el.disabled && !el.readOnly;
        const inputs = [...document.querySelectorAll('input')].filter(visible);
        const attrs = el => [
          el.type, el.name, el.id, el.autocomplete, el.inputMode,
          el.getAttribute('aria-label'), el.getAttribute('placeholder')
        ].join(' ').toLowerCase();
        const buttons = [...document.querySelectorAll('button,a,[role="button"],[role="link"]')].filter(visible);
        const buttonText = el => [
          el.textContent, el.getAttribute('aria-label'), el.getAttribute('title'),
          el.getAttribute('data-testid'), el.getAttribute('data-dd-action-name'),
          el.getAttribute('name'), el.getAttribute('value')
        ].join(' ').replace(/\s+/g, ' ').trim().toLowerCase();
        const text = (document.body?.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 2500);
        const lower = text.toLowerCase();
        const otpInputs = inputs.filter(el => /one-time|otp|code|numeric|verification|totp/.test(attrs(el)));
        const passwordOptions = buttons.filter(el => {
          const value = buttonText(el);
          return !/forgot|reset|忘记|重置/.test(value) && (
            /use.*password|password.*instead|continue.*password|login.*password/.test(value)
            || /使用密码|改用密码|パスワードを使用/.test(value)
          );
        });
        return {
          url: location.href,
          text,
          has_email: inputs.some(el => el.type === 'email' || /(^|\s)(email|username)(\s|$)/.test(attrs(el))),
          has_password: inputs.some(el => el.type === 'password' || /current-password/.test(attrs(el))),
          has_otp: otpInputs.length > 0,
          otp_count: otpInputs.length,
          has_password_option: passwordOptions.length > 0,
          invalid_password: /invalid password|incorrect password|wrong password|密码无效|密码错误/.test(lower),
          invalid_otp: /invalid code|incorrect code|code.*expired|验证码错误|验证码已过期/.test(lower),
          challenge: /just a moment|checking your browser|verify you are human|cloudflare|请稍候|お待ちください/.test(lower),
          accepted_hint: inputs.length === 0 && buttons.some(el => /allow|authorize|continue|允许|授权/.test(buttonText(el))),
        };
        """
    )
    return result if isinstance(result, dict) else {}


def _submit_field(driver, field_kind: str, value: str) -> None:
    result = driver.execute_script(
        r"""
        /* imported-account-submit-field */
        const kind = String(arguments[0] || '');
        const value = String(arguments[1] || '');
        const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
          && getComputedStyle(el).visibility !== 'hidden'
          && getComputedStyle(el).display !== 'none'
          && !el.disabled && !el.readOnly;
        const all = [...document.querySelectorAll('input')].filter(visible);
        const attrs = el => [
          el.type, el.name, el.id, el.autocomplete, el.inputMode,
          el.getAttribute('aria-label'), el.getAttribute('placeholder')
        ].join(' ').toLowerCase();
        const fields = kind === 'password'
          ? all.filter(el => el.type === 'password' || el.autocomplete === 'current-password')
          : kind === 'email'
            ? all.filter(el => el.type === 'email' || /(^|\s)(email|username)(\s|$)/.test(attrs(el)))
            : all.filter(el => /one-time|otp|code|numeric|verification|totp/.test([
              el.type, el.name, el.id, el.autocomplete, el.inputMode,
              el.getAttribute('aria-label'), el.getAttribute('placeholder')
            ].join(' ').toLowerCase()));
        if (fields.length !== 1) return {ok:false, reason:`expected_one_${kind}_field`, count:fields.length};
        const field = fields[0];
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
        field.focus();
        if (setter) setter.call(field, value); else field.value = value;
        field.dispatchEvent(new Event('input', {bubbles:true}));
        field.dispatchEvent(new Event('change', {bubbles:true}));
        const form = field.form || field.closest('form');
        if (form?.requestSubmit) form.requestSubmit();
        else {
          const submit = form?.querySelector('button[type="submit"],input[type="submit"]')
            || [...document.querySelectorAll('button[type="submit"],input[type="submit"]')].find(visible);
          if (submit) submit.click(); else field.dispatchEvent(new KeyboardEvent('keydown', {key:'Enter', code:'Enter', bubbles:true}));
        }
        return {ok:true};
        """,
        field_kind,
        value,
    )
    if not isinstance(result, dict) or not result.get("ok"):
        raise RuntimeError(f"无法提交 OpenAI {field_kind} 输入框")


def _fill_otp(driver, code: str) -> None:
    result = driver.execute_script(
        r"""
        /* imported-account-fill-otp */
        const code = String(arguments[0] || '');
        const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
          && getComputedStyle(el).visibility !== 'hidden'
          && getComputedStyle(el).display !== 'none'
          && !el.disabled && !el.readOnly;
        const attrs = el => [
          el.type, el.name, el.id, el.autocomplete, el.inputMode,
          el.getAttribute('aria-label'), el.getAttribute('placeholder')
        ].join(' ').toLowerCase();
        const fields = [...document.querySelectorAll('input')].filter(visible)
          .filter(el => /one-time|otp|code|numeric|verification|totp|tel/.test(attrs(el)));
        if (fields.length !== 1 && fields.length < code.length) {
          return {ok:false, reason:'otp_fields_missing', count:fields.length};
        }
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
        const setValue = (field, value) => {
          field.focus();
          if (setter) setter.call(field, value); else field.value = value;
          try {
            field.dispatchEvent(new InputEvent('input', {bubbles:true, inputType:'insertText', data:value}));
          } catch (_) {
            field.dispatchEvent(new Event('input', {bubbles:true}));
          }
          field.dispatchEvent(new Event('change', {bubbles:true}));
          field.dispatchEvent(new KeyboardEvent('keyup', {key:value.slice(-1), bubbles:true}));
        };
        if (fields.length === 1) setValue(fields[0], code);
        else code.split('').forEach((digit, index) => setValue(fields[index], digit));
        const form = fields[0].form || fields[0].closest('form');
        const submit = form?.querySelector('button[type="submit"],input[type="submit"]')
          || [...document.querySelectorAll('button[type="submit"],input[type="submit"]')].find(visible);
        if (!form && !submit) return {ok:false, reason:'otp_submit_missing', count:fields.length};
        setTimeout(() => {
          if (submit && !submit.disabled) submit.click();
          else if (form?.requestSubmit) form.requestSubmit();
          else {
            fields[fields.length - 1].dispatchEvent(new KeyboardEvent('keydown', {key:'Enter', code:'Enter', bubbles:true}));
            fields[fields.length - 1].dispatchEvent(new KeyboardEvent('keyup', {key:'Enter', code:'Enter', bubbles:true}));
          }
        }, 250);
        return {ok:true, count:fields.length, hasForm:!!form, hasSubmit:!!submit};
        """,
        code,
    )
    if not isinstance(result, dict) or not result.get("ok"):
        raise RuntimeError("找不到可用的 TOTP 输入框")


def _choose_password(driver) -> None:
    result = driver.execute_script(
        r"""
        /* imported-account-choose-password */
        const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
          && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
          && !el.disabled && String(el.getAttribute('aria-disabled') || '').toLowerCase() !== 'true';
        const text = el => [
          el.textContent, el.getAttribute('aria-label'), el.getAttribute('title'),
          el.getAttribute('data-testid'), el.getAttribute('data-dd-action-name'),
          el.getAttribute('name'), el.getAttribute('value')
        ].join(' ').replace(/\s+/g, ' ').trim().toLowerCase();
        const candidate = [...document.querySelectorAll('button,a,[role="button"],[role="link"]')]
          .filter(visible).find(el => {
            const value = text(el);
            return !/forgot|reset|忘记|重置/.test(value) && (
              /use.*password|password.*instead|continue.*password|login.*password/.test(value)
              || /使用密码|改用密码|パスワードを使用/.test(value)
            );
          });
        if (!candidate) return {ok:false};
        candidate.scrollIntoView({block:'center'});
        candidate.click();
        return {ok:true};
        """
    )
    if not isinstance(result, dict) or not result.get("ok"):
        raise RuntimeError("页面未找到使用密码登录入口")


def _accept_authorization(driver) -> None:
    result = driver.execute_script(
        r"""
        /* imported-account-accept-authorization */
        const url = new URL(location.href);
        const onAuthorizationPage = url.hostname === 'auth.openai.com'
          && /oauth|authorize|consent/.test(url.pathname.toLowerCase());
        if (!onAuthorizationPage) return {ok:false, reason:'not_authorization_page'};
        const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
          && getComputedStyle(el).visibility !== 'hidden'
          && getComputedStyle(el).display !== 'none'
          && !el.disabled && String(el.getAttribute('aria-disabled') || '').toLowerCase() !== 'true';
        const inputs = [...document.querySelectorAll('input')].filter(visible)
          .filter(el => !['hidden', 'submit', 'button'].includes(String(el.type || '').toLowerCase()));
        if (inputs.length) return {ok:false, reason:'credential_inputs_present', count:inputs.length};
        const text = el => [
          el.textContent, el.getAttribute('aria-label'), el.getAttribute('title'),
          el.getAttribute('data-testid'), el.getAttribute('data-dd-action-name'),
          el.getAttribute('name'), el.getAttribute('value')
        ].join(' ').replace(/\s+/g, ' ').trim().toLowerCase();
        const candidates = [...document.querySelectorAll('button,input[type="submit"],[role="button"]')]
          .filter(visible)
          .filter(el => el.matches('button[type="submit"],input[type="submit"]')
            || /allow|authorize|continue|accept|confirm|允许|授权|同意|继续|許可|承認|続行/.test(text(el)));
        if (candidates.length !== 1) return {ok:false, reason:'expected_one_authorization_action', count:candidates.length};
        candidates[0].scrollIntoView({block:'center'});
        candidates[0].click();
        return {ok:true};
        """
    )
    if not isinstance(result, dict) or not result.get("ok"):
        reason = str(result.get("reason") or "unknown") if isinstance(result, dict) else "unknown"
        raise RuntimeError(f"OpenAI 授权确认页无法安全提交: {reason}")


def login_with_imported_credentials(
    driver,
    *,
    openai_password: str,
    totp_secret: str,
    email: str | None = None,
    timeout: int = 90,
    poll_interval: float = 0.25,
    totp_retry_interval: float = 20.0,
) -> str:
    deadline = time.time() + max(1, int(timeout))
    password_attempts = 0
    last_password_submitted_at = 0.0
    submitted_email = False
    chose_password = False
    totp_attempts = 0
    last_totp_submitted_at = 0.0
    last_state: dict = {}
    last_kind = ""
    authorize_wait_seen_at: float | None = None
    authorize_wait_refresh_used = False
    password_transition_seen_at: float | None = None
    password_transition_refresh_used = False
    while time.time() < deadline:
        try:
            last_state = _snapshot(driver)
            kind = classify_login_state(last_state)
        except Exception as exc:
            if not _is_transient_navigation_error(exc):
                raise
            time.sleep(max(0.0, float(poll_interval)))
            continue
        if kind != last_kind:
            safe_url = str(last_state.get("url") or "").split("?", 1)[0][:200]
            logger.info("[密码/TOTP登录] 页面状态：%s url=%s", kind, safe_url or "-")
            last_kind = kind
        if kind == "waiting":
            current_url = urlsplit(str(last_state.get("url") or ""))
            on_authorize_transition = (
                str(current_url.hostname or "").lower() == "auth.openai.com"
                and "/api/accounts/authorize" in str(current_url.path or "").lower()
            )
            on_empty_password_transition = (
                password_attempts > 0
                and str(current_url.hostname or "").lower() == "auth.openai.com"
                and "/log-in/password" in str(current_url.path or "").lower()
                and not any(
                    bool(last_state.get(key))
                    for key in ("has_email", "has_password", "has_password_option", "has_otp")
                )
            )
            if on_authorize_transition:
                now = time.time()
                authorize_wait_seen_at = authorize_wait_seen_at or now
                if now - authorize_wait_seen_at >= _AUTHORIZE_WAIT_PROXY_ROTATE_SECONDS:
                    raise RuntimeError("OpenAI authorize 中间页等待超时，需更换代理")
                if (
                    not authorize_wait_refresh_used
                    and now - authorize_wait_seen_at >= _AUTHORIZE_WAIT_REFRESH_SECONDS
                ):
                    logger.warning("[密码/TOTP登录] authorize 中间页持续无表单，刷新一次后继续等待")
                    driver.refresh()
                    authorize_wait_refresh_used = True
                    time.sleep(max(0.5, float(poll_interval)))
                    continue
            else:
                authorize_wait_seen_at = None
            if on_empty_password_transition:
                now = time.time()
                password_transition_seen_at = password_transition_seen_at or now
                if (
                    not password_transition_refresh_used
                    and now - password_transition_seen_at >= _PASSWORD_TRANSITION_REFRESH_SECONDS
                ):
                    logger.warning("[密码/TOTP登录] 密码提交后页面无可用表单，刷新一次确认转场状态")
                    driver.refresh()
                    password_transition_refresh_used = True
                    time.sleep(max(0.5, float(poll_interval)))
                    continue
                if now - password_transition_seen_at >= _PASSWORD_TRANSITION_PROXY_ROTATE_SECONDS:
                    raise RuntimeError(
                        "auth login_with transition stalled after password submit; rotate proxy/profile"
                    )
            else:
                password_transition_seen_at = None
        else:
            authorize_wait_seen_at = None
            password_transition_seen_at = None
        if kind == "accepted":
            return kind
        if kind == "authorize":
            _accept_authorization(driver)
            logger.info("[密码/TOTP登录] 已确认 OpenAI 授权页")
            time.sleep(max(0.5, float(poll_interval)))
            continue
        if kind == "invalid_password":
            raise RuntimeError("OpenAI 密码无效")
        if kind == "invalid_totp":
            if totp_attempts >= 3:
                raise RuntimeError("OpenAI TOTP 验证码连续无效或已过期")
            kind = "totp"
        if kind == "email_otp_unsupported":
            raise RuntimeError("账号要求邮箱 OTP，当前导入格式不包含邮箱取码能力")
        if kind == "email" and not submitted_email:
            if not str(email or "").strip():
                raise RuntimeError("OpenAI 登录要求再次输入邮箱，但调用方未提供账号邮箱")
            _submit_field(driver, "email", str(email).strip())
            submitted_email = True
            logger.info("[密码/TOTP登录] 已提交账号邮箱")
        elif kind == "choose_password" and not chose_password:
            _choose_password(driver)
            chose_password = True
        elif kind == "password" and (
            password_attempts == 0
            or time.time() - last_password_submitted_at >= _PASSWORD_RETRY_SECONDS
        ):
            if password_attempts >= 3:
                raise RuntimeError("OpenAI 密码提交 3 次后仍停留在密码页")
            _submit_field(driver, "password", openai_password)
            password_attempts += 1
            last_password_submitted_at = time.time()
            logger.info("[密码/TOTP登录] 已提交账号密码（第 %s/3 次）", password_attempts)
        elif kind == "totp" and (
            totp_attempts == 0
            or time.time() - last_totp_submitted_at >= max(0.0, float(totp_retry_interval))
        ):
            if totp_attempts >= 3:
                raise RuntimeError("OpenAI TOTP 提交 3 次后仍停留在 MFA 页面")
            _fill_otp(driver, current_totp(totp_secret))
            totp_attempts += 1
            last_totp_submitted_at = time.time()
            logger.info("[密码/TOTP登录] 已提交动态 TOTP（第 %s/3 次）", totp_attempts)
        time.sleep(max(0.0, float(poll_interval)))
    safe_state = {
        "url": str(last_state.get("url") or "").split("?", 1)[0][:200],
        "has_email": bool(last_state.get("has_email")),
        "has_password": bool(last_state.get("has_password")),
        "has_password_option": bool(last_state.get("has_password_option")),
        "has_otp": bool(last_state.get("has_otp")),
        "challenge": bool(last_state.get("challenge")),
        "password_attempts": password_attempts,
        "totp_attempts": totp_attempts,
    }
    raise RuntimeError(f"OpenAI 密码/TOTP 登录超时，state={safe_state}")
