# -*- coding: utf-8 -*-
"""
账号凭据修改后台队列服务。

功能：
  - 批量并发修改 OpenAI 密码
  - 批量并发重置 TOTP
  - 两种操作互斥（不能同时进行）

队列限制：
  - 默认并发数：3
  - 队列容量：500
  - 同一账号同时只能有一个修改任务
"""
from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from core import db
from core.account_credential_change import change_openai_password, reset_openai_totp

logger = logging.getLogger(__name__)

_WORKERS = 3
_QUEUE_LIMIT = 500

_PASSWORD_EXECUTOR = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="pwd-change")
_TOTP_EXECUTOR = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="totp-reset")
_EXECUTOR_LOCK = threading.RLock()

_QUEUE_SLOTS: dict[int, str] = {}
_QUEUE_LOCK = threading.RLock()


def _run_password_change(
    account_id: int,
    new_password: str,
    proxy: str,
    trigger: str,
) -> dict:
    """执行单个密码修改任务。"""
    with _QUEUE_LOCK:
        _QUEUE_SLOTS.pop(account_id, None)

    try:
        result = change_openai_password(
            account_id=account_id,
            new_password=new_password,
            proxy=proxy,
        )
        logger.info(
            "[改密队列] 完成：account_id=%s email=%s ok=%s",
            account_id,
            result.get("email"),
            result.get("ok"),
        )
        return result
    except Exception as exc:
        logger.exception("[改密队列] 异常：account_id=%s", account_id)
        return {
            "ok": False,
            "account_id": account_id,
            "email": "",
            "old_password": "",
            "new_password": new_password,
            "error": f"{type(exc).__name__}: {exc}",
        }


def _run_totp_reset(
    account_id: int,
    proxy: str,
    trigger: str,
) -> dict:
    """执行单个 TOTP 重置任务。"""
    with _QUEUE_LOCK:
        _QUEUE_SLOTS.pop(account_id, None)

    try:
        result = reset_openai_totp(
            account_id=account_id,
            proxy=proxy,
        )
        logger.info(
            "[重置TOTP队列] 完成：account_id=%s email=%s ok=%s",
            account_id,
            result.get("email"),
            result.get("ok"),
        )
        return result
    except Exception as exc:
        logger.exception("[重置TOTP队列] 异常：account_id=%s", account_id)
        return {
            "ok": False,
            "account_id": account_id,
            "email": "",
            "old_totp_secret": "",
            "new_totp_secret": "",
            "error": f"{type(exc).__name__}: {exc}",
        }


def enqueue_password_change(
    account_id: int,
    new_password: str = "",
    proxy: str = "",
    trigger: str = "manual",
) -> dict:
    """加入密码修改队列。

    Returns:
        {
            "accepted": bool,
            "busy": bool,
            "account_id": int,
            "email": str,
            "status": "queued" | "running" | "rejected",
            "trigger": str,
        }
    """
    account = db.get_account(account_id)
    if not account:
        return {
            "accepted": False,
            "busy": False,
            "account_id": account_id,
            "email": "",
            "status": "rejected",
            "trigger": str(trigger or "manual"),
        }

    email = str(account.get("email") or "").strip()

    with _QUEUE_LOCK:
        # 检查是否已在队列
        if account_id in _QUEUE_SLOTS:
            return {
                "accepted": False,
                "busy": True,
                "account_id": account_id,
                "email": email,
                "status": "running",
                "trigger": str(trigger or "manual"),
            }

        # 检查队列容量
        if len(_QUEUE_SLOTS) >= _QUEUE_LIMIT:
            return {
                "accepted": False,
                "busy": True,
                "account_id": account_id,
                "email": email,
                "status": "rejected",
                "trigger": str(trigger or "manual"),
            }

        _QUEUE_SLOTS[account_id] = "password_change"

    _PASSWORD_EXECUTOR.submit(
        _run_password_change,
        account_id,
        new_password,
        proxy,
        trigger,
    )

    logger.info(
        "[改密队列] 已加入：account_id=%s email=%s trigger=%s",
        account_id,
        email,
        trigger,
    )

    return {
        "accepted": True,
        "busy": False,
        "account_id": account_id,
        "email": email,
        "status": "queued",
        "trigger": str(trigger or "manual"),
    }


def enqueue_totp_reset(
    account_id: int,
    proxy: str = "",
    trigger: str = "manual",
) -> dict:
    """加入 TOTP 重置队列。

    Returns:
        {
            "accepted": bool,
            "busy": bool,
            "account_id": int,
            "email": str,
            "status": "queued" | "running" | "rejected",
            "trigger": str,
        }
    """
    account = db.get_account(account_id)
    if not account:
        return {
            "accepted": False,
            "busy": False,
            "account_id": account_id,
            "email": "",
            "status": "rejected",
            "trigger": str(trigger or "manual"),
        }

    email = str(account.get("email") or "").strip()

    with _QUEUE_LOCK:
        # 检查是否已在队列
        if account_id in _QUEUE_SLOTS:
            return {
                "accepted": False,
                "busy": True,
                "account_id": account_id,
                "email": email,
                "status": "running",
                "trigger": str(trigger or "manual"),
            }

        # 检查队列容量
        if len(_QUEUE_SLOTS) >= _QUEUE_LIMIT:
            return {
                "accepted": False,
                "busy": True,
                "account_id": account_id,
                "email": email,
                "status": "rejected",
                "trigger": str(trigger or "manual"),
            }

        _QUEUE_SLOTS[account_id] = "totp_reset"

    _TOTP_EXECUTOR.submit(
        _run_totp_reset,
        account_id,
        proxy,
        trigger,
    )

    logger.info(
        "[重置TOTP队列] 已加入：account_id=%s email=%s trigger=%s",
        account_id,
        email,
        trigger,
    )

    return {
        "accepted": True,
        "busy": False,
        "account_id": account_id,
        "email": email,
        "status": "queued",
        "trigger": str(trigger or "manual"),
    }


def configure_workers(workers: int | None) -> int:
    """调整并发线程数。"""
    global _WORKERS, _PASSWORD_EXECUTOR, _TOTP_EXECUTOR
    try:
        requested = int(workers)
    except (TypeError, ValueError):
        requested = _WORKERS
    requested = max(1, min(16, requested))
    with _EXECUTOR_LOCK:
        if requested == _WORKERS:
            return _WORKERS
        old_pwd = _PASSWORD_EXECUTOR
        old_totp = _TOTP_EXECUTOR
        _WORKERS = requested
        _PASSWORD_EXECUTOR = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="pwd-change")
        _TOTP_EXECUTOR = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="totp-reset")
    old_pwd.shutdown(wait=False, cancel_futures=False)
    old_totp.shutdown(wait=False, cancel_futures=False)
    logger.info("[凭据修改] 批量线程数已调整为 %s", _WORKERS)
    return _WORKERS


def queue_settings() -> dict:
    """返回当前队列配置。"""
    return {"workers": _WORKERS, "queue_limit": _QUEUE_LIMIT}


def queue_status() -> dict:
    """返回当前队列状态。"""
    with _QUEUE_LOCK:
        password_count = sum(1 for op in _QUEUE_SLOTS.values() if op == "password_change")
        totp_count = sum(1 for op in _QUEUE_SLOTS.values() if op == "totp_reset")
        return {
            "workers": _WORKERS,
            "queue_limit": _QUEUE_LIMIT,
            "total_queued": len(_QUEUE_SLOTS),
            "password_change_queued": password_count,
            "totp_reset_queued": totp_count,
        }
