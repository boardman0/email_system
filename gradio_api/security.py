# -*- coding: utf-8 -*-
from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import secrets
from typing import Optional

from fastapi import Depends, Header, HTTPException, Response, status
from fastapi.security.utils import get_authorization_scheme_param

from .settings import Settings, get_settings

logger = logging.getLogger(__name__)


def _extract_basic_credentials(header: Optional[str]) -> Optional[tuple[str, str]]:
    if not header:
        return None
    scheme, param = get_authorization_scheme_param(header)
    if not scheme or scheme.lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(param).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None
    username, _, password = decoded.partition(":")
    return username, password


def verify_frontend_basic_auth(
    authorization_header: Optional[str],
    settings: Settings,
) -> bool:
    if not settings.frontend_basic_auth_enabled:
        return True

    if not settings.frontend_basic_auth_username or not settings.frontend_basic_auth_password_hash:
        logger.error("Frontend authentication is enabled but credentials are missing in settings.")
        return False

    credentials = _extract_basic_credentials(authorization_header)
    if not credentials:
        return False

    username, password = credentials
    if not username or not password:
        return False

    expected_user = settings.frontend_basic_auth_username
    algo, _, expected_digest = settings.frontend_basic_auth_password_hash.partition("$")
    if algo.lower() != "sha256" or not expected_digest:
        logger.error("Unsupported password hash format for frontend authentication.")
        return False

    provided_digest = hashlib.sha256(password.encode("utf-8")).hexdigest()
    return secrets.compare_digest(username, expected_user) and secrets.compare_digest(
        provided_digest,
        expected_digest,
    )


def build_basic_auth_challenge(settings: Settings, *, detail: str = "Authentication required.") -> Response:
    return Response(
        content=detail,
        status_code=status.HTTP_401_UNAUTHORIZED,
        headers={
            "WWW-Authenticate": f'Basic realm="{settings.frontend_basic_auth_realm}", charset="UTF-8"',
        },
        media_type="text/plain",
    )


async def require_api_key(
    x_api_key: Optional[str] = Header(default=None, convert_underscores=False, alias="X-API-Key"),
) -> str:
    settings = get_settings()
    api_keys = settings.api_keys

    if not api_keys:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key not configured. Add tokens to api.keys in project_settings.json.",
        )

    if "*" in api_keys:
        return x_api_key or ""

    if not x_api_key or x_api_key not in api_keys:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key.",
        )

    return x_api_key


__all__ = ["require_api_key", "verify_frontend_basic_auth", "build_basic_auth_challenge"]
