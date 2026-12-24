"""Credential storage using the established Fernet implementation."""
import re

from cryptography.fernet import Fernet, InvalidToken

import config

PREFIX = "encrypted:v1:"


def credential_cipher() -> Fernet:
    key = config.CREDENTIAL_ENCRYPTION_KEY
    if not key:
        raise RuntimeError("Set CREDENTIAL_ENCRYPTION_KEY before starting the bot; keep this key backed up.")
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeError) as exc:
        raise RuntimeError("CREDENTIAL_ENCRYPTION_KEY is invalid.") from exc


def seal(value: str) -> str:
    if not value:
        return value
    if value.startswith(PREFIX):
        unseal(value)  # Validate the key before keeping existing encrypted data.
        return value
    return PREFIX + credential_cipher().encrypt(value.encode("utf-8")).decode("ascii")


def unseal(value: str) -> str:
    if not value or not value.startswith(PREFIX):
        return value or ""
    try:
        return credential_cipher().decrypt(value[len(PREFIX):].encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise RuntimeError("Cannot decrypt saved SIS credentials. Restore the original encryption key; no data was replaced.") from exc


def redact(text: str) -> str:
    """Remove configured secrets and session identifiers from diagnostic messages."""
    text = str(text)
    for name in ("BOT_TOKEN", "STUDENT_PASSWORD", "EMAIL_PASSWORD", "CREDENTIAL_ENCRYPTION_KEY", "DATABASE_URL"):
        value = getattr(config, name, "")
        if value:
            text = text.replace(value, "[redacted]")
    text = re.sub(r"\b\d{6,12}:[A-Za-z0-9_-]{25,}\b", "[bot-token]", text)
    return re.sub(r"(?i)(session=|p_instance=)[^\s&\"'<>]+", r"\1[redacted]", text)
