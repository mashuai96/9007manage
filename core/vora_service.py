# -*- coding: utf-8 -*-
"""提炼支付工作台后台编排：提炼、协议支付、接码状态。"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from core import db, vora_client, vora_sms

logger = logging.getLogger(__name__)

_EXECUTOR = ThreadPoolExecutor(max_workers=3, thread_name_prefix="vora")
_EXECUTOR_LOCK = threading.RLock()


def _cfg():
    from config import vora
    return vora


def _int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _split_proxies(raw) -> list[str]:
    if isinstance(raw, (list, tuple)):
        parts = [str(item).strip() for item in raw]
    else:
        text = str(raw or "")
        parts = [part.strip() for part in text.replace("\n", ",").split(",")]
    return [part for part in parts if part]


def settings() -> dict:
    vora = _cfg()
    return {
        "api_base": str(getattr(vora, "VORA_API_BASE", "") or "").strip(),
        "site_base": str(getattr(vora, "VORA_SITE_BASE", "") or "").strip(),
        "cdk_configured": bool(str(getattr(vora, "VORA_CDK", "") or "").strip()),
        "plan": str(getattr(vora, "VORA_PLAN", "plus") or "plus").strip(),
        "link_type": str(getattr(vora, "VORA_LINK_TYPE", "paypal") or "paypal").strip(),
        "country": str(getattr(vora, "VORA_COUNTRY", "GB") or "GB").strip().upper(),
        "currency": str(getattr(vora, "VORA_CURRENCY", "GBP") or "GBP").strip().upper(),
        "buyer_mode": str(getattr(vora, "VORA_BUYER_MODE", "identity_elevation") or "").strip(),
        "phone": str(getattr(vora, "VORA_PHONE", "") or "").strip(),
        "sms_provider": str(getattr(vora, "VORA_SMS_PROVIDER", "herosms") or "herosms").strip(),
        "sms_count": max(1, _int(getattr(vora, "VORA_SMS_COUNT", 1), 1)),
        "entry_proxy_count": len(_split_proxies(getattr(vora, "VORA_ENTRY_PROXIES", ""))),
        "protocol_proxy_count": len(_split_proxies(getattr(vora, "VORA_PROTOCOL_PROXIES", ""))),
    }


def configure_workers(workers: int | None) -> int:
    global _EXECUTOR
    vora = _cfg()
    try:
        requested = max(1, min(16, int(workers)))
    except (TypeError, ValueError):
        requested = _int(getattr(vora, "VORA_WORKERS", 3), 3)
    with _EXECUTOR_LOCK:
        if getattr(_EXECUTOR, "_max_workers", 0) == requested:
            return requested
        old = _EXECUTOR
        _EXECUTOR = ThreadPoolExecutor(max_workers=requested, thread_name_prefix="vora")
    old.shutdown(wait=False, cancel_futures=False)
    return requested


def _extract_opts(payload: dict) -> dict:
    vora = _cfg()
    data = payload or {}
    return {
        "plan": str(data.get("plan") or getattr(vora, "VORA_PLAN", "plus")).strip(),
        "link_type": str(data.get("link_type") or getattr(vora, "VORA_LINK_TYPE", "paypal")).strip(),
        "country": str(data.get("country") or getattr(vora, "VORA_COUNTRY", "GB")).strip().upper(),
        "currency": str(data.get("currency") or getattr(vora, "VORA_CURRENCY", "GBP")).strip().upper(),
        "entry_proxies": _split_proxies(data.get("entry_proxies") if "entry_proxies" in data else getattr(vora, "VORA_ENTRY_PROXIES", "")),
        "paypal_billing_rotate": bool(data.get("paypal_billing_rotate", getattr(vora, "VORA_PAYPAL_BILLING_ROTATE", False))),
        "use_promo": bool(data.get("use_promo", getattr(vora, "VORA_USE_PROMO", True))),
        "retry_count": _int(data.get("retry_count", getattr(vora, "VORA_RETRY_COUNT", 5)), 5),
    }


def extract_opts(payload: dict) -> dict:
    """WebUI 路由用的公开别名。"""
    return _extract_opts(payload)


def _extract_link(payload: dict) -> str:
    if isinstance(payload.get("link"), str) and payload["link"].strip():
        return payload["link"].strip()
    result = payload.get("result")
    if isinstance(result, dict):
        for key in ("link", "long_url", "paypal_url", "url"):
            if isinstance(result.get(key), str) and result[key].strip():
                return result[key].strip()
    for key in ("long_url", "paypal_url", "copy_paste"):
        if isinstance(payload.get(key), str) and payload[key].strip():
            return payload[key].strip()
    return ""


def run_extract(account_id: int, opts: dict) -> dict:
    account_id = int(account_id)
    acc = db.get_account(account_id)
    email = str((acc or {}).get("email") or "")
    token = str((acc or {}).get("access_token") or "").strip()
    if not token:
        error = "账号缺少 access_token，先到账号页更新 AT"
        db.update_account_vora_state(account_id, {"vora_extract_status": "failed", "vora_extract_error": error, "vora_extract_updated_at": _now()})
        return {"ok": False, "error": error}
    timeout = _int(getattr(_cfg(), "VORA_POLL_TIMEOUT", 180), 180)
    interval = float(getattr(_cfg(), "VORA_POLL_INTERVAL", 2.0) or 2.0)
    started = time.monotonic()
    try:
        job = vora_client.create_extract(token, **opts)
        job_id = str(job.get("job_id") or "")
        db.update_account_vora_state(account_id, {
            "vora_extract_job_id": job_id,
            "vora_extract_status": "running",
            "vora_extract_error": "",
            "vora_extract_updated_at": _now(),
        })
        while True:
            if time.monotonic() - started > timeout:
                raise vora_client.VoraApiError("提链轮询超时")
            time.sleep(max(0.5, interval))
            state = vora_client.get_extract(job_id)
            status = str(state.get("status") or "").lower()
            if status == "succeeded":
                link = _extract_link(state)
                values = {
                    "vora_extract_status": "succeeded",
                    "vora_extract_link": link,
                    "vora_extract_error": "",
                    "vora_extract_updated_at": _now(),
                }
                if state.get("link") is not None:
                    values["vora_extract_result_json"] = _safe_json(state)
                db.update_account_vora_state(account_id, values)
                return {"ok": True, "account_id": account_id, "status": "succeeded", "link": link}
            if status in {"failed", "cancelled"}:
                error = str(state.get("error") or state.get("message") or status)[:500]
                db.update_account_vora_state(account_id, {
                    "vora_extract_status": status,
                    "vora_extract_error": error,
                    "vora_extract_updated_at": _now(),
                })
                return {"ok": False, "account_id": account_id, "status": status, "error": error}
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"[:500]
        logger.warning("[VORA提炼] 失败 account_id=%s email=%s error=%s", account_id, email, error)
        db.update_account_vora_state(account_id, {
            "vora_extract_status": "failed",
            "vora_extract_error": error,
            "vora_extract_updated_at": _now(),
        })
        return {"ok": False, "account_id": account_id, "status": "failed", "error": error}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _safe_json(value) -> str:
    import json
    try:
        return json.dumps(value, ensure_ascii=False)
    except Exception:
        return ""


def enqueue_extract(account_ids: list[int], opts: dict, workers: int | None = None) -> dict:
    configure_workers(workers)
    started, skipped = [], []
    for raw in account_ids:
        try:
            account_id = int(raw)
        except (TypeError, ValueError):
            skipped.append({"id": raw, "reason": "ID 非法"})
            continue
        acc = db.get_account(account_id)
        if not acc:
            skipped.append({"id": account_id, "reason": "账号不存在"})
            continue
        email = str(acc.get("email") or "")
        if not db.claim_account_vora_job(account_id, "extract"):
            skipped.append({"id": account_id, "email": email, "reason": "该账号提炼/任务仍在运行"})
            continue
        started.append({"id": account_id, "email": email})
        with _EXECUTOR_LOCK:
            _EXECUTOR.submit(run_extract, account_id, opts)
    return {"started": started, "skipped": skipped}


def refresh_extract(account_id: int) -> dict | None:
    acc = db.get_account(account_id)
    if not acc:
        return None
    job_id = str(acc.get("vora_extract_job_id") or "").strip()
    status = str(acc.get("vora_extract_status") or "").lower()
    if not job_id or status in {"", "succeeded", "failed", "cancelled"}:
        return None
    try:
        state = vora_client.get_extract(job_id)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"[:500]
        db.update_account_vora_state(account_id, {
            "vora_extract_status": "failed",
            "vora_extract_error": error,
            "vora_extract_updated_at": _now(),
        })
        return {"ok": False, "status": "failed", "error": error}
    remote_status = str(state.get("status") or "").lower()
    if remote_status == "succeeded":
        link = _extract_link(state)
        db.update_account_vora_state(account_id, {
            "vora_extract_status": "succeeded",
            "vora_extract_link": link,
            "vora_extract_error": "",
            "vora_extract_updated_at": _now(),
        })
        return {"ok": True, "status": "succeeded", "link": link}
    if remote_status in {"failed", "cancelled"}:
        error = str(state.get("error") or state.get("message") or remote_status)[:500]
        db.update_account_vora_state(account_id, {
            "vora_extract_status": remote_status,
            "vora_extract_error": error,
            "vora_extract_updated_at": _now(),
        })
        return {"ok": False, "status": remote_status, "error": error}
    db.update_account_vora_state(account_id, {"vora_extract_updated_at": _now()})
    return {"ok": False, "status": "running"}


def cancel_extract_for_account(account_id: int) -> dict:
    acc = db.get_account(account_id)
    if not acc:
        return {"ok": False, "error": "账号不存在"}
    job_id = str(acc.get("vora_extract_job_id") or "").strip()
    if not job_id:
        return {"ok": False, "error": "该账号没有提炼任务"}
    try:
        payload = vora_client.cancel_extract(job_id)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:500]}
    db.update_account_vora_state(account_id, {
        "vora_extract_status": str(payload.get("status") or "cancelled").lower(),
        "vora_extract_error": "",
        "vora_extract_updated_at": _now(),
    })
    return {"ok": True, "status": str(payload.get("status") or "cancelled")}


def create_protocol(account_id: int, payload: dict | None = None) -> dict:
    data = payload or {}
    acc = db.get_account(account_id)
    if not acc:
        return {"ok": False, "error": "账号不存在"}
    paypal_url = str(data.get("paypal_url") or acc.get("vora_extract_link") or "").strip()
    if not paypal_url:
        return {"ok": False, "error": "还没有可用的提链 PayPal 链接，请先提炼"}
    if not db.claim_account_vora_job(account_id, "protocol"):
        return {"ok": False, "error": "该账号协议支付仍在进行中"}

    phone = str(data.get("phone") or getattr(_cfg(), "VORA_PHONE", "") or acc.get("vora_sms_number") or "").strip()
    acquired_activation_id = ""
    if not phone:
        try:
            acquired_activation_id, acquired_phone = vora_sms.acquire_number()
        except Exception as exc:
            error = f"自动取号失败：{type(exc).__name__}: {exc}"[:500]
            db.update_account_vora_state(account_id, {
                "vora_protocol_status": "failed",
                "vora_protocol_error": error,
                "vora_protocol_updated_at": _now(),
            })
            return {"ok": False, "error": error}
        phone = acquired_phone
        db.update_account_vora_state(account_id, {
            "vora_sms_activation_id": acquired_activation_id,
            "vora_sms_number": phone,
            "vora_sms_status": "waiting",
            "vora_sms_code": "",
            "vora_sms_error": "",
            "vora_sms_updated_at": _now(),
        })
    opts = {
        "paypal_url": paypal_url,
        "phone": phone,
        "country": str(data.get("country") or getattr(_cfg(), "VORA_COUNTRY", "GB")).strip().upper(),
        "buyer_mode": str(data.get("buyer_mode") or getattr(_cfg(), "VORA_BUYER_MODE", "identity_elevation")).strip(),
        "proxies": _split_proxies(data.get("proxies") if "proxies" in data else getattr(_cfg(), "VORA_PROTOCOL_PROXIES", "")),
    }
    try:
        job, cookie = vora_client.create_protocol(**opts)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"[:500]
        values = {
            "vora_protocol_status": "failed",
            "vora_protocol_error": error,
            "vora_protocol_updated_at": _now(),
        }
        if acquired_activation_id:
            vora_sms.cancel(acquired_activation_id)
            values.update({"vora_sms_status": "cancelled", "vora_sms_error": error})
        db.update_account_vora_state(account_id, values)
        return {"ok": False, "error": error}
    job_id = str(job.get("job_id") or "")
    db.update_account_vora_state(account_id, {
        "vora_protocol_job_id": job_id,
        "vora_protocol_status": "running",
        "vora_protocol_phase": str(job.get("phase") or "running"),
        "vora_protocol_stage": str(job.get("stage") or ""),
        "vora_protocol_percent": job.get("percent"),
        "vora_protocol_message": str(job.get("message") or ""),
        "vora_protocol_error": "",
        "vora_protocol_cookie": cookie,
        "vora_protocol_authorized": bool(job.get("authorized")),
        "vora_protocol_updated_at": _now(),
    })
    return {"ok": True, "job_id": job_id, "phase": job.get("phase"), "awaiting_otp": bool(job.get("awaiting_otp"))}

def _protocol_values(payload: dict) -> dict:
    status = str(payload.get("status") or "").lower()
    phase = str(payload.get("phase") or status or "running").lower()
    authorized = bool(payload.get("authorized"))
    if status == "succeeded" or authorized:
        status = "succeeded"
    values = {
        "vora_protocol_status": status,
        "vora_protocol_phase": phase,
        "vora_protocol_stage": str(payload.get("stage") or payload.get("text") or ""),
        "vora_protocol_percent": payload.get("percent"),
        "vora_protocol_message": str(payload.get("message") or payload.get("last_log") or ""),
        "vora_protocol_authorized": authorized,
        "vora_protocol_error": "" if status not in {"failed", "cancelled"} else str(payload.get("error") or payload.get("message") or status)[:500],
        "vora_protocol_updated_at": _now(),
    }
    return values


def refresh_protocol(account_id: int) -> dict | None:
    acc = db.get_account(account_id)
    if not acc:
        return None
    job_id = str(acc.get("vora_protocol_job_id") or "").strip()
    if not job_id:
        return None
    cookie = str(acc.get("vora_protocol_cookie") or "") or None
    try:
        payload = vora_client.get_protocol(job_id, cookie=cookie)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"[:500]
        db.update_account_vora_state(account_id, {
            "vora_protocol_status": "failed",
            "vora_protocol_error": error,
            "vora_protocol_updated_at": _now(),
        })
        return {"ok": False, "status": "failed", "error": error}
    values = _protocol_values(payload)
    db.update_account_vora_state(account_id, values)
    _sync_sms_with_protocol(account_id, values)
    return {"ok": True, **{k: payload.get(k) for k in ("status", "phase", "awaiting_otp", "awaiting_captcha", "percent", "message")}}


def submit_protocol_action(account_id: int, action: str, value: str | None = None) -> dict:
    acc = db.get_account(account_id)
    if not acc:
        return {"ok": False, "error": "账号不存在"}
    job_id = str(acc.get("vora_protocol_job_id") or "").strip()
    if not job_id:
        return {"ok": False, "error": "该账号没有协议支付任务"}
    cookie = str(acc.get("vora_protocol_cookie") or "") or None
    try:
        if action == "otp":
            payload = vora_client.submit_protocol_otp(job_id, str(value or "").strip(), cookie=cookie)
        elif action == "captcha":
            payload = vora_client.submit_protocol_captcha(job_id, str(value or "").strip(), cookie=cookie)
        elif action == "cancel":
            payload = vora_client.cancel_protocol(job_id, cookie=cookie)
        else:
            return {"ok": False, "error": "不支持的协议操作"}
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"[:500]
        db.update_account_vora_state(account_id, {"vora_protocol_error": error, "vora_protocol_updated_at": _now()})
        return {"ok": False, "error": error}
    values = _protocol_values(payload)
    db.update_account_vora_state(account_id, values)
    _sync_sms_with_protocol(account_id, values)
    return {"ok": True, "payload": payload}


def create_sms_for_account(account_id: int, provider: str | None = None, count: int | None = None) -> dict:
    try:
        activation_id, number = vora_sms.acquire_number()
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"[:500]
        db.update_account_vora_state(account_id, {"vora_sms_status": "failed", "vora_sms_error": error, "vora_sms_updated_at": _now()})
        return {"ok": False, "error": error}
    db.update_account_vora_state(account_id, {
        "vora_sms_activation_id": activation_id,
        "vora_sms_status": "waiting",
        "vora_sms_number": number,
        "vora_sms_code": "",
        "vora_sms_error": "",
        "vora_sms_updated_at": _now(),
    })
    return {"ok": True, "activation_id": activation_id, "number": number, "status": "waiting"}


def refresh_sms(account_id: int) -> dict | None:
    acc = db.get_account(account_id)
    if not acc:
        return None
    activation_id = str(acc.get("vora_sms_activation_id") or "").strip()
    if not activation_id:
        return None
    try:
        state = vora_sms.fetch_code(activation_id)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"[:500]
        db.update_account_vora_state(account_id, {"vora_sms_error": error, "vora_sms_updated_at": _now()})
        return {"ok": False, "error": error}
    values = {"vora_sms_updated_at": _now()}
    if state.get("status") == "received":
        values["vora_sms_status"] = "received"
        values["vora_sms_code"] = state.get("code") or ""
    elif state.get("status") == "cancelled":
        values["vora_sms_status"] = "cancelled"
    else:
        values["vora_sms_status"] = "waiting"
    db.update_account_vora_state(account_id, values)
    return {"ok": True, **values}


def cancel_sms_for_account(account_id: int) -> dict:
    acc = db.get_account(account_id)
    if not acc:
        return {"ok": False, "error": "账号不存在"}
    activation_id = str(acc.get("vora_sms_activation_id") or "").strip()
    if not activation_id:
        return {"ok": False, "error": "该账号没有接码任务"}
    vora_sms.cancel(activation_id)
    db.update_account_vora_state(account_id, {
        "vora_sms_status": "cancelled",
        "vora_sms_error": "",
        "vora_sms_updated_at": _now(),
    })
    return {"ok": True, "status": "cancelled"}


def _sync_sms_with_protocol(account_id: int, values: dict) -> None:
    """协议终态后同步 HeroSMS 激活：成功标记完成，失败/取消释放号码。"""
    activation_id = str((db.get_account(account_id) or {}).get("vora_sms_activation_id") or "").strip()
    if not activation_id:
        return
    status = str(values.get("vora_protocol_status") or "")
    if status == "succeeded":
        try:
            vora_sms.complete(activation_id)
            db.update_account_vora_state(account_id, {"vora_sms_status": "completed", "vora_sms_updated_at": _now()})
        except Exception as exc:
            logger.warning("[VORA接码] 标记完成失败 activation_id=%s error=%s", activation_id, exc)
    elif status in {"failed", "cancelled"}:
        vora_sms.cancel(activation_id)
        db.update_account_vora_state(account_id, {"vora_sms_status": "cancelled", "vora_sms_updated_at": _now()})
