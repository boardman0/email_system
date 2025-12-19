# -*- coding: utf-8 -*-
import time
import requests
from typing import Dict, Optional

LLM_ERROR_PREFIX = "LLM call failed after 3 attempts: "


def format_llm_error(detail: str) -> str:
    """Return the shared error message used for LLM failures."""
    return f"{LLM_ERROR_PREFIX}{detail}"


class LLMCallError(RuntimeError):
    """Uniform exception raised after exhausting the maximum retries."""

    def __init__(self, detail: str):
        super().__init__(format_llm_error(detail))

def _post_with_retry(
    url: str,
    headers: Dict[str, str],
    payload: Dict,
    *,
    tries: int = 3,
    base_sleep: float = 0.8,
    timeout: int = 60,
) -> requests.Response:
    """
    Perform exponential-backoff retries only for 429/5xx responses; return other
    status codes as-is. Raise a unified exception when the retry budget is exhausted.
    """
    session = requests.Session()
    effective_tries = max(1, tries or 3)
    last_error: Optional[Exception] = None
    for attempt in range(effective_tries):
        try:
            r = session.post(url, headers=headers, json=payload, timeout=timeout)
            # Retry only for 429/5xx responses.
            if r.status_code == 429 or 500 <= r.status_code < 600:
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
            return r
        except Exception as e:
            last_error = e
            if attempt == effective_tries - 1:
                detail = f"{type(e).__name__}: {e}"
                raise LLMCallError(detail) from e
            time.sleep(base_sleep * (2 ** attempt))
    # Should be unreachable: the loop either returned or raised already.
    if last_error is not None:
        raise LLMCallError(f"{type(last_error).__name__}: {last_error}") from last_error
    raise LLMCallError("unknown_error")
