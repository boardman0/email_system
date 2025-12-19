# -*- coding: utf-8 -*-
from __future__ import annotations

import atexit
import os
import shlex
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

import requests
from util.tool_function.tempdirs import SHARED_TMP_DIR, create_persistent_temp_dir

# -------------------- Small utilities --------------------


def _init_runtime_dir() -> Path:
    try:
        SHARED_TMP_DIR.chmod(0o777)
    except Exception:
        pass
    run_dir = create_persistent_temp_dir(prefix="vllm-")
    try:
        run_dir.chmod(0o777)
    except Exception:
        pass
    return run_dir


_RUNTIME_DIR = _init_runtime_dir()


DEFAULT_VLLM_BASE_URL = "http://localhost:8000/v1"
DEFAULT_VLLM_PORT = 8000
DEFAULT_VLLM_INPUT_TOKEN_LIMIT = 30000
DEFAULT_VLLM_API_KEY = "sk-local"
DEFAULT_VLLM_HEALTH_TIMEOUT = 120
DEFAULT_LLM_TIMEOUT = 500
DEFAULT_VLLM_POLL_INTERVAL = 2.0
DEFAULT_VLLM_PID_FILE = str(_RUNTIME_DIR / "vllm.switch.pid")
DEFAULT_VLLM_LOG_FILE = str(_RUNTIME_DIR / "vllm.switch.log")
DEFAULT_VLLM_LOCK_FILE = str(_RUNTIME_DIR / "vllm.switch.lock")
DEFAULT_VLLM_MANAGE_LOCAL = True
DEFAULT_VLLM_KEEP_ON_EXIT = True
DEFAULT_VLLM_RETRY_TRIES = 3
DEFAULT_VLLM_RETRY_BASE_SLEEP = 0.8


def _normalize_endpoint(u: str) -> str:
    u = (u or "").rstrip("/")
    return u if u.endswith("/v1") else (u + "/v1")


def _is_local_endpoint(url: str) -> bool:
    try:
        host = urlparse(url).hostname or ""
        return host in {"127.0.0.1", "localhost"}
    except Exception:
        return False


def _headers_json(api_key: Optional[str]) -> Dict[str, str]:
    h = {"Content-Type": "application/json"}
    if api_key:
        h["Authorization"] = f"Bearer {api_key}"
    return h


def _list_models(base_url: str, api_key: Optional[str]) -> List[str]:
    try:
        r = requests.get(
            f"{_normalize_endpoint(base_url)}/models",
            headers=_headers_json(api_key),
            timeout=5.0,
        )
        if r.status_code != 200:
            return []
        j = r.json()
        out = []
        for m in j.get("data", []):
            mid = m.get("id") or m.get("name") or m.get("model")
            if mid:
                out.append(str(mid))
        return out
    except Exception:
        return []


def _is_ready(served_name: str, base_url: str, api_key: Optional[str]) -> bool:
    ids = _list_models(base_url, api_key)

    # Check /v1/models first (it may be empty).
    if ids:
        # Perform a case-sensitive exact match first (same as the original logic).
        if served_name in ids:
            return True
        # Then fall back to basename/case-insensitive matches to cover multiple formats.
        target_lower = (served_name or "").lower()
        full_lower = {str(m).lower() for m in ids}
        base_lower = {os.path.basename(str(m)).lower() for m in ids}
        if target_lower in full_lower or target_lower in base_lower:
            return True

    return False


def _tail_log(log_file: str, n_bytes: int = 8000) -> str:
    try:
        if not os.path.exists(log_file):
            return ""
        size = os.path.getsize(log_file)
        with open(log_file, "rb") as f:
            if size > n_bytes:
                f.seek(size - n_bytes)
            return f.read().decode("utf-8", errors="ignore")
    except Exception:
        return ""


def _append_port_if_needed(cmd: str, port: int) -> str:
    tokens = shlex.split(cmd)
    has_port = any(t == "--port" for t in tokens) or any(
        t.startswith("--port=") for t in tokens
    )
    return cmd if has_port else (cmd.strip() + f" --port {port}")


def _maybe_add_reasoning_flags(
    cmd: str, enable_reasoning: bool, reasoning_flags: str
) -> str:
    if not enable_reasoning:
        return cmd
    tokens = shlex.split(cmd)
    # Inspect tokens directly to avoid redundant string concatenation and false matches.
    if any(
        t.startswith("--reasoning-parser") or t.startswith("--enable-reasoning")
        for t in tokens
    ):
        return cmd
    return (cmd + f" --enable-reasoning {reasoning_flags}").rstrip()


# ---- Added: tiny printer helper with controllable verbosity --------------------------------
def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _mk_printer(verbose: int = 1, log: Optional[Callable[[str], None]] = None):
    """
    verbose: 0=silent (ERROR/WARN only), 1=INFO, 2=DEBUG.
    log: optional custom print function with signature log(str). Defaults to print().
    """

    def _default_print(s: str) -> None:
        print(s, flush=True)

    sink = log or _default_print
    level2min = {"ERROR": 0, "WARN": 0, "INFO": 1, "DEBUG": 2}

    def emit(level: str, msg: str) -> None:
        if verbose >= level2min.get(level, 1):
            sink(f"[{_now()}] {level} {msg}")

    return emit


def _start_process(
    boot_cmd: str, port: int, log_file: str, pid_file: str, printer=None
) -> bool:
    printer = printer or (lambda *a, **k: None)
    os.makedirs(os.path.dirname(log_file), exist_ok=True)
    try:
        cmd = _append_port_if_needed(boot_cmd, port)

        printer("INFO", f"Starting vLLM process with command: {cmd}")
        printer("DEBUG", f"Logging to: {log_file}; PID file: {pid_file}")
        logf = open(log_file, "ab", buffering=0)
        proc = subprocess.Popen(
            shlex.split(cmd),
            stdout=logf,
            stderr=logf,
            # Do not override env; inherit from the parent process.
            start_new_session=True,  # Run in its own process group to simplify killpg cleanup.
        )
        with open(pid_file, "w") as f:
            f.write(str(proc.pid))
        printer("INFO", f"vLLM started, PID={proc.pid}")
        return True
    except Exception:
        printer("ERROR", "Failed to start vLLM")
        return False


import re, socket

PORT_RE = lambda port: re.compile(rf"--port(?:=|\s){port}\b")


def _kill_vllm_on_port(port: int, pid_file: str, printer=None) -> None:
    printer = printer or (lambda *a, **k: None)
    port_re = PORT_RE(port)

    printer("INFO", f"Attempting to clean up any vLLM processes on port {port}...")

    # 1) Terminate the process group referenced by pid_file (when we spawned it).
    try:
        if os.path.exists(pid_file):
            with open(pid_file, "r") as f:
                pid = int(f.read().strip())
            try:
                pgid = os.getpgid(pid)
                os.killpg(pgid, signal.SIGTERM)
                time.sleep(2.0)
                # Safety net: escalate to SIGKILL if the process is still alive.
                os.killpg(pgid, signal.SIGKILL)
            except Exception as e:
                printer("DEBUG", f"killpg failed or had no effect: {e}")
    except Exception as e:
        printer("DEBUG", f"Error reading/processing PID file: {e}")

    # 2) Use psutil to find every process whose command line contains vllm and matches the port.
    try:
        import psutil  # type: ignore

        targets = set()
        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                cmd = " ".join(p.info.get("cmdline") or [])
                name = (p.info.get("name") or "").lower()
                if ("vllm" in name or "vllm" in cmd.lower()) and port_re.search(cmd):
                    targets.add(p.pid)
            except Exception:
                continue

        # Include every PID that currently listens on this port.
        try:
            for c in psutil.net_connections(kind="inet"):
                if c.laddr and c.laddr.port == port and c.pid:
                    targets.add(c.pid)
        except Exception:
            pass

        if targets:
            printer(
                "INFO",
                f"Found processes associated with port {port}: {sorted(targets)}; attempting to terminate their process groups...",
            )

        procs = []
        for pid in list(targets):
            try:
                procs.append(psutil.Process(pid))
            except Exception:
                pass

        # First try graceful termination: send TERM to child processes and groups.
        for pr in procs:
            try:
                for ch in pr.children(recursive=True):
                    ch.terminate()
                try:
                    pgid = os.getpgid(pr.pid)
                    os.killpg(pgid, signal.SIGTERM)
                except Exception:
                    pr.terminate()
            except Exception:
                pass

        gone, alive = psutil.wait_procs(procs, timeout=5)

        # Then do a hard kill for whatever is left.
        for pr in alive:
            try:
                for ch in pr.children(recursive=True):
                    ch.kill()
                try:
                    pgid = os.getpgid(pr.pid)
                    os.killpg(pgid, signal.SIGKILL)
                except Exception:
                    pr.kill()
            except Exception:
                pass
    except Exception as e:
        printer("DEBUG", f"Ignoring exception during psutil cleanup: {e}")

    # 3) Fallback: use pkill with a regex that matches "--port=" or "--port ".
    os.system(
        r"""pkill -f "vllm\.entrypoints\.openai\.api_server.*--port(=|[[:space:]])%d" >/dev/null 2>&1 || true"""
        % port
    )

    # 4) Wait for the port to be fully released (up to 10 seconds).
    deadline = time.time() + 10
    while time.time() < deadline:
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", port))
            s.close()
            break  # Bind succeeded → the port has been released.
        except OSError:
            time.sleep(0.3)

    printer(
        "INFO",
        f"Port {port} cleanup steps completed (having no remaining processes is expected).",
    )


class _SwitchLock:
    def __init__(self, lock_file: str):
        self.lock_file = lock_file
        self._acquired = False

    def __enter__(self):
        start = time.time()
        while time.time() - start < 60.0:
            try:
                fd = os.open(
                    self.lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644
                )
                os.write(fd, str(os.getpid()).encode("utf-8"))
                os.close(fd)
                self._acquired = True
                return True
            except FileExistsError:
                # Detect stale locks: remove the lock file if the holder PID no longer exists.
                try:
                    with open(self.lock_file, "r") as f:
                        holder = f.read().strip()
                    holder_pid = int(holder) if holder else None
                except Exception:
                    holder_pid = None

                stale = False
                if holder_pid is not None:
                    try:
                        try:
                            import psutil  # type: ignore

                            stale = not psutil.pid_exists(holder_pid)
                        except Exception:
                            # Fallback: os.kill(pid, 0) → ESRCH = missing, EPERM = exists but no permission.
                            try:
                                os.kill(holder_pid, 0)
                                stale = False
                            except ProcessLookupError:
                                stale = True
                            except PermissionError:
                                stale = False
                    except Exception:
                        pass

                if stale:
                    try:
                        os.unlink(self.lock_file)
                        continue  # Immediately retry acquiring the lock.
                    except Exception:
                        pass

                time.sleep(0.5)
            except Exception:
                # Log and keep trying instead of giving up.
                time.sleep(0.5)
        return False

    def __exit__(self, *a):
        if self._acquired:
            try:
                os.unlink(self.lock_file)
            except Exception:
                pass


# Track the instances spawned by this module so they can be cleaned up at exit if desired.
_owned_runs: List[Dict[str, Any]] = []


def ensure_model_main(
    *,
    served_model_name: str,
    base_url: str = DEFAULT_VLLM_BASE_URL,
    port: int = DEFAULT_VLLM_PORT,
    api_key: Optional[str] = DEFAULT_VLLM_API_KEY,
    boot_cmd: Optional[str] = None,
    health_timeout: int = DEFAULT_VLLM_HEALTH_TIMEOUT,
    poll_interval: float = DEFAULT_VLLM_POLL_INTERVAL,
    pid_file: str = DEFAULT_VLLM_PID_FILE,
    log_file: str = DEFAULT_VLLM_LOG_FILE,
    lock_file: str = DEFAULT_VLLM_LOCK_FILE,
    manage_local_server: bool = DEFAULT_VLLM_MANAGE_LOCAL,
    enable_reasoning: bool = False,
    reasoning_flags: str = "",
    keep_server_on_exit: bool = DEFAULT_VLLM_KEEP_ON_EXIT,
    # Additional parameters exposed to tweak verbosity/logging.
    verbose: int = 1,
    log: Optional[Callable[[str], None]] = None,
) -> None:
    """
    Ensure the OpenAI-compatible server at `base_url` is serving `served_model_name`.
    If it's a local endpoint and `manage_local_server=True`, start/switch the vLLM server
    using `boot_cmd` (port auto-appended if missing). Otherwise, only perform readiness check.

    All behaviors are parameter-driven; no module-level constants are required.
    """
    printer = _mk_printer(verbose=verbose, log=log)

    base_url = _normalize_endpoint(base_url)
    printer(
        "INFO",
        f"Checking model readiness: model='{served_model_name}', base_url='{base_url}'",
    )

    # Return early if the model is already ready.
    if _is_ready(served_model_name, base_url, api_key):
        printer("INFO", f"Ready ✅: {served_model_name} is serving at {base_url}")
        return

    # Remote endpoints or unmanaged setups: only check readiness without spawning anything.
    if not manage_local_server or not _is_local_endpoint(base_url):
        # Leave the decision to the caller instead of trying to start a server.
        printer(
            "WARN",
            "Not ready, and base_url is non-local or manage_local_server=False; skipping startup and leaving the next action to the caller.",
        )
        return

    if not boot_cmd or not boot_cmd.strip():
        printer("ERROR", "boot_cmd is missing; cannot manage a local vLLM server")
        raise RuntimeError("boot_cmd is required when managing a local vLLM server")

    boot_cmd = _maybe_add_reasoning_flags(
        boot_cmd.strip(), enable_reasoning, reasoning_flags
    )
    if enable_reasoning:
        printer("INFO", f"Enabling reasoning flags: {reasoning_flags or '(default)'}")

    deadline = time.time() + max(1, int(health_timeout))
    printer(
        "DEBUG", f"health_timeout={health_timeout}s, poll_interval={poll_interval}s"
    )

    # Explicitly check lock acquisition: bail out immediately when the lock cannot be acquired.
    with _SwitchLock(lock_file) as acquired:
        if not acquired:
            raise TimeoutError(
                f"Failed to acquire switch lock within 60s. "
                f"Lock file at {lock_file} may be stale; remove it and retry."
            )

        if _is_ready(served_model_name, base_url, api_key):
            printer(
                "INFO",
                f"Ready ✅ (double-check): {served_model_name} is serving at {base_url}",
            )
            return

        _kill_vllm_on_port(port, pid_file, printer=printer)

        ok = _start_process(boot_cmd, port, log_file, pid_file, printer=printer)
        if not ok:
            raise RuntimeError(
                f"Failed to spawn vLLM server. Log tail:\n{_tail_log(log_file)}"
            )

        # Health-check loop: keep polling until /v1/models lists the desired model.
        last_report = 0.0
        while time.time() < deadline:
            if _is_ready(served_model_name, base_url, api_key):
                # Record the run so it can be optionally cleaned up via atexit.
                _owned_runs.append(
                    {
                        "port": port,
                        "pid_file": pid_file,
                        "keep": keep_server_on_exit,
                    }
                )
                printer(
                    "INFO",
                    f"Ready ✅: {served_model_name} is serving at {base_url}",
                )
                return
            now = time.time()
            if now - last_report >= 2.0:
                remain = int(deadline - now)
                printer("INFO", f"Waiting for model to become ready (~{remain}s remaining)")
                last_report = now
            time.sleep(max(0.1, float(poll_interval)))

        current = _list_models(base_url, api_key)
        raise RuntimeError(
            "vLLM startup timed out.\n"
            f"/v1/models currently returns: {current}\n"
            f"Last log snippet:\n{_tail_log(log_file)}"
        )


def _cleanup_owned() -> None:
    for rec in _owned_runs:
        if rec.get("keep"):
            continue
        try:
            _kill_vllm_on_port(int(rec["port"]), str(rec["pid_file"]))
        except Exception:
            pass


atexit.register(_cleanup_owned)
