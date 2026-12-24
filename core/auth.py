"""Shared agency authentication using PBKDF2 password hashing and HMAC-signed session tokens (F027)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

from core.config import get_settings

SESSION_COOKIE_NAME = "leap_session"
PBKDF2_PREFIX = "pbkdf2_sha256"

# Every session token names who it is for, so a client-portal token can never open agency routes.
AGENCY_AUDIENCE = "agency"
PORTAL_AUDIENCE = "portal"


def hash_password(password: str, *, iterations: int = 200_000) -> str:
    """Hash a plaintext password using PBKDF2-HMAC-SHA256 with a random salt."""
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations).hex()
    return f"{PBKDF2_PREFIX}${iterations}${salt}${dk}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored PBKDF2-HMAC-SHA256 hash."""
    if not password or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 4 or parts[0] != PBKDF2_PREFIX:
        return False
    try:
        iterations = int(parts[1])
    except ValueError:
        return False
    salt = parts[2]
    expected_hex = parts[3]
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations).hex()
    return hmac.compare_digest(dk, expected_hex)


def verify_agency_credentials(username: str, password: str) -> bool:
    """Validate username and password against configured agency credentials in .env."""
    settings = get_settings()
    if not settings.agency_username or not hmac.compare_digest(username.strip(), settings.agency_username):
        return False
    if settings.agency_password_hash:
        return verify_password(password, settings.agency_password_hash)
    if settings.agency_password:
        return hmac.compare_digest(password, settings.agency_password)
    return False


def _signing_key() -> bytes:
    settings = get_settings()
    key = (settings.auth_secret_key or "").strip()
    if not key:
        raise RuntimeError("AUTH_SECRET_KEY must be set in .env when AUTH_ENABLED=true.")
    return key.encode("utf-8")


def create_session_token(username: str, *, ttl_hours: int | None = None, audience: str = AGENCY_AUDIENCE) -> str:
    """Create a URL-safe HMAC-SHA256 signed session token."""
    settings = get_settings()
    ttl = ttl_hours if ttl_hours is not None else settings.auth_session_ttl_hours
    now = int(time.time())
    payload = {
        "sub": username,
        "aud": audience,
        "iat": now,
        "exp": now + max(1, ttl) * 3600,
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64_payload = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
    sig = hmac.new(_signing_key(), b64_payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64_payload}.{sig}"


def verify_session_token(token: str | None, *, audience: str = AGENCY_AUDIENCE) -> dict[str, Any] | None:
    """Validate signature, expiry and audience of a session token; return payload dict or None."""
    if not token or "." not in token:
        return None
    try:
        b64_payload, sig = token.split(".", 1)
        expected_sig = hmac.new(_signing_key(), b64_payload.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        padded = b64_payload + "=" * (-len(b64_payload) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        if payload.get("aud") != audience:
            return None
        return payload
    except Exception:
        return None
