# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict

logger = logging.getLogger(__name__)

CONFIG_FILENAME = "project_settings.json"
_PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _config_path() -> Path:
    return _PROJECT_ROOT / CONFIG_FILENAME


@lru_cache()
def get_project_config() -> Dict[str, Any]:
    path = _config_path()
    if not path.exists():
        raise FileNotFoundError(f"Configuration file not found: {path}")

    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"Failed to read configuration file {path}: {exc}") from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON syntax in configuration file {path}: {exc}") from exc

    if not isinstance(data, dict):
        raise RuntimeError(f"Configuration root must be a JSON object. Found: {type(data).__name__}")
    return data


def reload_project_config() -> Dict[str, Any]:
    get_project_config.cache_clear()
    return get_project_config()


__all__ = ["get_project_config", "reload_project_config"]
