# -*- coding: utf-8 -*-
"""协议支付取号：HeroSMS 的 SMS-Activate 兼容接口（独立于注册接码配置）。"""
from __future__ import annotations

import logging
from typing import Any

try:
    from curl_cffi import requests as _curl
    _HAS_CURL = True
except Exception:  # pragma: no cover
    import requests as _curl
    _HAS_CURL = False

from config import vora as _cfg

logger = logging.getLogger(__name__)


class VoraSmsError(RuntimeError):
    """取号平台通用错误。"""


class VoraSmsNoNumbersError(VoraSmsError):
    """暂无可用号码。"""


class VoraSmsNoBalanceError(VoraSmsError):
    """余额不足。"""


def _settings() -> tuple[str, str, str]:
    api_base = str(getattr(_cfg, "VORA_SMS_API_BASE", "") or "").strip()
    api_key = str(getattr(_cfg, "VORA_SMS_API_KEY", "") or "").strip()
    service = str(getattr(_cfg, "VORA_SMS_SERVICE", "pa") or "pa").strip()
    return api_base, api_key, service


def _request(params: dict[str, Any]) -> str:
    api_base, api_key, _ = _settings()
    if not api_base:
        raise VoraSmsError("VORA_SMS_API_BASE 为空")
    if not api_key:
        raise VoraSmsError("VORA_SMS_API_KEY 为空")
    timeout = int(getattr(_cfg, "VORA_REQUEST_TIMEOUT", 30) or 30)
    if _HAS_CURL:
        resp = _curl.get(api_base, params={"api_key": api_key, **params}, timeout=timeout)
        status = int(getattr(resp, "status_code", 0) or 0)
        text = (getattr(resp, "text", "") or "").strip()
    else:
        from urllib.parse import urlencode
        from urllib.request import urlopen
        url = f"{api_base}?{urlencode({'api_key': api_key, **params})}"
        with urlopen(url, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            text = resp.read().decode("utf-8", "replace").strip()
    if status != 200:
        raise VoraSmsError(f"HeroSMS HTTP {status}: {text[:200]}")
    if text == "BAD_KEY":
        raise VoraSmsError("HeroSMS API Key 无效（BAD_KEY）")
    if text == "NO_BALANCE":
        raise VoraSmsNoBalanceError("HeroSMS 余额不足（NO_BALANCE）")
    if text == "NO_NUMBERS":
        raise VoraSmsNoNumbersError("HeroSMS 暂无可用号码（NO_NUMBERS）")
    if text in {"BAD_ACTION", "BAD_SERVICE", "BAD_STATUS"}:
        raise VoraSmsError(f"HeroSMS 请求参数错误：{text}")
    if text == "NO_ACTIVATION":
        raise VoraSmsError("激活 ID 不存在（NO_ACTIVATION）")
    return text


def acquire_number(service: str | None = None, country: str | None = None, max_price: str | None = None) -> tuple[str, str]:
    """取一个号码，返回 (activation_id, phone)；phone 不带 + 前缀。"""
    _, _, default_service = _settings()
    params: dict[str, Any] = {
        "action": "getNumber",
        "service": str(service or default_service).strip(),
    }
    country = str(country or getattr(_cfg, "VORA_SMS_COUNTRY", "") or "").strip()
    if country:
        params["country"] = country
    max_price = str(max_price or getattr(_cfg, "VORA_SMS_MAX_PRICE", "") or "").strip()
    if max_price:
        params["maxPrice"] = max_price
    text = _request(params)
    if not text.startswith("ACCESS_NUMBER:"):
        raise VoraSmsError(f"getNumber 非预期响应：{text[:200]}")
    parts = text.split(":")
    if len(parts) < 3:
        raise VoraSmsError(f"getNumber 响应格式异常：{text[:200]}")
    activation_id = parts[1].strip()
    phone = parts[2].strip()
    logger.info("[VORA接码] 取号成功 activation_id=%s", activation_id)
    return activation_id, phone


def fetch_code(activation_id: str) -> dict:
    """单次查询验证码：返回 {"status": "wait|received|cancelled", "code": "..."}。"""
    text = _request({"action": "getStatus", "id": str(activation_id).strip()})
    if text.startswith("STATUS_OK:"):
        code = text.split(":", 1)[1].strip()
        logger.info("[VORA接码] 收到验证码 activation_id=%s", activation_id)
        return {"status": "received", "code": code}
    if text == "STATUS_CANCEL":
        return {"status": "cancelled", "code": ""}
    # STATUS_WAIT_CODE / STATUS_WAIT_RETRY:... / STATUS_WAIT_RESEND
    return {"status": "wait", "code": ""}


def set_status(activation_id: str, status: int) -> str:
    return _request({"action": "setStatus", "status": str(status), "id": str(activation_id).strip()})


def complete(activation_id: str) -> None:
    text = set_status(activation_id, 6)
    if text != "ACCESS_ACTIVATION":
        raise VoraSmsError(f"HeroSMS 未确认完成（status=6）：{text[:200]}")
    logger.info("[VORA接码] 已标记完成 activation_id=%s", activation_id)


def cancel(activation_id: str) -> None:
    try:
        text = set_status(activation_id, 8)
        logger.info("[VORA接码] 已取消 activation_id=%s response=%s", activation_id, text)
    except Exception as exc:
        logger.warning("[VORA接码] 取消失败（请到平台手动取消）activation_id=%s error=%s", activation_id, exc)
