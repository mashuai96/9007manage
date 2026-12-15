# -*- coding: utf-8 -*-
"""通过 CloakBrowser + Playwright 适配层执行 ChatGPT 注册。"""
from __future__ import annotations

import logging
import random
import time
from pathlib import Path

from config import cloakbrowser as _cfg
from config import twofa as _twofa_cfg
from core.account_export import _activate_totp, _enroll_totp, save_account_data
from core.chatgpt_auth import get_csrf_token, get_providers, signin_openai
from core.cloakbrowser_driver import build_cloak_driver
from core.email_provider import wait_for_otp, resolve_email_source
from core.humanize import delay as human_delay
from core.openai_auth import _is_transient_network_error
from core import db, registration_progress
from core.proxy_leases import mask_proxy
from core.session import BrowserSession

# 复用 Roxy 注册流程里已维护好的页面操作函数。
from core.roxy_registration import (  # noqa: F401
    _maybe_accept, _submit_email_and_wait_next, _fill_password_page_if_present,
    _clear_otp_inputs, _type_otp, _click_continue, _wait_after_email_otp_submit,
    _click_resend_email_otp, _complete_profile_page, _fetch_chatgpt_session, _check_manual_stop,
    _email_entry_state, _has_access_token, _is_cloudflare_wait_page,
    _is_email_verification_page, _is_email_verified_page, _is_login_password_page, _is_signup_password_page,
    _open_signup_password_from_verification, _prefer_password_registration,
    _safe_get,
)

logger = logging.getLogger(__name__)

_AUTH_CONTEXT_MAX_ATTEMPTS = 3
_AUTH_CONTEXT_BACKOFF_BASE = 2.0
_REGISTRATION_PROXY_MAX_CANDIDATES = 10
_REGISTRATION_BROWSER_MAX_ATTEMPTS = 10


def _save_registration_checkpoint(email: str, **fields) -> int | None:
    """Web 任务中即时落盘；直接调用帮助函数的测试/探测不污染账号库。"""
    if registration_progress.current_job_id() is None:
        return None
    return db.save_credential_checkpoint(email, **fields)


def _resolve_registration_proxy(proxy: str | None) -> str:
    """注册入口先锁定原始代理，协议请求保留 socks5h 的远端 DNS 语义。"""
    if proxy is not None:
        return str(proxy).strip()
    if not bool(getattr(_cfg, "CLOAK_USE_PROXY", True)):
        return ""
    from config.proxy import pick_proxy

    return str(pick_proxy() or "").strip()


def _registration_proxy_candidates(proxy: str | None) -> list[str]:
    """显式代理只使用一条；代理池则无放回抽取少量候选做注册前预检。"""
    first = _resolve_registration_proxy(proxy)
    if proxy is not None or not bool(getattr(_cfg, "CLOAK_USE_PROXY", True)) or not first:
        return [first]

    from config.proxy import PROXY_POOL
    from core.proxy_leases import normalized_proxy_pool

    remaining = [item for item in normalized_proxy_pool(PROXY_POOL) if item != first]
    random.shuffle(remaining)
    return [first, *remaining[:max(0, _REGISTRATION_PROXY_MAX_CANDIDATES - 1)]]


def _is_rotatable_proxy_error(exc: Exception) -> bool:
    if _is_transient_network_error(exc):
        return True
    text = str(exc or "").lower()
    return any(code in text for code in (
        "403", "429", "502", "503", "504",
        "cloudflare", "challenge timeout",
        "challenge': true", 'challenge": true',
        "just a moment", "checking your browser",
        "找不到邮箱输入框", "授权入口未进入邮箱",
        "请稍候", "お待ちください", "確認しています",
        "ssl_connect", "tls connect", "err_ssl",
        "err_connection", "proxy connect",
        "openai 登录入口未出现邮箱/密码/2fa 页面",
        "openai 密码/totp 登录超时",
        "openai authorize 中间页等待超时",
        "openai 密码提交 3 次后仍停留在密码页",
    ))


def _playwright_cookies_from_session(session: BrowserSession) -> list[dict]:
    """把协议预检会话的 Cookie 安全转换为 Playwright context 格式。"""
    cookies: list[dict] = []
    for item in session.session.cookies.jar:
        name = str(getattr(item, "name", "") or "")
        value = str(getattr(item, "value", "") or "")
        domain = str(getattr(item, "domain", "") or "")
        if not name or not domain:
            continue
        cookie = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": str(getattr(item, "path", "") or "/"),
            "secure": bool(getattr(item, "secure", False)),
        }
        expires = getattr(item, "expires", None)
        if expires:
            cookie["expires"] = float(expires)
        cookies.append(cookie)
    return cookies


def _build_signup_authorization_context(email: str, proxy: str | None) -> tuple[str, list[dict]]:
    """用指定代理生成 NextAuth authorize 地址和可移交给浏览器的 Cookie。"""
    authorize_url = ""
    cookies: list[dict] = []
    last_exc: Exception | None = None

    for attempt in range(1, _AUTH_CONTEXT_MAX_ATTEMPTS + 1):
        session = BrowserSession(proxy=proxy or "", detect_exit_geo=False)
        try:
            get_providers(session)
            csrf_token = get_csrf_token(session)
            authorize_url = signin_openai(session, csrf_token, email)
            cookies = _playwright_cookies_from_session(session)
            break
        except Exception as exc:
            last_exc = exc
            if attempt >= _AUTH_CONTEXT_MAX_ATTEMPTS or not _is_transient_network_error(exc):
                raise
            backoff = _AUTH_CONTEXT_BACKOFF_BASE ** (attempt - 1)
            logger.warning(
                "[Cloak注册] 授权上下文网络预检失败（%s/%s）：%s: %s，%.1fs 后重建会话重试",
                attempt,
                _AUTH_CONTEXT_MAX_ATTEMPTS,
                type(exc).__name__,
                str(exc)[:160],
                backoff,
            )
            time.sleep(backoff)
        finally:
            try:
                session.session.close()
            except Exception:
                pass
    else:
        raise last_exc if last_exc else RuntimeError("生成 NextAuth 授权上下文失败")

    return authorize_url, cookies


def _prepare_registration_authorization(email: str, proxy: str | None) -> tuple[str, tuple[str, list[dict]]]:
    """注册页面打开前筛掉不可用代理，避免在浏览器已启动后才因 403/TLS 失败。"""
    candidates = _registration_proxy_candidates(proxy)
    last_exc: Exception | None = None
    for index, candidate in enumerate(candidates, 1):
        try:
            context = _build_signup_authorization_context(email, candidate)
            if index > 1:
                logger.info("[Cloak注册] 第 %s 条代理候选预检通过", index)
            return candidate, context
        except Exception as exc:
            last_exc = exc
            if index >= len(candidates) or not _is_rotatable_proxy_error(exc):
                raise
            logger.warning(
                "[Cloak注册] 代理候选预检失败（%s/%s）：%s: %s，切换下一条代理",
                index,
                len(candidates),
                type(exc).__name__,
                str(exc)[:160],
            )
    raise last_exc if last_exc else RuntimeError("没有可用的注册代理候选")


def _open_signup_authorization(
    driver,
    email: str,
    proxy: str | None,
    prepared: tuple[str, list[dict]] | None = None,
) -> None:
    """把完整 NextAuth authorize 上下文交给 Cloak 打开。"""
    authorize_url, cookies = prepared or _build_signup_authorization_context(email, proxy)

    if cookies:
        driver.context.add_cookies(cookies)
    logger.info("[Cloak注册] 已生成完整授权上下文，交给指纹浏览器打开")
    driver.get(authorize_url)


def _wait_cloak_signup_entry(driver, email: str, timeout: int = 60) -> str:
    """等待 authorize 落到邮箱、密码或验证码步骤。"""
    end = time.time() + timeout
    last = {}
    challenge_seen_at: float | None = None
    challenge_refresh_used = False
    while time.time() < end:
        if _has_access_token(driver):
            return "logged_in"
        if _is_login_password_page(driver):
            return "login_password"
        if _is_signup_password_page(driver):
            return "password"
        if _is_email_verification_page(driver):
            return "otp"
        last = _email_entry_state(driver)
        if _is_cloudflare_wait_page(last):
            now = time.time()
            challenge_seen_at = challenge_seen_at or now
            if not challenge_refresh_used and now - challenge_seen_at >= 8:
                logger.warning("[Cloak注册] 授权入口持续停留 Cloudflare 等待页，刷新一次后继续等待")
                try:
                    driver.refresh()
                except Exception as exc:
                    logger.warning("[Cloak注册] 刷新授权等待页失败：%s: %s", type(exc).__name__, str(exc)[:160])
                challenge_refresh_used = True
                challenge_seen_at = None
                time.sleep(1)
                continue
        else:
            challenge_seen_at = None
        inputs = last.get("inputs") or []
        has_email = any(
            str(item.get("type") or "").lower() == "email"
            or str(item.get("name") or "").lower() in {"email", "username"}
            or "email" in str(item.get("autocomplete") or "").lower()
            for item in inputs
        )
        if has_email:
            return _submit_email_and_wait_next(
                driver,
                email,
                attempts=3,
                email_timeout=30,
                transition_timeout=45,
            )
        time.sleep(0.6)
    if _is_cloudflare_wait_page(last):
        title = str(last.get("title") or "")[:120]
        url = str(last.get("url") or "").split("?", 1)[0][:200]
        raise RuntimeError(f"Cloudflare challenge timeout: title={title!r} url={url}")
    raise RuntimeError(f"授权入口未进入邮箱/密码/验证码步骤: state={last}")


def _clear_registration_browser_state(driver) -> None:
    """独立环境仍主动清 cookie/storage，避免模板或异常退出残留登录态。"""
    try:
        context = getattr(driver, "context", None)
        if context is not None:
            context.clear_cookies()
        driver.execute_script("try { localStorage.clear(); sessionStorage.clear(); } catch (_) {}")
        logger.info("[Cloak注册] 已清理浏览器 Cookie / localStorage / sessionStorage")
    except Exception as exc:
        logger.warning("[Cloak注册] 清理浏览器状态失败，继续使用新环境：%s: %s", type(exc).__name__, str(exc)[:160])


def _open_home_login(driver, email: str, timeout: int = 90) -> str:
    """从 ChatGPT 首页真实点击 Login；弹窗是否出现只按 DOM 判断。"""
    _safe_get(driver, "https://chatgpt.com/", timeout=45, attempts=2, accept_hosts=("chatgpt.com",))
    _maybe_accept(driver)
    end = time.time() + timeout
    click_attempts = 0
    nextauth_attempted = False
    next_click_at = 0.0
    last: dict = {}
    while time.time() < end:
        # Login 可能在同页弹窗，也可能新开 auth 标签；按 DOM/URL 选择实际认证页。
        try:
            pages = list(driver._pages()) if hasattr(driver, "_pages") else []
            auth_pages = [
                page for page in pages
                if "auth.openai.com" in str(getattr(page, "url", "") or "").lower()
            ]
            if auth_pages and getattr(driver, "page", None) not in auth_pages:
                driver.page = auth_pages[-1]
                try:
                    driver.page.bring_to_front()
                except Exception:
                    pass
                logger.info("[Cloak注册] Login 打开认证标签，已切换到 auth.openai.com")
        except Exception as exc:
            logger.debug("[Cloak注册] 扫描认证标签失败：%s: %s", type(exc).__name__, str(exc)[:140])
        if _has_access_token(driver):
            return "logged_in"
        if _is_login_password_page(driver):
            return "login_password"
        if _is_signup_password_page(driver):
            return "password"
        if _is_email_verification_page(driver):
            return "otp"
        last = _email_entry_state(driver)
        inputs = last.get("inputs") or []
        has_email = any(
            str(item.get("type") or "").lower() == "email"
            or str(item.get("name") or "").lower() in {"email", "username"}
            or "email" in str(item.get("autocomplete") or "").lower()
            for item in inputs
        )
        if has_email:
            registration_progress.report("email", "登录弹窗已出现，提交邮箱")
            return _submit_email_and_wait_next(
                driver, email, attempts=3, email_timeout=30, transition_timeout=45,
            )
        now = time.time()
        if click_attempts >= 2 and not nextauth_attempted and now >= next_click_at:
            nextauth_attempted = True
            from core.roxy_registration import _submit_email_via_browser_nextauth

            nextauth = _submit_email_via_browser_nextauth(driver, email)
            safe_nextauth = {
                "ok": bool(nextauth.get("ok")),
                "stage": str(nextauth.get("stage") or nextauth.get("reason") or "")[:80],
                "status": nextauth.get("status"),
            }
            if nextauth.get("ok"):
                logger.info("[Cloak注册] 首页 Login 点击未跳转，已通过浏览器认证上下文兜底：%s", safe_nextauth)
                registration_progress.report("authorization", "Login 点击未跳转，已通过浏览器认证上下文继续")
                time.sleep(1)
                continue
            logger.warning("[Cloak注册] 浏览器认证上下文兜底未成功，继续 UI 重试：%s", safe_nextauth)

        if click_attempts < 3 and now >= next_click_at:
            try:
                target = driver.execute_script(r"""
                const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
                  && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
                  && !el.disabled && String(el.getAttribute('aria-disabled') || '').toLowerCase() !== 'true';
                const norm = s => String(s || '').replace(/\s+/g, '').toLowerCase();
                const candidates = [...document.querySelectorAll('button,a,[role="button"],[role="link"]')].filter(visible);
                const byTestId = candidates.find(el => /login|log-in|signin|sign-in/.test(String(el.getAttribute('data-testid') || '').toLowerCase()));
                const byHref = candidates.find(el => /\/auth\/login|\/log-in/.test(String(el.getAttribute('href') || '').toLowerCase()));
                const labels = ['login','signin','登录','登入','ログイン'];
                const byText = candidates.find(el => labels.some(label => norm(el.textContent || el.getAttribute('aria-label') || '') === label));
                const target = byTestId || byHref || byText;
                if (!target) return null;
                target.scrollIntoView({block:'center'});
                return target;
                """)
                if target:
                    target.click()
                    click_attempts += 1
                    next_click_at = time.time() + 8
                    registration_progress.report("authorization", "已从首页点击 Login，等待登录弹窗")
                    logger.info("[Cloak注册] 已从 ChatGPT 首页点击 Login（第 %s/3 次）", click_attempts)
                    time.sleep(1.0)
                    continue
            except Exception as exc:
                last = {**last, "login_click_error": f"{type(exc).__name__}: {str(exc)[:160]}"}
        time.sleep(0.6)
    raise RuntimeError(f"ChatGPT 首页 Login 未进入邮箱步骤: state={last}")


def _capture_challenge_diagnostic(driver, *, force: bool = False, label: str = "challenge") -> str | None:
    """保存脱敏页面摘要和截图；失败路径可强制取证。"""
    if driver is None:
        return
    try:
        state = _email_entry_state(driver)
        if not force and not _is_cloudflare_wait_page(state):
            return None
        diagnostic_dir = Path("registration_diagnostics")
        diagnostic_dir.mkdir(parents=True, exist_ok=True)
        stamp = int(time.time())
        screenshot = diagnostic_dir / f"cloak-{label}-{stamp}.png"
        summary = diagnostic_dir / f"cloak-{label}-{stamp}.json"
        page = getattr(driver, "page", None)
        if page is not None:
            page.screenshot(path=str(screenshot), full_page=True)
        safe_state = {
            "url": str(state.get("url") or "").split("?", 1)[0][:240],
            "title": str(state.get("title") or "")[:160],
            "body": str(state.get("body") or "")[:260],
            "inputs": len(state.get("inputs") or []),
            "actions": len(state.get("actions") or []),
        }
        summary.write_text(__import__("json").dumps(safe_state, ensure_ascii=False, indent=2), encoding="utf-8")
        registration_progress.report("authorization", "已保存失败诊断", diagnostic_path=str(summary))
        logger.warning("[Cloak注册] 挑战页诊断：state=%s screenshot=%s", safe_state, screenshot)
        return str(summary)
    except Exception as exc:
        logger.debug("[Cloak注册] 保存挑战页诊断失败：%s: %s", type(exc).__name__, str(exc)[:160])
        return None


def _recover_registration_session_with_password(
    email: str,
    openai_password: str,
    original_proxy: str | None,
    failed_proxy: str | None,
) -> tuple[dict, str]:
    """注册回调被拦截后，换粘性代理用刚创建的密码重新登录取 AT。"""
    from core.account_liveness import _login_with_password_totp

    candidates = [
        item for item in _registration_proxy_candidates(original_proxy)
        if item and item != str(failed_proxy or "").strip()
    ][:_REGISTRATION_BROWSER_MAX_ATTEMPTS]
    if not candidates:
        raise RuntimeError("注册账号已创建，但没有其他粘性代理可用于 Session/AT 恢复")

    last_exc: Exception | None = None
    for attempt, candidate in enumerate(candidates, 1):
        try:
            logger.warning(
                "[Cloak注册] OAuth 回调未写入 AT，换粘性代理重新登录恢复 Session（%s/%s）",
                attempt,
                len(candidates),
            )
            session_info, effective_proxy = _login_with_password_totp(
                candidate,
                email,
                openai_password,
                "",
            )
            if session_info.get("accessToken"):
                logger.info("[Cloak注册] 已通过密码重新登录恢复 Session/AT")
                return session_info, str(effective_proxy or candidate)
            raise RuntimeError("密码重新登录后 Session 仍无 accessToken")
        except Exception as exc:
            last_exc = exc
            if attempt >= len(candidates) or not _is_rotatable_proxy_error(exc):
                raise
            logger.warning(
                "[Cloak注册] Session 恢复代理失败：%s: %s；继续更换粘性代理",
                type(exc).__name__,
                str(exc)[:180],
            )
    raise last_exc if last_exc else RuntimeError("注册 Session/AT 恢复失败")


def run_cloak_registration(email: str, name: str, birthday: str, proxy: str = None, otp_code: str = None, batch_dir: Path | None = None) -> dict:
    """CloakBrowser 自动化注册入口。"""
    driver = None
    opened = None
    create_acknowledged = False
    openai_password: str | None = None
    try:
        candidates = _registration_proxy_candidates(proxy)[:_REGISTRATION_BROWSER_MAX_ATTEMPTS]
        last_entry_exc: Exception | None = None
        for candidate_index, candidate in enumerate(candidates, 1):
            try:
                registration_progress.report(
                    "initialize",
                    f"创建独立指纹环境（代理 {candidate_index}/{len(candidates)}）",
                    proxy_label=mask_proxy(candidate) if candidate else "未配置",
                )
                driver, opened = build_cloak_driver(proxy=candidate)
                _clear_registration_browser_state(driver)
                registration_progress.report(
                    "authorization",
                    "独立浏览器已启动，打开 ChatGPT 首页",
                    proxy_label=mask_proxy(candidate) if candidate else "未配置",
                    profile_id=opened.profile_id,
                )
                logger.info(
                    "[Cloak注册] 开始：%s，profile=%s，粘性代理尝试=%s/%s",
                    email,
                    opened.profile_id,
                    candidate_index,
                    len(candidates),
                )

                otp_after_ts = time.time()
                browser_proxy = ((opened.raw or {}).get("proxy") if opened else None) or ""
                effective_proxy = candidate or browser_proxy
                logger.info("[Cloak注册] 跳过协议 Providers 预检，从 ChatGPT 首页点击 Login")
                human_delay("navigate")
                _check_manual_stop()
                next_state = _open_home_login(driver, email, timeout=90)
                break
            except Exception as exc:
                last_entry_exc = exc
                _capture_challenge_diagnostic(driver, force=True, label=f"entry-{candidate_index}")
                if driver is not None:
                    try:
                        driver.quit()
                    except Exception:
                        pass
                    driver = None
                    opened = None
                if candidate_index >= len(candidates) or not _is_rotatable_proxy_error(exc):
                    raise
                logger.warning(
                    "[Cloak注册] 当前粘性代理在浏览器登录入口失败：%s: %s；关闭浏览器并更换代理（%s/%s）",
                    type(exc).__name__,
                    str(exc)[:180],
                    candidate_index + 1,
                    len(candidates),
                )
        else:
            raise last_entry_exc if last_entry_exc else RuntimeError("没有可用的注册代理候选")

        if next_state == "login_password":
            raise RuntimeError("新邮箱授权进入登录密码页，邮箱可能已注册")
        if next_state == "otp" and _prefer_password_registration():
            registration_progress.report("password", "在邮箱验证页选择使用密码继续")
            next_state = _open_signup_password_from_verification(driver, timeout=20)
        _check_manual_stop()

        openai_password = None if next_state == "otp" else _fill_password_page_if_present(driver, email, timeout=25)
        if openai_password:
            registration_progress.report("password", "密码已设置并即时保存")
        _check_manual_stop()

        current_otp = otp_code
        max_otp_attempts = 3
        registration_progress.report("otp", "等待新的邮箱验证码")
        for otp_attempt in range(1, max_otp_attempts + 1):
            if _is_email_verified_page(driver) or _has_access_token(driver):
                logger.info("[Cloak注册][OTP] 页面已确认邮箱验证完成，跳过后续取码/填码")
                break
            if current_otp is None:
                logger.info("[Cloak注册][OTP] 等待验证码：%s（第 %s/%s 次）", email, otp_attempt, max_otp_attempts)
                try:
                    current_otp = wait_for_otp(email, after_ts=otp_after_ts)
                except Exception as exc:
                    if otp_attempt >= max_otp_attempts:
                        raise
                    logger.warning(
                        "[Cloak注册][OTP] 一直未收到验证码，点击“重新发送电子邮件”后继续等待（下一轮 %s/%s）：%s: %s",
                        otp_attempt + 1,
                        max_otp_attempts,
                        type(exc).__name__,
                        str(exc)[:180],
                    )
                    otp_after_ts = time.time()
                    resend = _click_resend_email_otp(driver, timeout=25)
                    if resend.get("reason") in ("already_accepted", "already_verified", "otp_page_left"):
                        logger.info("[Cloak注册][OTP] 等待取码期间页面已离开验证码页，按认证成功继续：%s", resend)
                        break
                    human_delay("api")
                    current_otp = None
                    continue
            logger.info("[Cloak注册][OTP] 已收到邮箱验证码（%s 位）", len(str(current_otp or "")))
            _clear_otp_inputs(driver)
            typed = _type_otp(driver, current_otp)
            if not typed:
                logger.info("[Cloak注册][OTP] 填码前页面已确认邮箱验证完成")
                break
            human_delay("otp_input")
            try:
                _click_continue(driver)
            except Exception as exc:
                logger.info("[Cloak注册][OTP] 未找到显式提交按钮，继续等待页面状态：%s", str(exc)[:120])

            outcome = _wait_after_email_otp_submit(driver, timeout=45)
            if outcome == "accepted":
                registration_progress.report("otp", "邮箱验证码已通过")
                break
            if otp_attempt >= max_otp_attempts:
                raise RuntimeError("邮箱验证码连续错误/过期，已达到最大重试次数")
            otp_after_ts = time.time()
            resend = _click_resend_email_otp(driver, timeout=25)
            if resend.get("reason") in ("already_accepted", "already_verified", "otp_page_left"):
                logger.info("[Cloak注册][OTP] 准备重发时页面已离开验证码页，按认证成功继续：%s", resend)
                break
            human_delay("api")
            current_otp = None

        registration_progress.report("profile", "填写姓名和生日")
        profile_submitted = _complete_profile_page(driver, name, birthday, timeout=60)
        if profile_submitted:
            create_acknowledged = True
            human_delay("post_auth")

        try:
            registration_progress.report("callback", "等待授权回调完成")
            session_info = _fetch_chatgpt_session(driver, timeout=120)
        except Exception as exc:
            if not openai_password or "等待 /api/auth/session accessToken 超时" not in str(exc):
                raise
            if driver is not None:
                try:
                    driver.quit()
                except Exception:
                    pass
                driver = None
                opened = None
            session_info, effective_proxy = _recover_registration_session_with_password(
                email,
                openai_password,
                proxy,
                effective_proxy,
            )
        access_token = session_info["accessToken"]
        _save_registration_checkpoint(
            email,
            openai_password=openai_password,
            access_token=access_token,
            proxy_used=effective_proxy,
            event="access_token_received",
        )
        registration_progress.report("session", "已获取 accessToken 并即时保存")
        logger.info("[Cloak注册] 已拿到 accessToken：%s", email)

        if _prefer_password_registration() and not openai_password:
            raise RuntimeError("注册流程未创建 OpenAI 密码，拒绝把 passwordless 账号标记为成功")

        totp_secret = None
        if _twofa_cfg.ENABLE_2FA:
            registration_progress.report("totp", "检查并申请 TOTP 绑定")
            existing_account = db.get_account_by_email(email) or {}
            session_mfa = (session_info.get("user") or {}).get("mfa")
            if session_mfa and not existing_account.get("totp_secret"):
                raise RuntimeError("服务端 MFA 已开启，但本地没有 TOTP 长期密钥，拒绝重复绑定")
            if existing_account.get("totp_secret"):
                raise RuntimeError("本地已有 TOTP 长期密钥，拒绝重复申请并覆盖")
            mfa_session = BrowserSession(proxy=effective_proxy, detect_exit_geo=False)
            secret, enrollment_id = _enroll_totp(mfa_session, access_token)
            _save_registration_checkpoint(
                email,
                openai_password=openai_password,
                access_token=access_token,
                totp_secret=secret,
                proxy_used=effective_proxy,
                event="totp_secret_received",
            )
            _activate_totp(mfa_session, access_token, secret, enrollment_id)
            totp_secret = secret
            _save_registration_checkpoint(
                email,
                openai_password=openai_password,
                access_token=access_token,
                totp_secret=secret,
                proxy_used=effective_proxy,
                event="totp_activated",
            )
            registration_progress.report("totp", "TOTP 激活接口已确认，长期密钥已保存")
            logger.info("[Cloak注册] TOTP 已启用")

        codex_result = {
            "status": "skipped",
            "ok": True,
            "message": "ENABLE_CODEX_AUTO=False，跳过 Codex",
        }
        try:
            from config import codex as _codex_cfg
            if bool(getattr(_codex_cfg, "ENABLE_CODEX_AUTO", False)):
                registration_progress.report("codex", "执行 Codex 授权")
                from core.roxy_codex_oauth import run_roxy_codex_oauth
                logger.info("[Cloak注册][Codex] ENABLE_CODEX_AUTO=True，复用当前 CloakBrowser 窗口执行 Codex 授权")
                _check_manual_stop()
                codex_result = run_roxy_codex_oauth(
                    email,
                    reuse_existing_profile=True,
                    existing_driver=driver,
                    existing_opened=opened,
                    force=True,
                    clear_existing_state=True,
                )
            else:
                logger.info("[Cloak注册][Codex] ENABLE_CODEX_AUTO=False，注册后跳过 Codex OAuth")
        except Exception as exc:
            codex_result = {"status": "failed", "ok": False, "message": f"{type(exc).__name__}: {str(exc)[:180]}"}

        account_id = save_account_data(
            email=email,
            access_token=access_token,
            totp_secret=totp_secret,
            email_source=resolve_email_source(email),
            proxy_used=((opened.raw or {}).get("proxy") if opened else None) or effective_proxy or None,
            batch_dir=batch_dir,
            extra={
                "user": session_info.get("user"),
                "account": session_info.get("account"),
                "expires": session_info.get("expires"),
                "cloakbrowser": {"profile_id": opened.profile_id, "open_result": opened.raw},
                "registration_password": openai_password,
                "codex": codex_result,
            },
        )
        registration_progress.report("complete", "四项凭据已完整保存")
        codex_ok = codex_result.get("ok") or codex_result.get("status") == "skipped"
        return {"success": bool(codex_ok), "email": email, "account_id": account_id, "access_token": access_token, "totp_secret": totp_secret, "codex": codex_result, "error": None if codex_ok else f"Codex 未完成: {codex_result.get('message')}"}
    except Exception as exc:
        _capture_challenge_diagnostic(driver, force=True, label="failure")
        logger.error("[Cloak注册] 失败：%s: %s", type(exc).__name__, exc)
        logger.debug("[Cloak注册] 失败详情", exc_info=True)
        try:
            from core.email_provider import release_email
            partial = db.get_account_by_email(email) or {}
            has_checkpoint = any(
                str(partial.get(key) or "").strip()
                for key in ("openai_password", "totp_secret", "access_token")
            )
            release_email(
                email,
                status="failed" if create_acknowledged or has_checkpoint else "available",
                note=f"Cloak注册失败: {str(exc)[:180]}",
            )
        except Exception:
            pass
        return {"success": False, "email": email, "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
    finally:
        if driver and not bool(_cfg.CLOAK_KEEP_BROWSER_OPEN):
            try:
                driver.quit()
            except Exception:
                pass
