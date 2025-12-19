# -*- coding: utf-8 -*-
# Language detector backend (local vLLM OpenAI-compatible + DeepSeek-R1-Distill-Qwen-14B)
# Goal: return EXACTLY ONE English word for the dominant language of the email+attachments.
# If unknown, return "Unknown". No extra text, no punctuation, no code fences.

from __future__ import annotations

import re
import json
from typing import Dict, Optional, Tuple, List

from util.tool_function.model_paths import model_path

# Always use the shared retry helper defined in this project.
from util.tool_function.post_with_retry import (
    _post_with_retry,
    LLMCallError,
)
from util.tool_function.extract_think_and_reply import _extract_think_and_reply
from util.tool_function.vllm_manager import (
    ensure_model_main,  # Added: use the parameterized ensure_model_main
    DEFAULT_VLLM_BASE_URL,
    DEFAULT_VLLM_API_KEY,
    DEFAULT_VLLM_PORT,
    DEFAULT_LLM_TIMEOUT,
    DEFAULT_VLLM_RETRY_TRIES,
    DEFAULT_VLLM_RETRY_BASE_SLEEP,
)

PROMPT_SYSTEM = (
    "You are a strict language detector. "
    "Given the email body and optional attachments, identify the dominant natural language. "
    "Respond with EXACTLY ONE English word (language name). "
    "No punctuation. No explanation. No code fences. Examples: English, Chinese, Japanese, Korean, Spanish.\n"
    "If the language cannot be determined, respond with: Unknown"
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

# ================= Precompiled regexes (follow the existing style) =================
_RE_CODE_FENCE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\n(.*?)[\r\n]?```", re.DOTALL)
_WORD_RE = re.compile(r"[A-Za-z]+")

# ================= Helper functions =================
def _strip_code_fences(text: str) -> str:
    """Remove the first ``` block (language tag allowed); otherwise strip whitespace."""
    if not text:
        return ""
    t = text.strip()
    m = _RE_CODE_FENCE.search(t)
    return (m.group(1) if m else t).strip()

def _first_language_word(text: str) -> str:
    """
    Extract the first ASCII word from the text and Title-Case it.
    Return 'Unknown' when no suitable word exists.
    """
    t = _strip_code_fences(text or "")
    m = _WORD_RE.search(t)
    if not m:
        return "Unknown"
    return m.group(0).title()

def _ensure_main_server(base_url: str) -> None:
    """
    Ensure the service is ready before sending the request:
    - Local endpoints with managed hosting spawn/switch vLLM when needed.
    - Remote endpoints or disabled hosting only run readiness checks.
    All spawn/locking/health-check details are handled inside ensure_model_main.
    """
    ensure_model_main(
        served_model_name=MODEL_ID,
        base_url=base_url.rstrip("/"),
        port=DEFAULT_VLLM_PORT,
        api_key=DEFAULT_VLLM_API_KEY,
        boot_cmd=BOOT_CMD,
    )

# ================= Main entry: return one English language name =================
def call_llm_language_detection(
    prompt_user: str,
    model_name: Optional[str] = None,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
    temperature: float = LLM_DEFAULT_TEMPERATURE,
    timeout: int = DEFAULT_LLM_TIMEOUT,
) -> str:
    """
    Return a single English word representing the language; fall back to 'Unknown'.
    - Output must not include extra text/punctuation/code fences.
    - model_name / base_url / api_key / temperature / timeout can override defaults.
      Precedence: function arguments > file-level defaults.
    """
    # Resolve configuration overrides.
    use_model = (model_name or MODEL_ID).strip()
    use_base = (base_url or DEFAULT_VLLM_BASE_URL).strip().rstrip("/")

    # Added: ensure the model is ready before issuing the request (when local hosting is allowed).
    _ensure_main_server(use_base)

    # Build the request payload.
    url = f"{use_base}/chat/completions"
    headers = {
        "Content-Type": "application/json",
    }
    if DEFAULT_VLLM_API_KEY:
        headers["Authorization"] = f"Bearer {DEFAULT_VLLM_API_KEY}"
    payload = {
        "model": use_model,
        "temperature": float(temperature),
        "messages": [
            {"role": "system", "content": PROMPT_SYSTEM},
            {"role": "user", "content": prompt_user},
        ],
    }

    # Perform the request with retry support.
    try:
        r = _post_with_retry(
            url,
            headers,
            payload,
            tries=DEFAULT_VLLM_RETRY_TRIES,
            base_sleep=DEFAULT_VLLM_RETRY_BASE_SLEEP,
            timeout=timeout,
        )
    except LLMCallError:
        raise
    except Exception as exc:
        raise LLMCallError(f"{type(exc).__name__}: {exc}") from exc
    if r.status_code != 200:
        raise LLMCallError(f"HTTP {r.status_code}: {r.text[:2000]}")

    # Parse the response body.
    try:
        data = r.json()
    except Exception as exc:
        raise LLMCallError(
            f"response_json_parse_error: {exc}: {r.text[:1000]}"
        ) from exc

    choices = data.get("choices") or []
    if not choices:
        raise LLMCallError("empty choices")

    msg = choices[0].get("message") or {}
    raw_content = msg.get("content") or ""

    # Extract the reply portion, then obtain the first English word.
    _, content = _extract_think_and_reply(raw_content)
    return _first_language_word(content)


__all__ = ["call_llm_language_detection"]
