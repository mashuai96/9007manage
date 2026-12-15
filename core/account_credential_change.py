# -*- coding: utf-8 -*-
"""
OpenAI 账号凭据修改模块：密码修改 + TOTP 重置。

功能：
  1. change_openai_password()：通过浏览器自动化修改 OpenAI 账号密码
  2. reset_openai_totp()：删除现有 TOTP 并重新注册新的

工作流：
  - 使用 RoxyBrowser 启动浏览器环境
  - 用现有密码+TOTP登录 account.openai.com
  - 通过浏览器内 fetch 调用 ChatGPT API 修改凭据
  - 成功后回写数据库
"""
from __future__ import annotations

import logging
import secrets
import string
from pathlib import Path

from core import db
from core.roxybrowser_client import RoxyBrowserClient, RoxyOpenResult
from core.roxy_registration import (
    _build_driver,
    _clear_registration_browser_state,
    _open_roxy_home_login,
    _browser_json_request,
    mask_proxy,
)
from core.imported_account_login import current_totp

logger = logging.getLogger(__name__)


def generate_strong_password(length: int = 16) -> str:
    """生成包含大小写字母、数字、符号的强密码。"""
    if length < 12:
        length = 12
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*_+="
    symbols = "!@#$%^&*_+="
    required = [
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.digits),
        secrets.choice(symbols),
    ]
    remaining = [secrets.choice(alphabet) for _ in range(length - len(required))]
    combined = required + remaining
    secrets.SystemRandom().shuffle(combined)
    return "".join(combined)


def change_openai_password(
    account_id: int,
    new_password: str = "",
    *,
    proxy: str = "",
) -> dict:
    """修改 OpenAI 账号密码。

    Args:
        account_id: 账号ID
        new_password: 新密码；留空则自动生成16位强密码
        proxy: 代理URL；留空则从账号记录或代理池选择

    Returns:
        {
            "ok": bool,
            "account_id": int,
            "email": str,
            "old_password": str,
            "new_password": str,
            "error": str | None,
        }
    """
    account = db.get_account(account_id)
    if not account:
        return {
            "ok": False,
            "account_id": account_id,
            "email": "",
            "old_password": "",
            "new_password": "",
            "error": "账号不存在",
        }

    email = str(account.get("email") or "").strip()
    old_password = str(account.get("openai_password") or "").strip()
    totp_secret = str(account.get("totp_secret") or "").strip()
    access_token = str(account.get("access_token") or "").strip()

    if not email or not old_password or not totp_secret:
        return {
            "ok": False,
            "account_id": account_id,
            "email": email,
            "old_password": old_password,
            "new_password": "",
            "error": "账号缺少必需字段（email/password/totp）",
        }

    if not new_password:
        new_password = generate_strong_password(16)

    logger.info("[改密] 开始：account_id=%s email=%s", account_id, email)

    client = RoxyBrowserClient()
    opened: RoxyOpenResult | None = None
    driver = None

    try:
        # 启动浏览器
        opened = client.open_profile(proxy_url=proxy or None)
        effective_proxy = str(opened.proxy_url or account.get("proxy_used") or "").strip()
        logger.info(
            "[改密] 浏览器已启动：profile_id=%s proxy=%s",
            opened.profile_id,
            mask_proxy(effective_proxy) if effective_proxy else "direct",
        )

        driver = _build_driver(opened)
        _clear_registration_browser_state(driver)

        # 登录 ChatGPT
        logger.info("[改密] 开始登录 ChatGPT")
        next_state = _open_roxy_home_login(driver, email, timeout=90)

        # 填密码
        if next_state.get("page", {}).get("type") == "login_password":
            logger.info("[改密] 填写密码")
            driver.find_element("css selector", "input[name='password']").send_keys(old_password)
            driver.find_element("css selector", "button[type='submit']").click()
            driver.implicitly_wait(10)

        # 填TOTP
        body_text = driver.find_element("tag name", "body").text.lower()
        if "enter code" in body_text or "verification" in body_text:
            logger.info("[改密] 填写 TOTP")
            code = current_totp(totp_secret)
            driver.find_element("css selector", "input[name='code']").send_keys(code)
            driver.find_element("css selector", "button[type='submit']").click()
            driver.implicitly_wait(15)

        # 等待进入 ChatGPT 主页
        driver.get("https://chatgpt.com/")
        driver.implicitly_wait(10)

        # 调用密码修改 API
        logger.info("[改密] 调用密码修改 API")
        if not access_token:
            # 尝试从页面提取
            access_token = driver.execute_script(
                "return window.__NEXT_DATA__?.props?.pageProps?.accessToken || ''"
            ) or ""

        if not access_token:
            raise RuntimeError("无法获取 access_token")

        _browser_json_request(
            driver,
            "/backend-api/accounts/password",
            access_token=access_token,
            method="PATCH",
            body={
                "current_password": old_password,
                "new_password": new_password,
            },
        )

        logger.info("[改密] 密码修改成功，回写数据库")
        db.update_account(account_id, openai_password=new_password)
        db.save_credential_checkpoint(
            {**account, "openai_password": new_password},
            event="password_changed",
        )

        return {
            "ok": True,
            "account_id": account_id,
            "email": email,
            "old_password": old_password,
            "new_password": new_password,
            "error": None,
        }

    except Exception as exc:
        logger.exception("[改密] 失败：account_id=%s email=%s", account_id, email)
        return {
            "ok": False,
            "account_id": account_id,
            "email": email,
            "old_password": old_password,
            "new_password": new_password,
            "error": f"{type(exc).__name__}: {exc}",
        }

    finally:
        if driver:
            try:
                driver.quit()
            except Exception:
                pass
        if opened:
            try:
                client.close_profile(opened.profile_id)
            except Exception:
                pass


def reset_openai_totp(
    account_id: int,
    *,
    proxy: str = "",
) -> dict:
    """重置 OpenAI 账号的 TOTP（删除旧的并注册新的）。

    Args:
        account_id: 账号ID
        proxy: 代理URL；留空则从账号记录或代理池选择

    Returns:
        {
            "ok": bool,
            "account_id": int,
            "email": str,
            "old_totp_secret": str,
            "new_totp_secret": str,
            "error": str | None,
        }
    """
    account = db.get_account(account_id)
    if not account:
        return {
            "ok": False,
            "account_id": account_id,
            "email": "",
            "old_totp_secret": "",
            "new_totp_secret": "",
            "error": "账号不存在",
        }

    email = str(account.get("email") or "").strip()
    password = str(account.get("openai_password") or "").strip()
    old_totp = str(account.get("totp_secret") or "").strip()
    access_token = str(account.get("access_token") or "").strip()

    if not email or not password or not old_totp:
        return {
            "ok": False,
            "account_id": account_id,
            "email": email,
            "old_totp_secret": old_totp,
            "new_totp_secret": "",
            "error": "账号缺少必需字段（email/password/totp）",
        }

    logger.info("[重置TOTP] 开始：account_id=%s email=%s", account_id, email)

    client = RoxyBrowserClient()
    opened: RoxyOpenResult | None = None
    driver = None

    try:
        # 启动浏览器
        opened = client.open_profile(proxy_url=proxy or None)
        effective_proxy = str(opened.proxy_url or account.get("proxy_used") or "").strip()
        logger.info(
            "[重置TOTP] 浏览器已启动：profile_id=%s proxy=%s",
            opened.profile_id,
            mask_proxy(effective_proxy) if effective_proxy else "direct",
        )

        driver = _build_driver(opened)
        _clear_registration_browser_state(driver)

        # 登录 ChatGPT
        logger.info("[重置TOTP] 开始登录 ChatGPT")
        next_state = _open_roxy_home_login(driver, email, timeout=90)

        # 填密码
        if next_state.get("page", {}).get("type") == "login_password":
            logger.info("[重置TOTP] 填写密码")
            driver.find_element("css selector", "input[name='password']").send_keys(password)
            driver.find_element("css selector", "button[type='submit']").click()
            driver.implicitly_wait(10)

        # 填TOTP
        body_text = driver.find_element("tag name", "body").text.lower()
        if "enter code" in body_text or "verification" in body_text:
            logger.info("[重置TOTP] 填写旧 TOTP")
            code = current_totp(old_totp)
            driver.find_element("css selector", "input[name='code']").send_keys(code)
            driver.find_element("css selector", "button[type='submit']").click()
            driver.implicitly_wait(15)

        # 等待进入 ChatGPT 主页
        driver.get("https://chatgpt.com/")
        driver.implicitly_wait(10)

        # 获取 access_token
        if not access_token:
            access_token = driver.execute_script(
                "return window.__NEXT_DATA__?.props?.pageProps?.accessToken || ''"
            ) or ""

        if not access_token:
            raise RuntimeError("无法获取 access_token")

        # 删除旧 TOTP
        logger.info("[重置TOTP] 删除旧 TOTP")
        _browser_json_request(
            driver,
            "/backend-api/accounts/mfa/user/unenroll",
            access_token=access_token,
            method="POST",
            body={"factor_type": "totp"},
        )

        # 注册新 TOTP
        logger.info("[重置TOTP] 注册新 TOTP")
        enroll_data = _browser_json_request(
            driver,
            "/backend-api/accounts/mfa/enroll",
            access_token=access_token,
            method="POST",
            body={"factor_type": "totp"},
        )

        new_totp_secret = str(enroll_data.get("secret") or "").strip()
        session_id = str(enroll_data.get("session_id") or "").strip()

        if not new_totp_secret or not session_id:
            raise RuntimeError("TOTP enroll 返回数据不完整")

        # 激活新 TOTP
        logger.info("[重置TOTP] 激活新 TOTP")
        new_code = current_totp(new_totp_secret)
        _browser_json_request(
            driver,
            "/backend-api/accounts/mfa/user/activate_enrollment",
            access_token=access_token,
            method="POST",
            body={
                "session_id": session_id,
                "code": new_code,
            },
        )

        logger.info("[重置TOTP] TOTP 重置成功，回写数据库")
        db.update_account(account_id, totp_secret=new_totp_secret)
        db.save_credential_checkpoint(
            {**account, "totp_secret": new_totp_secret},
            event="totp_reset",
        )

        return {
            "ok": True,
            "account_id": account_id,
            "email": email,
            "old_totp_secret": old_totp,
            "new_totp_secret": new_totp_secret,
            "error": None,
        }

    except Exception as exc:
        logger.exception("[重置TOTP] 失败：account_id=%s email=%s", account_id, email)
        return {
            "ok": False,
            "account_id": account_id,
            "email": email,
            "old_totp_secret": old_totp,
            "new_totp_secret": "",
            "error": f"{type(exc).__name__}: {exc}",
        }

    finally:
        if driver:
            try:
                driver.quit()
            except Exception:
                pass
        if opened:
            try:
                client.close_profile(opened.profile_id)
            except Exception:
                pass
