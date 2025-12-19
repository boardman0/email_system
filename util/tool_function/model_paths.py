# -*- coding: utf-8 -*-
"""Centralised filesystem path configuration."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

from util.tool_function.project_config import get_project_config

_DEFAULT_MODEL_BASE_PATH = "/root/autodl-tmp"


def _load_model_section() -> Dict[str, Any]:
    config = get_project_config()
    model_section = config.get("model", {}) if isinstance(config, dict) else {}
    if not isinstance(model_section, dict):
        raise RuntimeError("`model` section in project_settings.json must be an object.")
    return model_section


def _load_model_base_path() -> Path:
    section = _load_model_section()
    raw_path = section.get("base_path", _DEFAULT_MODEL_BASE_PATH)
    if not isinstance(raw_path, str) or not raw_path.strip():
        raw_path = _DEFAULT_MODEL_BASE_PATH
    return Path(raw_path).expanduser()


MODEL_BASE_PATH: Path = _load_model_base_path()


def model_path(*parts: str) -> Path:
    """Build a child path under the configured model base."""
    return MODEL_BASE_PATH.joinpath(*parts)


__all__ = ["MODEL_BASE_PATH", "model_path"]
