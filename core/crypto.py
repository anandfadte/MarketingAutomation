"""Symmetric Fernet encryption for stored customer credentials (F026)."""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken

from core.config import get_settings

ENC_PREFIX = "enc::"


def _get_fernet() -> Fernet:
    key = (get_settings().credentials_encryption_key or "").strip()
    if not key:
        raise RuntimeError(
            "CREDENTIALS_ENCRYPTION_KEY is not configured. Generate one with: "
            "python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
        )
    return Fernet(key.encode("utf-8"))


def is_encrypted(value: str | None) -> bool:
    """Return True if a stored value already has the Fernet ciphertext prefix."""
    return bool(value and value.startswith(ENC_PREFIX))


def encrypt_secret(plaintext: str | None) -> str:
    """Encrypt a non-empty secret using Fernet. Empty values remain empty."""
    if not plaintext:
        return ""
    if is_encrypted(plaintext):
        return plaintext
    token = _get_fernet().encrypt(plaintext.encode("utf-8")).decode("utf-8")
    return f"{ENC_PREFIX}{token}"


def decrypt_secret(ciphertext: str | None) -> str:
    """Decrypt a stored Fernet secret. Intended for use strictly inside build_customer_connectors()."""
    if not ciphertext:
        return ""
    if not is_encrypted(ciphertext):
        return ciphertext
    raw_token = ciphertext[len(ENC_PREFIX) :]
    try:
        return _get_fernet().decrypt(raw_token.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise RuntimeError("Failed to decrypt stored customer credential: invalid encryption key or corrupted token.") from exc
