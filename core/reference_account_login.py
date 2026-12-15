"""Run the shared 2FA worker's Web login without its account mutations."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading

from core.openai_auth import AccountUnusableError

logger = logging.getLogger(__name__)
_ROOT = Path(__file__).resolve().parents[1]
_LOGIN_SLOTS = threading.BoundedSemaphore(2)
_DEAD_CODES = {"account_deactivated", "account_deleted", "account_banned"}


def reference_root() -> Path:
    value = os.getenv("ACCOUNT_LOGIN_REFERENCE_ROOT", "").strip()
    if value and os.name != "nt" and re.match(r"^[A-Za-z]:[\\/]", value):
        value = f"/mnt/{value[0].lower()}/{value[3:].replace(chr(92), '/')}"
    root = Path(value).expanduser() if value else _ROOT.parent.parent / "sub9007" / "wuli29008"
    required = (
        "account-login-worker/flow.mjs",
        "account-login-worker/scripts/browser_worker.py",
        "third_party/gpt_auth_bridge/login-service/src/services/auth/flow/web-session.js",
    )
    if not all((root / name).is_file() for name in required):
        raise RuntimeError("LOGIN_REFERENCE_MISSING: configure ACCOUNT_LOGIN_REFERENCE_ROOT with both login directories")
    return root.resolve()


def _timeout_seconds() -> int:
    try:
        return max(30, min(600, int(os.getenv("ACCOUNT_LOGIN_TIMEOUT_SECONDS", "240"))))
    except ValueError:
        return 240


def _worker_environment() -> dict[str, str]:
    env = os.environ.copy()
    env.update(PYTHON=sys.executable, PYTHON_PATH=sys.executable, PYTHON3=sys.executable,
               PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8", BROWSER_REUSE_ENABLED="false")
    browser = os.getenv("ACCOUNT_LOGIN_CHROMIUM", "").strip()
    if browser:
        env["PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"] = browser
    # The selected route travels in stdin; inherited defaults must not change it.
    for key in ("APP_PROXY", "APP_HTTP_PROXY", "PROXY_URL", "PROXY_CHAIN_URL", "HTTP_PROXY", "HTTPS_PROXY",
                "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env.pop(key, None)
    return env


def _stop_worker(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.communicate(timeout=15)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            process.kill()
        process.communicate(timeout=5)


def login_with_reference_flow(
    proxy: str | None, email: str, password: str, totp_secret: str,
) -> tuple[dict, str | None]:
    root = reference_root()
    node = shutil.which(os.getenv("ACCOUNT_LOGIN_NODE", "").strip() or "node")
    if not node:
        raise RuntimeError("LOGIN_NODE_MISSING: Node.js 22.19+ is required")
    timeout = _timeout_seconds()
    payload = json.dumps({"email": email, "password": password, "totp": totp_secret,
                          "proxy_url": proxy or "", "timeout_ms": timeout * 1000})
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    with _LOGIN_SLOTS:
        process = subprocess.Popen(
            [node, str(_ROOT / "tools" / "reference-login.mjs"), str(root)],
            cwd=_ROOT, env=_worker_environment(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8", **options,
        )
        try:
            output, _ = process.communicate(payload, timeout=timeout + 20)
        except subprocess.TimeoutExpired:
            raise RuntimeError("LOGIN_TIMEOUT: shared Web login timed out") from None
        finally:
            payload = ""
            _stop_worker(process)
    try:
        reply = json.loads(output)
    except (ValueError, TypeError):
        raise RuntimeError("LOGIN_WORKER_FAILED: no valid login result") from None
    if not isinstance(reply, dict):
        raise RuntimeError("LOGIN_WORKER_FAILED: invalid login result")
    if reply.get("ok") is not True:
        code = str(reply.get("code") or "UPSTREAM_FAILED")
        if code in _DEAD_CODES:
            raise AccountUnusableError(code, error_code=code)
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code):
            code = "UPSTREAM_FAILED"
        details = reply.get("diagnostic") if isinstance(reply.get("diagnostic"), dict) else {}
        stage = str(details.get("stage") or "")
        suffix = f" stage={stage}" if re.fullmatch(r"[a-z_]{1,40}", stage) else ""
        status = details.get("http_status")
        if isinstance(status, int) and 400 <= status <= 599:
            suffix += f" HTTP {status}"
        stages = {"proxy_check", "web_csrf", "web_oauth", "password_alternative", "password", "totp",
                  "web_callback", "web_session", "web_login", "auth_steps", "email_verification"}
        steps = details.get("steps")
        if isinstance(steps, list):
            safe_steps = [f"{step['stage']}:{step['state']}" for step in steps[-24:]
                          if isinstance(step, dict) and isinstance(step.get("stage"), str)
                          and step["stage"] in stages and isinstance(step.get("state"), str)
                          and step["state"] in {"started", "succeeded", "failed", "skipped"}]
            if safe_steps:
                logger.warning("[login] stages: %s", " > ".join(safe_steps))
        mfa = details.get("mfa")
        if isinstance(mfa, dict):
            safe_mfa = {key: value for key, value in mfa.items()
                        if key in {"has_error", "has_continue", "nested_continue", "query_mentions_mfa", "is_mfa"}
                        and isinstance(value, bool)}
            if type(mfa.get("http_status")) is int and 100 <= mfa["http_status"] <= 599:
                safe_mfa["http_status"] = mfa["http_status"]
            for key, allowed in (
                ("page", {"missing", "other", "mfa_challenge", "totp", "external_url", "oauth_consent", "email_verification"}),
                ("path", {"missing", "other", "/log-in", "/log-in/password", "/authorize/resume",
                          "/api/accounts/authorize/resume", "/email-verification",
                          "/sign-in-with-chatgpt/consent", "/api/auth/callback/openai"}),
            ):
                if isinstance(mfa.get(key), str) and mfa[key] in allowed:
                    safe_mfa[key] = mfa[key]
            logger.warning("[login] MFA diagnostic: %s", json.dumps(safe_mfa, sort_keys=True))
        raise RuntimeError(f"{code}{suffix}")
    session = reply.get("session")
    if process.returncode != 0 or not isinstance(session, dict) or not isinstance(session.get("accessToken"), str) or not session["accessToken"]:
        raise RuntimeError("LOGIN_WORKER_FAILED: missing Web access token")
    user = session.get("user") if isinstance(session.get("user"), dict) else {}
    if str(user.get("email") or "").strip().lower() != email.strip().lower():
        raise RuntimeError("TOKEN_IDENTITY: Web session email mismatch")
    logger.info("[查活] 共享 2FA 登录流程完成，已取得 Web Session/AT")
    return session, proxy
