# -*- coding: utf-8 -*-
from __future__ import annotations

import re
from typing import Optional

from util.tool_function.model_paths import model_path

# System prompt used for binary intent classification that must output 0/1.
from util.prompt.module1_intent_detection_prompt import prompt_system
from util.tool_function.extract_think_and_reply import _extract_think_and_reply
from util.tool_function.post_with_retry import (
    _post_with_retry,
    LLMCallError,
    format_llm_error,
)
from util.tool_function.vllm_manager import (
    ensure_model_main,  # Added: rely on the parameterized ensure_model_main helper
    DEFAULT_VLLM_BASE_URL,
    DEFAULT_VLLM_API_KEY,
    DEFAULT_VLLM_PORT,
    DEFAULT_LLM_TIMEOUT,
    DEFAULT_VLLM_RETRY_TRIES,
    DEFAULT_VLLM_RETRY_BASE_SLEEP,
)

MODEL_ID = "llm-model-main"

BOOT_CMD = (
    "python -m vllm.entrypoints.openai.api_server "
    f"--model {model_path(MODEL_ID)} "
    f"--served-model-name {MODEL_ID} "
    "--quantization bitsandbytes "
    "--max-model-len 32768 --enforce-eager"
)
LLM_DEFAULT_TEMPERATURE = 0.0

# Precompiled regex patterns: remove the first ``` code fence and extract the first standalone 0/1.
_RE_CODE_FENCE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\n(.*?)[\r\n]?```", re.DOTALL)
_RE_FIRST_BINARY = re.compile(r"(?<!\d)([01])(?!\d)")

def _strip_code_fences(text: str) -> str:
    """Remove the first ``` wrapper (language tag allowed); otherwise strip whitespace."""
    if not text:
        return ""
    t = text.strip()
    m = _RE_CODE_FENCE.search(t)
    return (m.group(1) if m else t).strip()

def _extract_binary_label(text: str) -> str:
    """
    Extract the first standalone 0/1 from the text. Remove code fences first
    and apply boundary-aware regex to avoid matching digits inside other numbers.
    Return an empty string when nothing is found.
    """
    t = _strip_code_fences(text)
    m = _RE_FIRST_BINARY.search(t)
    return m.group(1) if m else ""

def _ensure_main_server(base_url: str) -> None:
    """
    Ensure the server is ready right before making the request:
    - Spawn/switch vLLM when the endpoint is local and self-hosting is allowed.
    - Remote endpoints or disabled hosting only get a readiness check.
    """
    ensure_model_main(
        served_model_name=MODEL_ID,
        base_url=base_url.rstrip("/"),
        port=DEFAULT_VLLM_PORT,
        api_key=DEFAULT_VLLM_API_KEY,
        boot_cmd=BOOT_CMD,
    )

def call_llm_intent_detection(
    prompt_user: str,
    *,
    model_name: Optional[str] = None,
    base_url: Optional[str] = None,
    temperature: float = LLM_DEFAULT_TEMPERATURE,
    timeout: int = DEFAULT_LLM_TIMEOUT,
) -> str:
    """
    Trigger a single binary intent-detection request.

    Return contract:
      - "Yes" / "No": successfully parsed 1/0 and mapped accordingly.
      - "" (empty string): failed to parse a standalone 0/1.
      - Strings beginning with "LLM call failed after 3 attempts:" describe errors.

    Notes:
      - `model_name` / `base_url` override the defaults when provided.
        Priority order when omitted:
          1) Function arguments
          2) File-level defaults
    """
    if prompt_system is None:
        return format_llm_error("prompt_system not found")

    use_model = (model_name or MODEL_ID).strip()
    use_base = (base_url or DEFAULT_VLLM_BASE_URL).strip().rstrip("/")

    # Ensure the service is ready right before sending the request (spawn locally when allowed; remote endpoints are only checked).
    _ensure_main_server(use_base)

    url = f"{use_base}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if DEFAULT_VLLM_API_KEY:
        headers["Authorization"] = f"Bearer {DEFAULT_VLLM_API_KEY}"

    payload = {
        "model": use_model,
        "temperature": float(temperature),
        "messages": [
            {"role": "system", "content": prompt_system},
            {"role": "user", "content": (prompt_user or "").strip()},
        ],
    }

    try:
        r = _post_with_retry(
            url,
            headers,
            payload,
            tries=DEFAULT_VLLM_RETRY_TRIES,
            base_sleep=DEFAULT_VLLM_RETRY_BASE_SLEEP,
            timeout=timeout,
        )
    except LLMCallError as exc:
        return str(exc)
    except Exception as exc:
        return format_llm_error(f"{type(exc).__name__}: {exc}")

    if r.status_code != 200:
        return format_llm_error(f"HTTP {r.status_code}: {r.text[:2000]}")

    try:
        data = r.json()
    except Exception as e:
        return format_llm_error(f"response_json_parse_error: {e}: {r.text[:1000]}")

    choices = data.get("choices") or []
    if not choices:
        return ""

    msg = choices[0].get("message") or {}
    raw_content = msg.get("content") or ""

    # Extract the reply segment and parse 0/1 from it.
    _, reply = _extract_think_and_reply(raw_content)
    label = _extract_binary_label(reply)

    if label not in {"0", "1"}:
        return ""

    return "Yes" if label == "1" else "No"


__all__ = ["call_llm_intent_detection"]
