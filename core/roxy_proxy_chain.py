from __future__ import annotations

import json
import ipaddress
import logging
import os
import platform
import random
import re
import socket
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit

from config import roxybrowser as _cfg
from core.proxy_leases import mask_proxy, normalize_proxy_url


logger = logging.getLogger(__name__)


def _runtime_path(value: str) -> str:
    path = str(value or "").strip().strip('"')
    if not path or platform.system().lower() != "linux":
        return path
    match = re.match(r"^([A-Za-z]):[\\/](.*)$", path)
    if not match:
        return path
    candidate = f"/mnt/{match.group(1).lower()}/{match.group(2).replace(chr(92), '/')}"
    return candidate if os.path.isfile(candidate) else path


def _windows_path(path: Path) -> str:
    if platform.system().lower() != "linux":
        return str(path)
    result = subprocess.run(
        ["wslpath", "-w", str(path)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )
    if result.returncode != 0 or not str(result.stdout or "").strip():
        raise RuntimeError("无法把代理链配置路径转换为 Windows 路径")
    return str(result.stdout).strip()


def _discover_sing_box() -> str:
    configured = _runtime_path(
        str(getattr(_cfg, "ROXY_PROXY_CHAIN_SING_BOX_PATH", "") or "")
    )
    if configured and os.path.isfile(configured):
        return configured
    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "(Get-Process -Name sing-box -ErrorAction SilentlyContinue | "
                "Select-Object -First 1 -ExpandProperty Path)",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        discovered = _runtime_path(str(result.stdout or "").strip())
        if discovered and os.path.isfile(discovered):
            return discovered
    except Exception:
        pass
    raise RuntimeError(
        "未找到 sing-box.exe；请配置 ROXY_PROXY_CHAIN_SING_BOX_PATH"
    )


def _socks_outbound(tag: str, proxy_url: str, *, detour: str | None = None) -> dict:
    proxy = normalize_proxy_url(proxy_url)
    parsed = urlsplit(proxy)
    if parsed.scheme not in {"socks5", "socks5h"}:
        raise ValueError(f"代理链仅支持 SOCKS5 跳点: {mask_proxy(proxy)}")
    body = {
        "type": "socks",
        "tag": tag,
        "server": parsed.hostname,
        "server_port": parsed.port,
        "version": "5",
    }
    if parsed.username is not None:
        body["username"] = unquote(parsed.username)
        body["password"] = unquote(parsed.password or "")
    if detour:
        body["detour"] = detour
    return body


def _log_tail(handle, max_bytes: int = 2600) -> str:
    if handle is None:
        return ""
    try:
        handle.flush()
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(max(0, size - max_bytes))
        raw = handle.read()
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw or "")
        text = re.sub(r"(?i)\b(https?|socks5h?)://[^\s/@]+@", r"\1://***:***@", text)
        return " ".join(text.split())[-max_bytes:]
    except Exception:
        return ""


@dataclass
class RoxyProxyChain:
    process: object
    local_proxy_url: str
    upstream_proxy_url: str
    config_path: Path
    log_handle: object

    @property
    def local_http_proxy_url(self) -> str:
        """The mixed inbound also accepts HTTP CONNECT from curl_cffi."""
        return self.local_proxy_url.replace("socks5://", "http://", 1)

    def close(self) -> None:
        process = self.process
        if process is not None:
            try:
                process.terminate()
                process.wait(timeout=5)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass
        try:
            self.log_handle.close()
        except Exception:
            pass
        try:
            self.config_path.unlink(missing_ok=True)
        except Exception:
            pass


def start_roxy_proxy_chain(upstream_proxy: str) -> RoxyProxyChain:
    """Expose one local SOCKS5 port backed by 10808 -> residential SOCKS5."""
    upstream = normalize_proxy_url(upstream_proxy)
    front = normalize_proxy_url(
        str(
            getattr(
                _cfg,
                "ROXY_PROXY_CHAIN_FRONT",
                "socks5h://127.0.0.1:10808",
            )
            or "socks5h://127.0.0.1:10808"
        )
    )
    executable = _discover_sing_box()
    start_timeout = max(
        3,
        int(getattr(_cfg, "ROXY_PROXY_CHAIN_START_TIMEOUT", 10) or 10),
    )
    runtime_dir = Path(__file__).resolve().parents[1] / "registration_diagnostics"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    last_error = ""

    for _ in range(8):
        port = random.randint(39000, 41999)
        config_path = runtime_dir / f".roxy-proxy-chain-{uuid.uuid4().hex}.json"
        config = {
            "log": {"level": "warn", "timestamp": True},
            "inbounds": [
                {
                    "type": "mixed",
                    "tag": "roxy-local",
                    "listen": "127.0.0.1",
                    "listen_port": port,
                }
            ],
            "outbounds": [
                _socks_outbound("residential", upstream, detour="front-10808"),
                _socks_outbound("front-10808", front),
            ],
            "route": {"final": "residential"},
        }
        config_path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        try:
            os.chmod(config_path, 0o600)
        except OSError:
            pass
        windows_config = _windows_path(config_path)
        checked = subprocess.run(
            [executable, "check", "-c", windows_config],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if checked.returncode != 0:
            config_path.unlink(missing_ok=True)
            detail = " ".join(str(checked.stderr or checked.stdout or "").split())[:1200]
            raise RuntimeError(f"sing-box 代理链配置无效: {detail}")

        log_handle = tempfile.TemporaryFile(mode="w+b")
        try:
            process = subprocess.Popen(
                [executable, "run", "-c", windows_config, "--disable-color"],
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
            )
        except Exception:
            log_handle.close()
            config_path.unlink(missing_ok=True)
            raise

        deadline = time.time() + start_timeout
        while time.time() < deadline:
            if process.poll() is not None:
                last_error = (
                    f"sing-box 代理链提前退出 code={process.returncode}: "
                    f"{_log_tail(log_handle)}"
                )
                break
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.4):
                    # sing-box has fully loaded the configuration once the
                    # inbound is listening. Remove the credential-bearing
                    # file immediately so a hard-killed registration worker
                    # cannot leave proxy usernames/passwords on disk.
                    try:
                        config_path.unlink(missing_ok=True)
                    except OSError:
                        logger.warning(
                            "[Roxy代理链] 临时配置立即清理失败，任务结束时将再次清理：%s",
                            config_path.name,
                        )
                    chain = RoxyProxyChain(
                        process=process,
                        local_proxy_url=f"socks5://127.0.0.1:{port}",
                        upstream_proxy_url=upstream,
                        config_path=config_path,
                        log_handle=log_handle,
                    )
                    logger.info(
                        "[Roxy代理链] 已启动：Roxy -> 127.0.0.1:%s -> %s -> %s",
                        port,
                        mask_proxy(front),
                        mask_proxy(upstream),
                    )
                    return chain
            except OSError:
                time.sleep(0.2)

        try:
            process.terminate()
            process.wait(timeout=3)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass
        if not last_error:
            last_error = f"sing-box 代理链启动超时 port={port}: {_log_tail(log_handle)}"
        log_handle.close()
        config_path.unlink(missing_ok=True)

    raise RuntimeError(last_error or "无法启动 Roxy 本地代理链")


def should_chain_protocol_proxy(proxy_url: str) -> bool:
    """Return whether a protocol request needs 10808 -> remote SOCKS chaining."""
    value = str(proxy_url or "").strip()
    if not value or not bool(getattr(_cfg, "ROXY_PROXY_CHAIN_ENABLED", False)):
        return False
    try:
        parsed = urlsplit(normalize_proxy_url(value))
        if parsed.scheme not in {"socks5", "socks5h"}:
            return False
        host = str(parsed.hostname or "").lower()
        if host == "localhost":
            return False
        try:
            return not ipaddress.ip_address(host).is_loopback
        except ValueError:
            return True
    except ValueError:
        return False


@contextmanager
def protocol_proxy_route(proxy_url: str):
    """Yield the curl_cffi proxy while owning any temporary two-hop gateway."""
    selected = str(proxy_url or "").strip()
    chain = None
    try:
        if should_chain_protocol_proxy(selected):
            chain = start_roxy_proxy_chain(selected)
            yield chain.local_http_proxy_url, chain
        else:
            yield selected, None
    finally:
        if chain is not None:
            chain.close()
