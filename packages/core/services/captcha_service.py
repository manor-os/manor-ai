"""Simple captcha verification service.

Supports multiple providers:
- hCaptcha (default)
- reCAPTCHA v2/v3
- Turnstile (Cloudflare)
"""
from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

CAPTCHA_ENABLED = os.getenv("CAPTCHA_ENABLED", "false").lower() == "true"
CAPTCHA_PROVIDER = os.getenv("CAPTCHA_PROVIDER", "hcaptcha")  # hcaptcha, recaptcha, turnstile
CAPTCHA_SECRET = os.getenv("CAPTCHA_SECRET_KEY", "")

_VERIFY_URLS = {
    "hcaptcha": "https://hcaptcha.com/siteverify",
    "recaptcha": "https://www.google.com/recaptcha/api/siteverify",
    "turnstile": "https://challenges.cloudflare.com/turnstile/v0/siteverify",
}


async def verify_captcha(token: str, remote_ip: str | None = None) -> bool:
    """Verify a captcha token. True only when the provider confirms it.

    Returns True without a check only when captcha is disabled. Once enabled
    it fails closed: a missing secret, an unknown provider, a provider error
    or an unreadable answer all reject the request.
    """
    if not CAPTCHA_ENABLED:
        return True
    if not CAPTCHA_SECRET:
        logger.error("CAPTCHA_ENABLED is set but CAPTCHA_SECRET_KEY is empty; rejecting")
        return False

    url = _VERIFY_URLS.get(CAPTCHA_PROVIDER)
    if not url:
        logger.error("Unknown captcha provider %r; rejecting", CAPTCHA_PROVIDER)
        return False
    if not token:
        return False

    data = {"secret": CAPTCHA_SECRET, "response": token}
    if remote_ip:
        data["remoteip"] = remote_ip

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(url, data=data)
        if resp.status_code != 200:
            logger.error("Captcha provider answered HTTP %s; rejecting", resp.status_code)
            return False
        result = resp.json()
    except Exception as exc:
        logger.error("Captcha verification failed (%s); rejecting", type(exc).__name__)
        return False
    return isinstance(result, dict) and result.get("success") is True
