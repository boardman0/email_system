# -*- coding: utf-8 -*-
"""Utilities for reliably creating and cleaning up temporary directories."""

from __future__ import annotations

import atexit
import logging
import os
import shutil
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional, Set

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
SHARED_TMP_DIR = _PROJECT_ROOT / "tmp"
SHARED_TMP_DIR.mkdir(parents=True, exist_ok=True)
tempfile.tempdir = str(SHARED_TMP_DIR)

try:  # Best effort to make the shared directory writable.
    SHARED_TMP_DIR.chmod(0o700)
except OSError:
    pass

# Track persistent temp directories so we can tear them down on interpreter exit.
_PERSISTENT_DIRS: Set[Path] = set()


def _on_remove_error(func, path, exc_info) -> None:
    """Attempt to make the file writable before retrying removal."""
    try:
        os.chmod(path, stat.S_IWRITE)
    except OSError:
        pass
    try:
        func(path)
    except Exception:  # pragma: no cover - defensive cleanup
        logger.debug("Failed to remove temporary path %s during cleanup", path, exc_info=True)


def remove_dir(path: Path) -> None:
    """Recursively delete ``path`` if it exists."""
    if not path.exists():
        return
    try:
        shutil.rmtree(path, onerror=_on_remove_error)
    except FileNotFoundError:
        return
    except Exception:  # pragma: no cover - defensive cleanup
        logger.warning("Failed to remove temporary directory %s", path, exc_info=True)


@contextmanager
def temporary_directory(*, prefix: str = "tmp-", dir: Optional[Path | str] = None) -> Iterator[Path]:
    """Create a temporary directory that is torn down immediately after use."""

    parent = Path(dir) if dir else SHARED_TMP_DIR
    parent.mkdir(parents=True, exist_ok=True)
    tmp_path = Path(tempfile.mkdtemp(prefix=prefix, dir=str(parent)))
    try:
        yield tmp_path
    finally:
        remove_dir(tmp_path)


def create_persistent_temp_dir(*, prefix: str = "tmp-") -> Path:
    """Create a temp directory that will be removed automatically on interpreter exit."""

    tmp_path = Path(tempfile.mkdtemp(prefix=prefix, dir=str(SHARED_TMP_DIR)))
    _PERSISTENT_DIRS.add(tmp_path)
    return tmp_path


def _cleanup_registered_dirs() -> None:
    for path in list(_PERSISTENT_DIRS):
        remove_dir(path)
    _PERSISTENT_DIRS.clear()
    # Remove the shared temp root if it's now empty.
    try:
        SHARED_TMP_DIR.rmdir()
    except OSError:
        pass


atexit.register(_cleanup_registered_dirs)
