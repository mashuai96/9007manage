# -*- coding: utf-8 -*-
"""mail.com 凭据分裂服务客户端。

输入主邮箱凭据，调用外部分裂服务生成可由 generic_api 邮箱池使用的
``邮箱----取码地址`` 记录。任何异常都必须避免回显邮箱密码。
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import urljoin, urlsplit

import requests

from config import email as email_config


_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_MAX_ACCOUNTS = 200


class MailcomSplitError(RuntimeError):
    """mail.com 分裂服务调用失败。"""


@dataclass(frozen=True)
class MailcomCredential:
    email: str
    password: str


def parse_credentials(text: str) -> list[MailcomCredential]:
    """解析 ``邮箱----密码``；兼容 ``====``，重复邮箱只保留第一条。"""
    records: list[MailcomCredential] = []
    seen: set[str] = set()
    invalid_lines: list[int] = []
    for line_no, raw in enumerate(str(text or "").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        delimiter = "----" if "----" in line else "====" if "====" in line else ""
        if not delimiter:
            invalid_lines.append(line_no)
            continue
        email, password = (part.strip() for part in line.split(delimiter, 1))
        normalized_email = email.lower()
        if not _EMAIL_RE.match(normalized_email) or not password:
            invalid_lines.append(line_no)
            continue
        if normalized_email in seen:
            continue
        seen.add(normalized_email)
        records.append(MailcomCredential(email=normalized_email, password=password))

    if invalid_lines:
        preview = ", ".join(str(value) for value in invalid_lines[:8])
        suffix = "..." if len(invalid_lines) > 8 else ""
        raise ValueError(f"第 {preview}{suffix} 行不是有效的 邮箱----密码")
    if not records:
        raise ValueError("未解析到有效的 mail.com 邮箱凭据（格式：邮箱----密码）")
    if len(records) > _MAX_ACCOUNTS:
        raise ValueError(f"单次最多导入 {_MAX_ACCOUNTS} 个邮箱")
    return records


def _service_base_url(value: str | None = None) -> str:
    raw = str(value or getattr(email_config, "MAILCOM_SPLITTER_BASE_URL", "") or "").strip().rstrip("/")
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise MailcomSplitError("mail.com 分裂服务地址无效") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.query or parsed.fragment:
        raise MailcomSplitError("mail.com 分裂服务地址必须是有效的 HTTP/HTTPS 根地址")
    return raw


def _safe_remote_message(response, secrets: list[str]) -> str:
    message = ""
    try:
        payload = response.json()
        if isinstance(payload, dict):
            message = str(payload.get("detail") or payload.get("error") or payload.get("message") or "")
    except Exception:
        message = ""
    if not message:
        message = str(getattr(response, "text", "") or "").strip()
    for secret in secrets:
        if secret:
            message = message.replace(secret, "***")
    message = re.sub(r"(?i)(password|passwd|pwd)(\s*[:=]\s*)[^\s,;}]+", r"\1\2***", message)
    return message[:240]


def _request_json(session, method: str, url: str, *, timeout: int, secrets: list[str], **kwargs) -> dict:
    try:
        response = session.request(method, url, timeout=timeout, **kwargs)
    except requests.RequestException as exc:
        raise MailcomSplitError(f"mail.com 分裂服务连接失败: {type(exc).__name__}") from exc
    except Exception as exc:
        raise MailcomSplitError(f"mail.com 分裂服务连接失败: {type(exc).__name__}") from exc
    if not 200 <= int(getattr(response, "status_code", 599) or 599) < 300:
        detail = _safe_remote_message(response, secrets)
        suffix = f": {detail}" if detail else ""
        raise MailcomSplitError(f"mail.com 分裂服务返回 HTTP {response.status_code}{suffix}")
    try:
        payload = response.json()
    except Exception as exc:
        raise MailcomSplitError("mail.com 分裂服务返回了无效 JSON") from exc
    if not isinstance(payload, dict):
        raise MailcomSplitError("mail.com 分裂服务返回结构无效")
    return payload


def _parse_route_line(line: str) -> dict | None:
    value = str(line or "").strip()
    if "----" not in value:
        return None
    address, url = (part.strip() for part in value.split("----", 1))
    return _validated_route(address, url)


def _validated_route(address: str, url: str) -> dict | None:
    email = str(address or "").strip().lower()
    target = str(url or "").strip()
    try:
        parsed = urlsplit(target)
    except ValueError:
        return None
    if not _EMAIL_RE.match(email) or parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return {"email": email, "code_url": target}


def split_credentials(
    credentials: list[MailcomCredential],
    *,
    split_count: int = 3,
    verify_login: bool = True,
    base_url: str | None = None,
    timeout: int | None = None,
    session=None,
) -> dict:
    """导入凭据、生成别名并返回可直接写入 generic_api 的记录。"""
    if not credentials:
        raise ValueError("mail.com 凭据为空")
    try:
        count = int(split_count)
    except (TypeError, ValueError) as exc:
        raise ValueError("分裂数量必须是 0 到 5 的整数") from exc
    if count < 0 or count > 5:
        raise ValueError("分裂数量必须在 0 到 5 之间")

    service_url = _service_base_url(base_url)
    request_timeout = max(5, min(180, int(timeout or getattr(email_config, "MAILCOM_SPLITTER_TIMEOUT", 60) or 60)))
    own_session = session is None
    http = session or requests.Session()
    secrets = [record.password for record in credentials]
    credential_text = "\n".join(f"{record.email}----{record.password}" for record in credentials)
    routes: dict[str, dict] = {}
    results: dict[str, dict] = {
        record.email: {"email": record.email, "verified": False, "split_count": 0, "error": ""}
        for record in credentials
    }

    try:
        imported = _request_json(
            http,
            "POST",
            urljoin(service_url + "/", "admin/import"),
            timeout=request_timeout,
            secrets=secrets,
            params={"verify": "true" if verify_login else "false"},
            data=credential_text.encode("utf-8"),
            headers={"Content-Type": "text/plain; charset=utf-8", "Accept": "application/json"},
        )
        for line in imported.get("lines") or []:
            route = _parse_route_line(line)
            if route:
                routes[route["email"]] = route
        for item in imported.get("results") or []:
            if not isinstance(item, dict):
                continue
            email = str(item.get("email") or "").strip().lower()
            if email not in results:
                continue
            verification = item.get("verification") or {}
            results[email]["verified"] = bool(verification.get("ok")) if isinstance(verification, dict) else False

        for credential in credentials:
            if count == 0:
                continue
            try:
                payload = _request_json(
                    http,
                    "POST",
                    urljoin(service_url + "/", "aliases/split"),
                    timeout=request_timeout,
                    secrets=secrets,
                    json={"email": credential.email, "password": credential.password, "count": count},
                    headers={"Accept": "application/json"},
                )
                added = 0
                for item in payload.get("routes") or []:
                    if not isinstance(item, dict):
                        continue
                    route = _validated_route(item.get("address"), item.get("url"))
                    if route:
                        routes[route["email"]] = route
                        added += 1
                results[credential.email]["split_count"] = added
            except MailcomSplitError as exc:
                results[credential.email]["error"] = str(exc)
    finally:
        if own_session:
            try:
                http.close()
            except Exception:
                pass

    records = list(routes.values())
    errors = [item for item in results.values() if item["error"]]
    if not records:
        detail = errors[0]["error"] if errors else "远端没有返回有效取码地址"
        raise MailcomSplitError(detail)
    return {
        "records": records,
        "lines": [f"{item['email']}----{item['code_url']}" for item in records],
        "results": list(results.values()),
        "source_count": len(credentials),
        "route_count": len(records),
        "errors": errors,
    }

