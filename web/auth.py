"""Panel oturum doğrulama (imzalı HttpOnly çerez) ve harici cron güvenlik yardımcıları."""

from __future__ import annotations

import hashlib
import hmac
import os
import time

from fastapi import Request

SESSION_COOKIE_NAME = "nba_council_session"
SESSION_MAX_AGE_SECONDS = 30 * 24 * 60 * 60  # 30 gün


def get_panel_password() -> str:
    return os.getenv("PANEL_PASSWORD", "").strip()


def is_auth_enabled() -> bool:
    return bool(get_panel_password())


def _signing_key(password: str) -> bytes:
    return hashlib.sha256(f"nba-council-session-v1:{password}".encode("utf-8")).digest()


def create_session_token(password: str, ttl_seconds: int = SESSION_MAX_AGE_SECONDS) -> str:
    exp = int(time.time()) + int(ttl_seconds)
    payload = f"auth:{exp}".encode("utf-8")
    sig = hmac.new(_signing_key(password), payload, hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def verify_session_token(token: str | None, password: str) -> bool:
    if not token or not password or "." not in token:
        return False
    exp_str, sig = token.split(".", 1)
    try:
        exp = int(exp_str)
    except ValueError:
        return False
    if exp <= int(time.time()):
        return False
    expected_sig = hmac.new(_signing_key(password), f"auth:{exp}".encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected_sig)


def verify_password(submitted: str, expected: str) -> bool:
    return bool(expected) and hmac.compare_digest(submitted.strip(), expected)


def is_https_request(request: Request) -> bool:
    forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or forwarded_proto == "https"


def verify_cron_secret(provided: str | None) -> bool:
    expected = os.getenv("CRON_SECRET", "").strip()
    if not expected:
        return False
    return hmac.compare_digest((provided or "").strip(), expected)
