from __future__ import annotations

import base64
import re
from dataclasses import dataclass, replace

import pyotp


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@dataclass(frozen=True)
class ImportedAccountRecord:
    line_no: int
    email: str
    openai_password: str
    totp_secret: str

    def with_password(self, password: str) -> "ImportedAccountRecord":
        return replace(self, openai_password=password)


def normalize_totp_secret(value: str) -> str:
    secret = "".join(str(value or "").split()).upper()
    if not secret:
        raise ValueError("2FA 密钥为空")
    padded = secret + "=" * ((8 - len(secret) % 8) % 8)
    try:
        base64.b32decode(padded, casefold=True)
        code = pyotp.TOTP(secret).now()
    except Exception as exc:
        raise ValueError("2FA 密钥不是有效的 Base32 TOTP Secret") from exc
    if len(code) != 6 or not code.isdigit():
        raise ValueError("2FA 密钥无法生成六位验证码")
    return secret


def parse_imported_account_text(
    text: str,
) -> tuple[list[ImportedAccountRecord], list[dict]]:
    records: list[ImportedAccountRecord] = []
    errors: list[dict] = []
    for line_no, raw in enumerate(str(text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            if line.count("----") < 2:
                raise ValueError("格式必须为 邮箱----OpenAI密码----TOTP密钥")
            email, remainder = line.split("----", 1)
            password, raw_totp = remainder.rsplit("----", 1)
            email = email.strip().lower()
            password = password.strip()
            if not _EMAIL_RE.fullmatch(email):
                raise ValueError("邮箱格式无效")
            if not password:
                raise ValueError("OpenAI 密码为空")
            records.append(
                ImportedAccountRecord(
                    line_no=line_no,
                    email=email,
                    openai_password=password,
                    totp_secret=normalize_totp_secret(raw_totp),
                )
            )
        except (TypeError, ValueError) as exc:
            errors.append({"line": line_no, "reason": str(exc)})
    return records, errors
