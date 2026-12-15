# -*- coding: utf-8 -*-
"""VORA 提炼支付外部 API 客户端。

只做薄封装：
  - 统一 CDK 鉴权头与错误解析；
  - 保留协议支付 Set-Cookie，后续 GET/OTP/captcha/cancel 原样带回；
  - 所有参数由调用方传入，模块不私自写数据库。
"""
from __future__ import annotations

import json
from typing import Any

try:
    from curl_cffi import requests as _http
    _HAS_CURL = True
except Exception:  # pragma: no cover - 依赖缺失时退回标准库
    import requests as _http
    _HAS_CURL = False


class VoraApiError(RuntimeError):
    """外部 VORA API 业务错误。"""


def _http_impl():
    return _http


def _auth_headers(cdk: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {
        "X-CDK": cdk,
        "Authorization": f"Bearer {cdk}",
        "Accept": "application/json",
    }
    if extra:
        headers.update(extra)
    return headers


def _parse_payload(resp) -> dict:
    try:
        payload = resp.json()
    except Exception:
        payload = {"error": (getattr(resp, "text", "") or "")[:300]}
    if not isinstance(payload, dict):
        payload = {"raw": payload}
    return payload


def _raise_for_status(resp, payload: dict) -> None:
    status = int(getattr(resp, "status_code", 0) or 0)
    if 200 <= status < 300:
        return
    err = payload.get("error") or payload.get("message") or payload.get("detail") or f"HTTP {status}"
    raise VoraApiError(str(err)[:500])


def _extract_set_cookie(resp) -> str:
    headers = getattr(resp, "headers", None)
    if headers is None:
        return ""
    if hasattr(headers, "get_all"):
        try:
            values = headers.get_all("set-cookie") or []
        except Exception:
            values = []
    else:
        value = headers.get("set-cookie", "")
        values = [value] if value else []
    parts = []
    for raw in values:
        if not raw:
            continue
        parts.append(str(raw).split(";", 1)[0].strip())
    return "; ".join(parts)


def _request(
    method: str,
    url: str,
    *,
    cdk: str,
    json_body: dict | None = None,
    timeout: int = 30,
    cookie: str | None = None,
) -> tuple[dict, str]:
    headers = _auth_headers(cdk)
    if json_body is not None:
        headers["Content-Type"] = "application/json"
    if cookie:
        headers["Cookie"] = cookie
    req = _http.request(
        method.upper(),
        url,
        headers=headers,
        json=json_body,
        timeout=timeout,
    )
    payload = _parse_payload(req)
    _raise_for_status(req, payload)
    return payload, _extract_set_cookie(req)


def _base(*parts: str) -> str:
    from config import vora
    base = str(getattr(vora, "VORA_API_BASE", "") or "").strip().rstrip("/")
    if not base:
        raise VoraApiError("未配置 VORA_API_BASE")
    return base + "".join(f"/{str(p).strip('/')}" for p in parts if str(p).strip())


def _site(*parts: str) -> str:
    from config import vora
    base = str(getattr(vora, "VORA_SITE_BASE", "") or "").strip().rstrip("/")
    if not base:
        raise VoraApiError("未配置 VORA_SITE_BASE")
    return base + "".join(f"/{str(p).strip('/')}" for p in parts if str(p).strip())


def _cdk(value: str | None = None) -> str:
    from config import vora
    cdk = str(value or getattr(vora, "VORA_CDK", "") or "").strip()
    if not cdk:
        raise VoraApiError("未配置 VORA_CDK")
    return cdk


def verify_cdk(cdk: str | None = None) -> dict:
    code = _cdk(cdk)
    payload, _ = _request("POST", _base("cdk", "verify"), cdk=code, json_body={"cdk": code})
    payload.setdefault("ok", True)
    return payload


def catalog(cdk: str | None = None) -> dict:
    payload, _ = _request("GET", _base("catalog"), cdk=_cdk(cdk))
    return payload


def create_extract(
    token: str,
    *,
    plan: str,
    link_type: str,
    country: str,
    currency: str,
    entry_proxies: list[str],
    paypal_billing_rotate: bool,
    use_promo: bool,
    retry_count: int,
    cdk: str | None = None,
) -> dict:
    body = {
        "token": token,
        "plan": plan,
        "link_type": link_type,
        "country": country,
        "currency": currency,
        "entry_proxies": entry_proxies,
        "paypal_billing_rotate": bool(paypal_billing_rotate),
        "use_promo": bool(use_promo),
        "retry_count": int(retry_count),
    }
    payload, _ = _request("POST", _base("extract"), cdk=_cdk(cdk), json_body=body)
    if not payload.get("job_id"):
        raise VoraApiError(f"提链服务未返回 job_id: {json.dumps(payload, ensure_ascii=False)[:300]}")
    return payload


def get_extract(job_id: str, *, cdk: str | None = None) -> dict:
    payload, _ = _request("GET", _base("extract", job_id), cdk=_cdk(cdk))
    return payload


def cancel_extract(job_id: str, *, cdk: str | None = None) -> dict:
    payload, _ = _request("POST", _base("extract", job_id, "cancel"), cdk=_cdk(cdk))
    return payload


def create_protocol(
    *,
    paypal_url: str,
    phone: str,
    country: str,
    buyer_mode: str,
    proxies: list[str],
    cdk: str | None = None,
) -> tuple[dict, str]:
    body = {
        "paypal_url": paypal_url,
        "phone": phone,
        "country": country,
        "buyer_mode": buyer_mode,
        "proxies": proxies,
    }
    payload, cookie = _request("POST", _base("protocol"), cdk=_cdk(cdk), json_body=body)
    return payload, cookie


def get_protocol(job_id: str, *, cookie: str | None = None, log_offset: int | None = None, cdk: str | None = None) -> dict:
    url = _base("protocol", job_id)
    if log_offset is not None:
        url = f"{url}?log_offset={int(log_offset)}"
    payload, _ = _request("GET", url, cdk=_cdk(cdk), cookie=cookie)
    return payload


def submit_protocol_otp(job_id: str, value: str, *, cookie: str | None = None, cdk: str | None = None) -> dict:
    payload, _ = _request("POST", _base("protocol", job_id, "otp"), cdk=_cdk(cdk), json_body={"value": value}, cookie=cookie)
    return payload


def submit_protocol_captcha(job_id: str, value: str, *, cookie: str | None = None, cdk: str | None = None) -> dict:
    payload, _ = _request("POST", _base("protocol", job_id, "captcha"), cdk=_cdk(cdk), json_body={"value": value}, cookie=cookie)
    return payload


def cancel_protocol(job_id: str, *, cookie: str | None = None, cdk: str | None = None) -> dict:
    payload, _ = _request("POST", _base("protocol", job_id, "cancel"), cdk=_cdk(cdk), cookie=cookie)
    return payload


def sms_settings(cdk: str | None = None) -> dict:
    payload, _ = _request("GET", _site("api", "sms-desk", "settings"), cdk=_cdk(cdk))
    return payload


def update_sms_settings(settings: dict, *, cdk: str | None = None) -> dict:
    payload, _ = _request("POST", _site("api", "sms-desk", "settings"), cdk=_cdk(cdk), json_body=settings)
    return payload


def sms_balance(cdk: str | None = None) -> dict:
    payload, _ = _request("GET", _site("api", "sms-desk", "balance"), cdk=_cdk(cdk))
    return payload


def create_sms_job(provider: str, count: int, *, cdk: str | None = None) -> dict:
    payload, _ = _request("POST", _site("api", "sms-desk", "jobs"), cdk=_cdk(cdk), json_body={"provider": provider, "count": int(count)})
    return payload


def list_sms_jobs(cdk: str | None = None) -> dict:
    payload, _ = _request("GET", _site("api", "sms-desk", "jobs"), cdk=_cdk(cdk))
    return payload


def cancel_sms_job(job_id: str, *, cdk: str | None = None) -> dict:
    payload, _ = _request("POST", _site("api", "sms-desk", "jobs", job_id, "cancel"), cdk=_cdk(cdk))
    return payload


def iproyal_issue(count: int, ttl: int, *, cdk: str | None = None) -> dict:
    payload, _ = _request("POST", _site("api", "sms-desk", "iproyal", "issue"), cdk=_cdk(cdk), json_body={"count": int(count), "ttl": int(ttl)})
    return payload
