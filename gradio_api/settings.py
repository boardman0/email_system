# -*- coding: utf-8 -*-
from __future__ import annotations

import hashlib
import logging
import string
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterable, List, Optional, Sequence

from util.tool_function.project_config import get_project_config

logger = logging.getLogger(__name__)


def _ensure_list_of_str(values: Optional[Sequence[object]], *, default: Iterable[str]) -> List[str]:
    if not values:
        return [item for item in default]
    result: List[str] = []
    for item in values:
        if item is None:
            continue
        text = str(item).strip()
        if text:
            result.append(text)
    return result or [item for item in default]


def _parse_positive_int(value: object, *, default: int, field_name: str) -> int:
    if value is None:
        return default
    try:
        parsed = int(value)
        if parsed <= 0:
            raise ValueError("must be positive")
        return parsed
    except (TypeError, ValueError) as exc:
        logger.warning(
            "Invalid value for %s=%r (%s). Falling back to %s.",
            field_name,
            value,
            exc,
            default,
        )
        return default


def _parse_bool(value: object, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "t", "yes", "y", "on"}


def _normalize_sha256_hash(value: str | None) -> Optional[str]:
    if not value:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    if stripped.startswith("sha256$"):
        _, _, digest = stripped.partition("$")
    else:
        digest = stripped
    digest = digest.strip().lower()
    if len(digest) != 64 or any(ch not in string.hexdigits for ch in digest):
        logger.warning(
            "Invalid SHA256 hash for gradio.basic_auth.password_hash: %r. Expected 64 hex characters.",
            value,
        )
        return None
    return f"sha256${digest}"


@dataclass(frozen=True)
class Settings:
    api_keys: List[str]
    cors_origins: List[str]
    queue_concurrency: int
    queue_max_size: int
    queue_enabled: bool
    frontend_basic_auth_enabled: bool
    frontend_basic_auth_username: Optional[str]
    frontend_basic_auth_password_hash: Optional[str]
    frontend_basic_auth_realm: str


@lru_cache()
def get_settings() -> Settings:
    config = get_project_config()
    api_config = config.get("api", {}) if isinstance(config, dict) else {}
    if not isinstance(api_config, dict):
        raise RuntimeError("`api` section in project_settings.json must be an object.")

    gradio_config = config.get("gradio", {}) if isinstance(config, dict) else {}
    if not isinstance(gradio_config, dict):
        raise RuntimeError("`gradio` section in project_settings.json must be an object.")

    api_keys = _ensure_list_of_str(api_config.get("keys"), default=[])
    cors_origins = _ensure_list_of_str(api_config.get("cors_origins"), default=["*"])

    queue_config = gradio_config.get("queue", {})
    if not isinstance(queue_config, dict):
        queue_config = {}
    queue_concurrency = _parse_positive_int(
        queue_config.get("concurrency"),
        default=2,
        field_name="gradio.queue.concurrency",
    )
    queue_max_size = _parse_positive_int(
        queue_config.get("max_size"),
        default=128,
        field_name="gradio.queue.max_size",
    )
    queue_enabled = _parse_bool(queue_config.get("enabled"), default=True)

    basic_auth_config = gradio_config.get("basic_auth", {})
    if not isinstance(basic_auth_config, dict):
        basic_auth_config = {}

    frontend_basic_auth_enabled = _parse_bool(basic_auth_config.get("enabled"), default=True)
    frontend_basic_auth_realm = (
        basic_auth_config.get("realm", "Gradio Frontend") or "Gradio Frontend"
    )
    if not isinstance(frontend_basic_auth_realm, str):
        frontend_basic_auth_realm = "Gradio Frontend"
    frontend_basic_auth_realm = frontend_basic_auth_realm.strip() or "Gradio Frontend"

    frontend_basic_auth_username_raw = basic_auth_config.get("username")
    frontend_basic_auth_username = (
        str(frontend_basic_auth_username_raw).strip()
        if frontend_basic_auth_username_raw is not None
        else None
    )

    raw_frontend_password = basic_auth_config.get("password")
    configured_hash = None
    if raw_frontend_password:
        password_hash = hashlib.sha256(str(raw_frontend_password).encode("utf-8")).hexdigest()
        configured_hash = f"sha256${password_hash}"
    else:
        configured_hash = _normalize_sha256_hash(basic_auth_config.get("password_hash"))

    if frontend_basic_auth_enabled:
        if not frontend_basic_auth_username:
            raise RuntimeError(
                "Frontend authentication is enabled but gradio.basic_auth.username is missing in project_settings.json."
            )
        if not configured_hash:
            raise RuntimeError(
                "Frontend authentication is enabled but no password was provided. "
                "Populate gradio.basic_auth.password or gradio.basic_auth.password_hash in project_settings.json."
            )
    else:
        if not frontend_basic_auth_username or not configured_hash:
            logger.warning(
                "Frontend authentication disabled via gradio.basic_auth.enabled=false. "
                "Only disable this in strictly controlled environments."
            )

    if not api_keys:
        logger.warning(
            "api.keys is empty. All /api endpoints will reject requests until at least one key is configured."
        )

    return Settings(
        api_keys=api_keys,
        cors_origins=cors_origins,
        queue_concurrency=queue_concurrency,
        queue_max_size=queue_max_size,
        queue_enabled=queue_enabled,
        frontend_basic_auth_enabled=frontend_basic_auth_enabled,
        frontend_basic_auth_username=frontend_basic_auth_username,
        frontend_basic_auth_password_hash=configured_hash,
        frontend_basic_auth_realm=frontend_basic_auth_realm,
    )


__all__ = ["Settings", "get_settings"]
