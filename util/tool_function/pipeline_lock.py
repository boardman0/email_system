# -*- coding: utf-8 -*-
"""Global execution lock to serialize module pipelines."""

from __future__ import annotations

from contextlib import contextmanager
from functools import wraps
from threading import Lock
from typing import Any, Callable, TypeVar, cast

_PIPELINE_LOCK = Lock()


@contextmanager
def pipeline_lock() -> None:
    """Context manager guarding the shared pipeline lock."""
    _PIPELINE_LOCK.acquire()
    try:
        yield
    finally:
        _PIPELINE_LOCK.release()


F = TypeVar("F", bound=Callable[..., Any])


def pipeline_locked(func: F) -> F:
    """Decorator to ensure the wrapped callable runs with the global lock held."""

    @wraps(func)
    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        with pipeline_lock():
            return func(*args, **kwargs)

    return cast(F, _wrapped)


__all__ = ["pipeline_lock", "pipeline_locked"]
