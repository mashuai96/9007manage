from __future__ import annotations

import threading
from urllib.parse import quote, unquote, urlsplit

from curl_cffi.requests import Session as CurlSession


_SUPPORTED_SCHEMES = {"http", "https", "socks5", "socks5h"}


def _host_for_url(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def normalize_proxy_url(raw: str) -> str:
    value = str(raw or "").strip()
    if not value:
        raise ValueError("代理为空")

    if "://" not in value:
        parts = value.split(":", 3)
        if len(parts) != 4:
            raise ValueError("代理需为 host:port:user:password")
        host, port_text, username, password = (part.strip() for part in parts)
        if not host or not port_text.isdigit() or not username or not password:
            raise ValueError("代理字段不完整或端口无效")
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise ValueError("代理端口超出范围")
        auth = f"{quote(username, safe='')}:{quote(password, safe='')}@"
        return f"http://{auth}{_host_for_url(host)}:{port}"

    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("代理地址或端口无效") from exc
    scheme = parsed.scheme.lower()
    if scheme not in _SUPPORTED_SCHEMES:
        raise ValueError("代理协议仅支持 http/https/socks5/socks5h")
    if not parsed.hostname or not port:
        raise ValueError("代理地址缺少主机或端口")
    if not 1 <= int(port) <= 65535:
        raise ValueError("代理端口超出范围")
    if parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
        raise ValueError("代理 URL 不应包含路径、查询参数或片段")
    if (parsed.username is None) != (parsed.password is None):
        raise ValueError("代理认证信息不完整")
    auth = ""
    if parsed.username is not None:
        username = quote(unquote(parsed.username), safe="")
        password = quote(unquote(parsed.password or ""), safe="")
        auth = f"{username}:{password}@"
    return f"{scheme}://{auth}{_host_for_url(parsed.hostname)}:{port}"


def mask_proxy(proxy: str) -> str:
    parsed = urlsplit(normalize_proxy_url(proxy))
    auth = "***:***@" if parsed.username is not None else ""
    return f"{parsed.scheme}://{auth}{_host_for_url(parsed.hostname or '')}:{parsed.port}"


def normalized_proxy_pool(values) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for value in values or []:
        try:
            proxy = normalize_proxy_url(value)
        except ValueError:
            continue
        if proxy not in seen:
            normalized.append(proxy)
            seen.add(proxy)
    return normalized


def preflight_proxy(
    proxy: str,
    *,
    timeout: int = 10,
    session_factory=CurlSession,
) -> bool:
    session = session_factory()
    try:
        normalized = normalize_proxy_url(proxy)
        response = session.get(
            "https://auth.openai.com/",
            proxies={"http": normalized, "https": normalized},
            timeout=max(1, int(timeout)),
            allow_redirects=False,
        )
        return int(getattr(response, "status_code", 599) or 599) < 500
    except Exception:
        return False
    finally:
        try:
            session.close()
        except Exception:
            pass


class ProxyLeaseRegistry:
    def __init__(self, pool_loader):
        self._pool_loader = pool_loader
        self._lock = threading.RLock()
        self._leases: dict[str, str] = {}

    def reserve(self, account_key: str, excluded: set[str] | None = None) -> str | None:
        key = str(account_key)
        excluded = excluded or set()
        with self._lock:
            if key in self._leases:
                return self._leases[key]
            leased = set(self._leases.values())
            selected = next(
                (
                    value
                    for value in normalized_proxy_pool(self._pool_loader())
                    if value not in leased and value not in excluded
                ),
                None,
            )
            if selected is not None:
                self._leases[key] = selected
            return selected

    def reserve_working(self, account_key: str, checker, *, max_attempts: int = 3) -> str | None:
        excluded: set[str] = set()
        for _ in range(max(1, int(max_attempts))):
            candidate = self.reserve(account_key, excluded=excluded)
            if candidate is None:
                return None
            if checker(candidate):
                return candidate
            excluded.add(candidate)
            self.release(account_key)
        return None

    def release(self, account_key: str) -> None:
        with self._lock:
            self._leases.pop(str(account_key), None)


def _configured_proxy_pool():
    from config import proxy as proxy_config

    return list(getattr(proxy_config, "PROXY_POOL", []) or [])


registry = ProxyLeaseRegistry(_configured_proxy_pool)
