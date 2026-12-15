# -*- coding: utf-8 -*-
"""注册任务的结构化阶段与失败分类。"""
from __future__ import annotations

import threading
from typing import Any

from core import db

STAGES = (
    ("initialize", "初始化"),
    ("authorization", "授权"),
    ("email", "邮箱"),
    ("password", "密码"),
    ("otp", "验证码"),
    ("profile", "资料"),
    ("callback", "回调"),
    ("session", "Session"),
    ("totp", "2FA"),
    ("codex", "Codex"),
    ("complete", "完成"),
)
_STAGE_INDEX = {key: index for index, (key, _label) in enumerate(STAGES)}
_CTX = threading.local()


def bind_job(job_id: int) -> None:
    _CTX.job_id = int(job_id)


def unbind_job() -> None:
    try:
        delattr(_CTX, "job_id")
    except AttributeError:
        pass


def current_job_id() -> int | None:
    value = getattr(_CTX, "job_id", None)
    return int(value) if value else None


def report(
    stage: str,
    message: str = "",
    *,
    proxy_label: str | None = None,
    profile_id: str | None = None,
    diagnostic_path: str | None = None,
) -> None:
    job_id = current_job_id()
    if job_id is None:
        return
    stage = str(stage or "initialize")
    db.update_job_progress(
        job_id,
        stage=stage,
        stage_index=_STAGE_INDEX.get(stage, 0),
        stage_label=dict(STAGES).get(stage, stage),
        message=str(message or "")[:300],
        proxy_label=proxy_label,
        profile_id=profile_id,
        diagnostic_path=diagnostic_path,
    )


def classify_failure(error: Any) -> dict[str, str | bool]:
    text = str(error or "")
    lower = text.lower()
    terminal_markers = (
        "该邮箱已被注册", "邮箱可能已注册", "进入登录密码页",
        "mfa 已开启", "已启用 2fa", "账号已被注销", "deactivated",
    )
    network_markers = (
        "http error 403", "http 403", "cloudflare", "tls", "ssl",
        "proxy", "connection closed", "connection reset", "econnreset",
        "wrong_version_number", "socket hang up", "err_connection",
    )
    otp_markers = ("验证码", "otp", "收码", "email-verification")
    browser_markers = (
        "浏览器", "cloak", "cdp", "页面", "找不到", "timeout", "超时",
        "首页 login 未进入", "登录弹窗",
    )
    if any(marker in lower for marker in terminal_markers):
        return {"failure_kind": "account_terminal", "retry_class": "terminal", "retryable": False}
    if any(marker in lower for marker in network_markers):
        return {"failure_kind": "proxy_network", "retry_class": "fresh_environment", "retryable": True}
    if any(marker in lower for marker in otp_markers):
        return {"failure_kind": "otp_timing", "retry_class": "fresh_environment", "retryable": True}
    if any(marker in lower for marker in browser_markers):
        return {"failure_kind": "browser_environment", "retry_class": "fresh_environment", "retryable": True}
    return {"failure_kind": "unknown", "retry_class": "fresh_environment", "retryable": True}
