# -*- coding: utf-8 -*-
"""账号查活后台队列：共享密码/TOTP 登录流程 + 独立日志。"""
from __future__ import annotations

import logging
import os
import random
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from core import db
from core.account_liveness import check_account_liveness, log_path
from core.chatgpt_plan import resolve_plan_check_route
from core.roxy_proxy_chain import protocol_proxy_route

logger = logging.getLogger(__name__)

def _int_setting(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(str(os.getenv(name, default)).strip())
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


_WORKERS = _int_setting("LIVE_CHECK_WORKERS", 1, 1, 16)
_QUEUE_LIMIT = _int_setting("LIVE_CHECK_QUEUE_LIMIT", 500, _WORKERS, 5000)
_PROXY_ATTEMPTS = _int_setting("LIVE_CHECK_PROXY_ATTEMPTS", 10, 1, 10)
_EXECUTOR = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="live-check")
_EXECUTOR_LOCK = threading.RLock()
_QUEUE_SLOTS = threading.BoundedSemaphore(_QUEUE_LIMIT)
_RUNNING: set[int] = set()
_LOCK = threading.Lock()

_PROXY_RETRY_HINTS = (
    "proxy_failed",
    "browser_proxy_failed",
    "upstream_forbidden",
    "403",
    "cloudflare",
    "just a moment",
    "checking your browser",
    "challenge timeout",
    "找不到邮箱输入框/邮箱入口",
    "请稍候",
    "稍候",
    "お待ちください",
    "確認しています",
    "等待 /api/auth/session accesstoken 超时",
    "session 暂无 accesstoken",
    "openai 密码/totp 登录超时",
    "openai 登录入口未出现邮箱/密码/2fa 页面",
    "openai authorize 中间页等待超时",
    "openai 密码提交 3 次后仍停留在密码页",
    "err_ssl_protocol_error",
    "ssl_connect",
    "tls connect",
    "err_proxy_connection_failed",
    "err_connection_closed",
    "err_connection_reset",
    "proxy connect",
    "curl: (97)",
    "cannot complete socks5",
    "socks5 connection",
)


def _proxy_retry_candidates(selected_proxy: str | None) -> list[str]:
    first = str(selected_proxy or "").strip()
    if not first:
        return []
    # 查活/更新 AT 若已明确固定到本机代理，后续重试必须继续走同一个
    # 协议出口；把住宅 SOCKS 池混进来会绕过 10808，触发 curl(97)。
    try:
        from urllib.parse import urlsplit

        parsed = urlsplit(first if "://" in first else f"//{first}")
        host = (parsed.hostname or "").lower()
        if host in {"127.0.0.1", "localhost", "::1"}:
            return [first]
    except Exception:
        pass
    try:
        from config import proxy as proxy_cfg
        from core.proxy_leases import normalized_proxy_pool

        remaining = [item for item in normalized_proxy_pool(proxy_cfg.PROXY_POOL) if item != first]
        random.shuffle(remaining)
    except Exception:
        remaining = []
    return [first, *remaining[:max(0, _PROXY_ATTEMPTS - 1)]]


def _should_retry_with_new_proxy(result: dict) -> bool:
    if result.get("ok") or result.get("status") == "deactivated":
        return False
    error = str(result.get("error") or "").lower()
    return any(hint in error for hint in _PROXY_RETRY_HINTS)


def is_checking(email: str) -> bool:
    acc = db.get_account_by_email(email)
    if not acc:
        return False
    return str(acc.get("live_check_status") or "") in {"queued", "running"}


def _append_log(email: str, line: str, *, clear: bool = False) -> None:
    p = log_path(email)
    p.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%H:%M:%S")
    mode = "w" if clear else "a"
    with p.open(mode, encoding="utf-8") as f:
        f.write(f"{stamp} [INFO] {line}\n")


def _run_live_check(
    *,
    account_id: int,
    email: str,
    proxy: str | None,
    trigger: str,
    force_refresh: bool = False,
) -> dict:
    try:
        with _LOCK:
            _RUNNING.add(int(account_id))
        if not db.mark_account_live_check_running(account_id):
            _append_log(email, "[查活] 账号已删除或查活状态已被重置，取消执行")
            return {"ok": False, "status": "failed", "error": "账号已删除或查活状态已被重置"}
        account = db.get_account(account_id)
        if not account:
            _append_log(email, "[查活] 账号已删除，取消执行")
            return {"ok": False, "status": "failed", "error": "账号已删除"}
        openai_password = str(account.get("openai_password") or "").strip()
        totp_secret = str(account.get("totp_secret") or "").strip()
        current_access_token = str(account.get("access_token") or "").strip()
        route = resolve_plan_check_route(explicit_proxy=proxy)
        selected_proxy = route.get("proxy")
        _append_log(
            email,
            "[查活] 开始后台执行 "
            f"trigger={trigger} network_route={route.get('network_route')} "
            f"proxy_mode={route.get('proxy_mode')} proxy_used={route.get('proxy_used') or '-'} "
            f"fallback_reason={route.get('proxy_fallback_reason') or '-'}"
        )
        proxy_candidates = _proxy_retry_candidates(selected_proxy)
        if str(route.get("network_route") or "") != "proxy" or not proxy_candidates:
            raise RuntimeError("查活要求全程使用代理，但当前没有可用代理；请检查 PLAN_CHECK_PROXY_MODE/PROXY_POOL")

        result = {"ok": False, "status": "failed", "error": "代理查活未执行"}
        for attempt, candidate in enumerate(proxy_candidates, 1):
            from core.proxy_leases import mask_proxy

            with protocol_proxy_route(candidate) as (request_proxy, chain):
                if chain is not None:
                    _append_log(
                        email,
                        "[查活] 已建立纯协议代理链 "
                        f"10808 → residential ({mask_proxy(candidate)}) "
                        f"attempt={attempt}/{len(proxy_candidates)}",
                    )
                liveness_kwargs = {
                    "proxy": request_proxy,
                    "clear_log": False,
                    "current_access_token": current_access_token or None,
                    "openai_password": openai_password or None,
                    "totp_secret": totp_secret or None,
                }
                if force_refresh:
                    liveness_kwargs["force_refresh"] = True
                result = check_account_liveness(email, **liveness_kwargs)
                if chain is not None:
                    result["network_route"] = "proxy_chain"
                    result["proxy_used"] = mask_proxy(candidate)
            if not _should_retry_with_new_proxy(result) or attempt >= len(proxy_candidates):
                break
            _append_log(
                email,
                f"[查活] 当前代理被拦截或回调超时，关闭协议会话并更换代理重试（{attempt + 1}/{len(proxy_candidates)}）",
            )
        db.update_account_liveness(account_id, result)
        if result.get("ok"):
            if result.get("token_reused"):
                _append_log(email, "[查活] 完成：账号正常，现有 AT 已验证有效，无需重新登录")
            else:
                _append_log(email, "[查活] 完成：账号正常，已刷新最新 AT/accessToken")
        elif result.get("status") == "deactivated":
            _append_log(email, f"[查活] 完成：账号已废 {result.get('error') or ''}")
        else:
            _append_log(email, f"[查活] 完成：失败 {result.get('error') or ''}")
        return result
    except Exception as exc:
        result = {
            "ok": False,
            "status": "failed",
            "checked_at": datetime.now().isoformat(timespec="seconds"),
            "error": f"{type(exc).__name__}: {str(exc)[:500]}",
        }
        try:
            db.update_account_liveness(account_id, result)
        except Exception:
            logger.exception("[查活] 写入异常状态失败: account_id=%s", account_id)
        logger.exception("[查活] 后台异常: %s", email)
        try:
            _append_log(email, f"[查活] 后台异常：{result['error']}")
        except Exception:
            pass
        return result
    finally:
        with _LOCK:
            _RUNNING.discard(int(account_id))
        _QUEUE_SLOTS.release()


def enqueue_account_live_check(
    *,
    account_id: int,
    email: str,
    trigger: str = "manual",
    proxy: str | None = None,
    force_refresh: bool = False,
) -> dict:
    account_id = int(account_id)
    email = str(email or "").strip()
    if not email:
        return {"accepted": False, "busy": False, "error": "email 为空"}
    if not _QUEUE_SLOTS.acquire(blocking=False):
        return {"accepted": False, "busy": False, "queue_full": True, "error": "查活队列已满，请稍后重试"}
    if not db.claim_account_live_check(acc_id=account_id, trigger=trigger):
        _QUEUE_SLOTS.release()
        return {"accepted": False, "busy": True, "error": "该账号正在查活"}

    _append_log(email, f"[查活] 已入队 account_id={account_id} trigger={trigger}", clear=True)
    try:
        with _EXECUTOR_LOCK:
            executor = _EXECUTOR
            executor.submit(
                _run_live_check,
                account_id=account_id,
                email=email,
                proxy=proxy,
                trigger=str(trigger or "manual"),
                force_refresh=bool(force_refresh),
            )
    except Exception as exc:
        _QUEUE_SLOTS.release()
        result = {
            "ok": False,
            "status": "failed",
            "checked_at": datetime.now().isoformat(timespec="seconds"),
            "error": f"查活入队失败: {type(exc).__name__}: {str(exc)[:160]}",
        }
        db.update_account_liveness(account_id, result)
        _append_log(email, result["error"])
        return {"accepted": False, "busy": False, "error": result["error"]}

    return {
        "accepted": True,
        "busy": False,
        "account_id": account_id,
        "email": email,
        "status": "queued",
        "trigger": str(trigger or "manual"),
    }


def configure_workers(workers: int | None) -> int:
    """Resize the live-check executor for a batch without stopping running tasks."""
    global _WORKERS, _EXECUTOR
    try:
        requested = int(workers)
    except (TypeError, ValueError):
        requested = _WORKERS
    requested = max(1, min(16, requested))
    with _EXECUTOR_LOCK:
        if requested == _WORKERS:
            return _WORKERS
        old_executor = _EXECUTOR
        _WORKERS = requested
        _EXECUTOR = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="live-check")
    old_executor.shutdown(wait=False, cancel_futures=False)
    logger.info("[查活] 批量线程数已调整为 %s", _WORKERS)
    return _WORKERS


def queue_settings() -> dict:
    return {"workers": _WORKERS, "queue_limit": _QUEUE_LIMIT}
