# -*- coding: utf-8 -*-

from __future__ import annotations

import os
import re
import io
import json
from dataclasses import dataclass
from typing import List, Dict, Tuple, Optional, Iterable, Any

from util.tool_function.model_paths import model_path
from util.tool_function.pipeline_lock import pipeline_locked

# === Keep original PDF parsing module & import path unchanged ===
# from util.attachment.attachment import files_to_text
from util.attachment.attachment import files_to_text

# External helpers (align with Module 1 style)
from util.tool_function.post_with_retry import (
    _post_with_retry,
    LLMCallError,
    LLM_ERROR_PREFIX,
    format_llm_error,
)
from util.tool_function.extract_think_and_reply import _extract_think_and_reply  

# Optional external prompt (fallback to built-in English template if missing)
from util.prompt.module2_prompt import prompt_system

# === NEW: ensure vLLM main server like module3 ===
from util.tool_function.vllm_manager import (
    ensure_model_main,
    DEFAULT_VLLM_BASE_URL,
    DEFAULT_VLLM_API_KEY,
    DEFAULT_VLLM_PORT,
    DEFAULT_VLLM_INPUT_TOKEN_LIMIT,
    DEFAULT_LLM_TIMEOUT,
    DEFAULT_VLLM_RETRY_TRIES,
    DEFAULT_VLLM_RETRY_BASE_SLEEP,
)

LLM_DEFAULT_TEMPERATURE = 0.5
MODEL_ID = "llm-model-main"
PAGE_TRIM_STEP = 2


# Debug toggle (no env): set to True to enable debug prints
OCR_AUDIT_DEBUG = True
BOOT_CMD = (
    "python -m vllm.entrypoints.openai.api_server "
    f"--model {model_path(MODEL_ID)} "
    f"--served-model-name {MODEL_ID} "
    "--quantization bitsandbytes "
    "--max-model-len 32768 --enforce-eager"
)


def _pr(*args):
    if OCR_AUDIT_DEBUG:
        print("[AUDIT DEBUG]", *args)


def _is_llm_error(text: Optional[str]) -> bool:
    return isinstance(text, str) and text.startswith(LLM_ERROR_PREFIX)


# ===================== Regex & helpers =====================
_RE_CODE_FENCE = re.compile(
    r"^\s*```[a-zA-Z0-9_\-]*\s*\n(.*?)(?:\n)?```(?:\s*)$", re.DOTALL
)
_PAGE_SPLIT_RE = re.compile(r"\f+")  # explicit page breaks
_FALLBACK_PAGE_RE = re.compile(
    r"(?:^|\n)\s*Page\s+\d+(?:\s*/\s*\d+)?\s*(?:\n|$)", re.IGNORECASE
)
_LEADING_PAGE_HDR_RE = re.compile(r"^\s*Page\s+\d+(?:\s*/\s*\d+)?\s*\n", re.IGNORECASE)
_COALESCED_PAGE_SPLIT_RE = re.compile(
    r"(?=^Page\s+\d+:\n\[File:\s*[^\n]+\]\n)", re.MULTILINE
)

_CJK_RANGES = [
    (0x4E00, 0x9FFF),  # CJK Unified Ideographs
    (0x3400, 0x4DBF),  # CJK Extension A
    (0x3040, 0x30FF),  # Hiragana + Katakana
    (0xAC00, 0xD7AF),  # Hangul Syllables
    (0x1100, 0x11FF),  # Hangul Jamo
]


def _is_cjk_char(ch: str) -> bool:
    o = ord(ch)
    for lo, hi in _CJK_RANGES:
        if lo <= o <= hi:
            return True
    return False


def _rough_token_count(text: str) -> int:
    if not text:
        return 0
    cjk = 0
    for ch in text:
        if _is_cjk_char(ch):
            cjk += 1
    non = max(0, len(text) - cjk)
    return cjk + (non // 4)


def _split_coalesced_into_pages(coalesced: str) -> List[str]:
    if not coalesced.strip():
        return []
    return [p for p in _COALESCED_PAGE_SPLIT_RE.split(coalesced) if p.strip()]


def _build_prompt_within_limit(
    prompt_template: str, ocr_pages: List[str], ctx_limit: int
) -> Tuple[str, Optional[int], bool]:
    placeholder = "{{OCR_TEXT}}"
    t = prompt_template
    if placeholder not in t:
        t = t + ("\n\n" + placeholder if not t.endswith(placeholder) else "")
    before, after = t.split(placeholder, 1)

    used_pages: List[str] = []
    last_ok = before + after  # zero pages fits
    for pg in ocr_pages:
        candidate = before + "".join(used_pages + [pg]) + after
        if _rough_token_count(candidate) <= ctx_limit:
            used_pages.append(pg)
            last_ok = candidate
        else:
            break

    processed_up_to: Optional[int] = None
    truncated = len(used_pages) < len(ocr_pages)
    if used_pages:
        m = re.search(r"^Page\s+(\d+):", used_pages[-1], re.MULTILINE)
        if m:
            try:
                processed_up_to = int(m.group(1))
            except Exception:
                processed_up_to = None

    return last_ok, processed_up_to, truncated


def _is_context_length_error(err: str) -> bool:
    if not err:
        return False
    s = err.lower()
    keywords = [
        "context length",
        "maximum context length",
        "max context length",
        "context window",
        "maximum context window",
        "too many tokens",
        "token limit",
        "exceeds the context",
        "over the context",
        "input tokens +",
        "reduce the length",
        "this model's maximum context length is",
        "context_length_exceeded",
    ]
    if any(k in s for k in keywords):
        return True
    if s.startswith("http 413"):  # payload too large
        return True
    return False


def _strip_code_fences(text: str) -> str:
    if not text:
        return ""
    t = text.strip()
    m = _RE_CODE_FENCE.search(t)
    return (m.group(1) if m else t).strip()


def _has_unclosed_code_block(s: str) -> bool:
    if not s:
        return False
    return s.count("```") % 2 == 1


def _looks_truncated_tail(s: str) -> bool:
    if not s:
        return False
    s2 = s.strip()
    return s2.endswith("...") or s2.endswith("…") or s2.endswith("```")


def _is_model_output_truncated(
    finish_reason: Optional[str], usage: Optional[Dict[str, Any]], content: str
) -> bool:
    if (finish_reason or "").lower() == "length":
        return True
    if _has_unclosed_code_block(content) or _looks_truncated_tail(content):
        return True
    return False


def _is_prompt_silently_truncated(
    rough_prompt_tokens: int, usage: Optional[Dict[str, Any]], ctx_limit: int
) -> bool:
    """
    Heuristic for detecting "silent input truncation":
    - usage.prompt_tokens is present;
    - and usage.prompt_tokens is significantly smaller than rough estimate (< 70%);
    - and the rough estimate is near/over ctx_limit (e.g., ≥ 0.9 * ctx_limit).
    """
    try:
        if not usage or "prompt_tokens" not in usage:
            return False
        pt = int(usage["prompt_tokens"])
        if rough_prompt_tokens <= 0:
            return False
        ratio = pt / float(max(1, rough_prompt_tokens))
        near_limit = rough_prompt_tokens >= int(0.9 * ctx_limit)
        return (ratio < 0.7) and near_limit
    except Exception:
        return False


@dataclass(frozen=True)
class LLMConfig:
    base_url: str
    model_name: str
    api_key: Optional[str]


def _resolve_config(
    model_name: Optional[str] = None,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
) -> LLMConfig:
    use_model = (model_name or MODEL_ID).strip()
    return LLMConfig(
        base_url=DEFAULT_VLLM_BASE_URL,
        model_name=use_model,
        api_key=DEFAULT_VLLM_API_KEY,
    )


def _split_into_pages(content: str) -> List[str]:
    if not content:
        return []
    parts = [p for p in _PAGE_SPLIT_RE.split(content) if p.strip()]
    if len(parts) <= 1:
        parts = [p for p in _FALLBACK_PAGE_RE.split(content) if p.strip()] or [content]
    cleaned_parts = [_LEADING_PAGE_HDR_RE.sub("", p, count=1).strip() for p in parts]
    return [p for p in cleaned_parts if p]


def _coalesce_ocr_text(
    attachments_map: Dict[str, str],
    *,
    max_chars: Optional[int] = None,  # kept for compat; not used
) -> Tuple[str, List[Tuple[int, str, int]]]:
    """
    No truncation at pre-merge stage. Only record per-page char counts.
    Returns:
      merged_text
      page_meta: List[(page_no, filename, page_body_char_count)]
    """
    if not attachments_map:
        return "", []
    items = list(attachments_map.items())

    buf = io.StringIO()
    page_meta: List[Tuple[int, str, int]] = []
    page_no = 1

    for fname, content in items:
        text = (content or "").strip()
        if not text:
            continue
        for part in _split_into_pages(text):
            body = f"{part}\n"
            header = f"Page {page_no}:\n[File: {fname}]\n"
            buf.write(header)
            buf.write(body)
            page_meta.append((page_no, fname, len(part)))
            page_no += 1

    merged = buf.getvalue().strip()
    return merged, page_meta


def _ensure_reply_only(text: str) -> str:
    try:
        think, reply = _extract_think_and_reply(text)
        used = reply or text
    except Exception:
        used = text
    return _strip_code_fences(used)


def _page_steps_desc(start: int, step: int = PAGE_TRIM_STEP) -> List[int]:
    if start <= 1:
        return [1]
    seq = list(range(start, 0, -step))
    if seq[-1] != 1:
        seq.append(1)
    return seq


def _prepend_trunc_note(
    md: str, reason_text: str, page_inclusive: Optional[int]
) -> str:
    """
    Prepend a user-facing Markdown note before the model output, indicating truncation reason
    and up-to-which-page the content was processed.
    If page_inclusive is None, show a generic warning without a specific page number.
    """
    if not page_inclusive:
        return (
            f"> **Note:** Due to {reason_text}, this result may be incomplete (unable to precisely locate the affected page).\n\n"
            + (md or "")
        )
    return (
        f"> **Note:** Due to {reason_text}, this run only processed up to **Page {page_inclusive} (inclusive)**. Subsequent pages were not audited.\n\n"
        + (md or "")
    )


# ---------- low-level request with meta & debug dumps ----------
def _ensure_main_server() -> None:
    """Ensure local vLLM server is up (behavior aligned with module3, no env)."""
    ensure_model_main(
        served_model_name=MODEL_ID,
        base_url=DEFAULT_VLLM_BASE_URL,  # already normalized to .../v1
        port=DEFAULT_VLLM_PORT,
        api_key=DEFAULT_VLLM_API_KEY,
        boot_cmd=BOOT_CMD,
    )


def _request_chat_with_meta(
    messages: List[Dict[str, str]],
    *,
    config: LLMConfig,
    temperature: float = LLM_DEFAULT_TEMPERATURE,
    timeout: int = DEFAULT_LLM_TIMEOUT,
) -> Tuple[
    Optional[str],
    Optional[str],
    Optional[str],
    Optional[Dict[str, Any]],
    Optional[Dict[str, Any]],
]:
    """
    Returns (content, error_string, finish_reason, usage_dict, raw_json)
    Also prints the FULL raw response dict for every model call (success or error).
    """
    # NEW: ensure local vLLM server is ready (align with module3)
    _ensure_main_server()

    url = f"{config.base_url}/chat/completions"  # base_url already normalized to .../v1
    headers = {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": config.model_name,
        "temperature": float(temperature),
        "messages": messages,
    }
    _pr("LLM POST", {"url": url, "model": config.model_name, "temp": temperature})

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
        err = str(exc)
        print(
            json.dumps(
                {
                    "llm_call": "chat.completions",
                    "status": "request_exception",
                    "exception_type": type(exc).__name__,
                    "exception": str(exc),
                },
                ensure_ascii=False,
            )
        )
        _pr("LLM ERROR (request)", err)
        return None, err, None, None, None
    except Exception as e:
        err = format_llm_error(f"{type(e).__name__}: {e}")
        print(
            json.dumps(
                {
                    "llm_call": "chat.completions",
                    "status": "request_exception",
                    "exception_type": type(e).__name__,
                    "exception": str(e),
                },
                ensure_ascii=False,
            )
        )
        _pr("LLM ERROR (request)", err)
        return None, err, None, None, None

    if r.status_code != 200:
        print(
            json.dumps(
                {
                    "llm_call": "chat.completions",
                    "status": "http_error",
                    "http_status": r.status_code,
                    "body": r.text,
                },
                ensure_ascii=False,
            )
        )
        err = format_llm_error(f"HTTP {r.status_code}: {r.text[:2000]}")
        _pr("LLM ERROR (status)", err)
        return None, err, None, None, None

    try:
        data = r.json()
    except Exception as e:
        print(
            json.dumps(
                {
                    "llm_call": "chat.completions",
                    "status": "response_json_parse_error",
                    "error": str(e),
                    "raw_text": r.text[:2000],
                },
                ensure_ascii=False,
            )
        )
        err = format_llm_error(f"response_json_parse_error: {e}: {r.text[:1000]}")
        _pr("LLM ERROR (json)", err)
        return None, err, None, None, None

    try:
        print(
            json.dumps(
                {"llm_call": "chat.completions", "status": "ok", "response": data},
                ensure_ascii=False,
            )
        )
    except Exception:
        print(
            str(
                {
                    "llm_call": "chat.completions",
                    "status": "ok_fallback",
                    "response": data,
                }
            )
        )

    choices = data.get("choices") or []
    choice0 = choices[0] if choices else {}
    msg = choice0.get("message") or {}
    content = (msg.get("content") or "").strip()
    finish_reason = choice0.get("finish_reason") or choice0.get("stop_reason")

    print("finish_reason received:", finish_reason)  # debug output
    print("choice0 received:", choice0)  # debug output

    usage = data.get("usage")

    content = _ensure_reply_only(content)
    if not content:
        _pr("LLM content empty after ensure_reply_only")
        return (
            None,
            format_llm_error("empty content"),
            finish_reason,
            usage,
            data,
        )

    _pr("LLM META", {"finish_reason": finish_reason, "usage": usage})
    return content, None, finish_reason, usage, data


def call_llm_markdown_with_meta(
    final_prompt: str,
    *,
    model_name: Optional[str] = None,
    temperature: float = LLM_DEFAULT_TEMPERATURE,
    timeout: int = DEFAULT_LLM_TIMEOUT,
) -> Tuple[
    str,
    Optional[str],
    Optional[Dict[str, Any]],
    Optional[str],
    Optional[Dict[str, Any]],
]:
    """
    Returns (markdown, finish_reason, usage, error_string_if_any, raw_json)
    """
    config = _resolve_config(model_name)
    content, err, finish_reason, usage, raw = _request_chat_with_meta(
        [{"role": "user", "content": final_prompt}],
        config=config,
        temperature=temperature,
        timeout=timeout,
    )
    if err is None and content is not None:
        return content, finish_reason, usage, None, raw
    return (err or ""), finish_reason, usage, (err or "unknown_error"), raw


def call_llm_markdown(
    final_prompt: str,
    *,
    model_name: Optional[str] = None,
    temperature: float = LLM_DEFAULT_TEMPERATURE,
    timeout: int = DEFAULT_LLM_TIMEOUT,
) -> str:
    md, _, _, err, _ = call_llm_markdown_with_meta(
        final_prompt,
        model_name=model_name,
        temperature=temperature,
        timeout=timeout,
    )
    if err is None:
        return md
    return md


# ===================== Main pipeline =====================
@pipeline_locked
def run_pipeline(
    files,
    *,
    model_name: Optional[str] = None,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
    max_chars: Optional[int] = None,  # compat; unused
    timeout: int = DEFAULT_LLM_TIMEOUT,
    temperature: float = LLM_DEFAULT_TEMPERATURE,
) -> Tuple[str, str, str]:
    """
    Full pipeline with:
    - No pre-merge truncation; record per-page char counts.
    - Input over-limit path → page-trim by 2 pages each step.
    - Output truncation path → page-trim by 2 pages each step.
    - Heuristic for silent prompt truncation using usage.prompt_tokens vs rough estimate.
    """
    if not files:
        return "# Please upload at least one file (PDF/images/CSV/Excel/TXT).", "", ""

    attachments_map = files_to_text(files)  # Dict[str, str]
    raw_ocr_text, page_meta = _coalesce_ocr_text(attachments_map, max_chars=max_chars)
    if not raw_ocr_text.strip():
        return "# Unable to extract text from attachments.", "", ""

    cleaned_ocr_text = raw_ocr_text

    # Use the prompt template as-is (no date injection)
    template = prompt_system
    prompt_template = template
    placeholder = "{{OCR_TEXT}}"
    if placeholder not in prompt_template:
        prompt_template = prompt_template + (
            "\n\n" + placeholder if not prompt_template.endswith(placeholder) else ""
        )
    before, after = prompt_template.split(placeholder, 1)

    final_prompt_full = before + cleaned_ocr_text + after
    rough_prompt_tokens = _rough_token_count(final_prompt_full)
    ctx_limit = DEFAULT_VLLM_INPUT_TOKEN_LIMIT
    _pr(
        "PROMPT TOKENS (rough)",
        {"rough_prompt_tokens": rough_prompt_tokens, "ctx_limit": ctx_limit},
    )

    # ---- First call
    md, fr, usage, err, raw_json = call_llm_markdown_with_meta(
        final_prompt_full,
        model_name=model_name,
        timeout=timeout,
        temperature=temperature,
    )
    _pr("FIRST CALL META", {"finish_reason": fr, "usage": usage, "err": err})

    # ---- A) Input over-limit error path
    if _is_llm_error(md):
        if _is_context_length_error(md):
            _pr(
                "INPUT OVER-LIMIT detected on first call → enter 2-page decrement trim loop"
            )
            ocr_pages = _split_coalesced_into_pages(cleaned_ocr_text)

            # first try: best-fit within ctx limit
            fallback_prompt, processed_up_to_page, was_truncated = (
                _build_prompt_within_limit(prompt_template, ocr_pages, ctx_limit)
            )

            md2, fr2, usage2, err2, _ = call_llm_markdown_with_meta(
                fallback_prompt,
                model_name=model_name,
                timeout=timeout,
                temperature=temperature,
            )
            # If best-fit still hits input limit, enter input fallback loop
            if _is_llm_error(md2) and _is_context_length_error(md2):
                max_k = (
                    processed_up_to_page
                    if processed_up_to_page
                    else max(0, len(ocr_pages) - 1)
                )
                final_ok = None
                final_k = None
                last_md = None
                last_k = None
                for k in _page_steps_desc(max_k, step=PAGE_TRIM_STEP):
                    prompt_k = before + "".join(ocr_pages[:k]) + after
                    _pr("TRY (input-loop, k)", k)
                    md_try, fr_try, usage_try, err_try, _ = call_llm_markdown_with_meta(
                        prompt_k,
                        model_name=model_name,
                        timeout=timeout,
                        temperature=temperature,
                    )
                    if _is_llm_error(md_try):
                        last_md = md_try
                        last_k = k
                        continue  # keep trimming
                    # Success (HTTP 200): check output/silent truncation
                    out_trunc = _is_model_output_truncated(fr_try, usage_try, md_try)
                    silent_trunc = _is_prompt_silently_truncated(
                        _rough_token_count(prompt_k), usage_try, ctx_limit
                    )
                    if not out_trunc and not silent_trunc:
                        final_ok = _ensure_reply_only(md_try)
                        final_k = k
                        break
                    else:
                        _pr(
                            "INPUT-LOOP success but truncated → continue trim",
                            {"k": k, "finish_reason": fr_try, "silent": silent_trunc},
                        )
                        last_md = md_try
                        last_k = k
                        continue

                if final_ok is not None:
                    print(
                        f"[AUDIT DEBUG] Input over-limit fallback: finally processed up to Page {final_k} (inclusive)"
                    )
                    md = _prepend_trunc_note(
                        final_ok,
                        "model context window limit (input over limit)",
                        final_k,
                    )
                else:
                    # If no clean result, use the last one (if any), with a page note
                    if last_md and not _is_llm_error(last_md):
                        md = _prepend_trunc_note(
                            _ensure_reply_only(last_md),
                            "model context window limit (input over limit) and output may still be truncated",
                            last_k,
                        )
                    else:
                        md = md2  # still an error, return as-is
            else:
                # best-fit succeeded or hit a different error
                if not _is_llm_error(md2):
                    # Check output/silent truncation; if truncated then keep trimming by page
                    out_trunc2 = _is_model_output_truncated(fr2, usage2, md2)
                    silent2 = _is_prompt_silently_truncated(
                        _rough_token_count(fallback_prompt), usage2, ctx_limit
                    )
                    if out_trunc2 or silent2:
                        reason_txt = (
                            "model output length limit"
                            if out_trunc2
                            else "input was silently truncated"
                        )
                        limit_k = (
                            processed_up_to_page
                            if processed_up_to_page
                            else len(ocr_pages)
                        )
                        final_ok = None
                        final_k = None
                        last_md = md2
                        last_k = limit_k
                        for k in _page_steps_desc(limit_k, step=PAGE_TRIM_STEP):
                            prompt_k = before + "".join(ocr_pages[:k]) + after
                            _pr("TRY (best-fit → output/silent trim, k)", k)
                            md_try, fr_try, usage_try, err_try, _ = (
                                call_llm_markdown_with_meta(
                                    prompt_k,
                                    model_name=model_name,
                                    timeout=timeout,
                                    temperature=temperature,
                                )
                            )
                            if _is_llm_error(md_try):
                                if _is_context_length_error(md_try):
                                    # theoretically shouldn't happen here, but guard anyway
                                    continue
                                else:
                                    last_md = md_try
                                    last_k = k
                                    break
                            out_trunc = _is_model_output_truncated(
                                fr_try, usage_try, md_try
                            )
                            silent_trunc = _is_prompt_silently_truncated(
                                _rough_token_count(prompt_k), usage_try, ctx_limit
                            )
                            if not out_trunc and not silent_trunc:
                                final_ok = _ensure_reply_only(md_try)
                                final_k = k
                                break
                            else:
                                last_md = md_try
                                last_k = k
                                continue
                        if final_ok is not None:
                            print(
                                f"[AUDIT DEBUG] After best-fit, detected truncation → fallback: finally processed up to Page {final_k} (inclusive)"
                            )
                            md = _prepend_trunc_note(final_ok, reason_txt, final_k)
                        else:
                            md = _prepend_trunc_note(
                                _ensure_reply_only(last_md),
                                reason_txt,
                                last_k if last_md else None,
                            )
                    else:
                        # No truncation; if we reduced input earlier, add a page note
                        if was_truncated and processed_up_to_page is not None:
                            print(
                                f"[AUDIT DEBUG] Input over-limit best-fit: finally processed up to Page {processed_up_to_page} (inclusive)"
                            )
                            md = _prepend_trunc_note(
                                _ensure_reply_only(md2),
                                "model context window limit (input over limit)",
                                processed_up_to_page,
                            )
                        else:
                            md = _ensure_reply_only(md2)
                else:
                    # Other error → return as-is
                    md = md2
        else:
            # Other kind of error → return as-is
            return md, cleaned_ocr_text, raw_ocr_text

    else:
        # ---- B) Success 200. Check output truncation & silent prompt truncation
        out_trunc = _is_model_output_truncated(fr, usage, md)
        silent_prompt_trunc = _is_prompt_silently_truncated(
            rough_prompt_tokens, usage, ctx_limit
        )
        _pr(
            "SUCCESS checks",
            {"output_trunc": out_trunc, "silent_prompt_trunc": silent_prompt_trunc},
        )

        if out_trunc or silent_prompt_trunc:
            ocr_pages = _split_coalesced_into_pages(cleaned_ocr_text)
            final_ok = None
            final_k = None
            last_md = md
            last_k = len(ocr_pages)
            reason_txt = (
                "model output length limit"
                if out_trunc
                else "input was silently truncated"
            )

            for k in _page_steps_desc(len(ocr_pages), step=PAGE_TRIM_STEP):
                prompt_k = before + "".join(ocr_pages[:k]) + after
                _pr("TRY (output/silent-loop, k)", k)
                md_try, fr_try, usage_try, err_try, _ = call_llm_markdown_with_meta(
                    prompt_k,
                    model_name=model_name,
                    timeout=timeout,
                    temperature=temperature,
                )

                if _is_llm_error(md_try):
                    if _is_context_length_error(md_try):
                        # shouldn't happen here, but guard anyway
                        continue
                    else:
                        last_md = md_try
                        last_k = k
                        break
                else:
                    # success 200 → check output trunc again
                    if not _is_model_output_truncated(fr_try, usage_try, md_try):
                        new_prompt = prompt_k
                        new_rough = _rough_token_count(new_prompt)
                        if not _is_prompt_silently_truncated(
                            new_rough, usage_try, ctx_limit
                        ):
                            final_ok = _ensure_reply_only(md_try)
                            final_k = k
                            break
                        else:
                            last_md = md_try
                            last_k = k
                            continue
                    else:
                        last_md = md_try
                        last_k = k
                        continue

            if final_ok is not None:
                print(
                    f"[AUDIT DEBUG] Output/silent truncation fallback: finally processed up to Page {final_k} (inclusive)"
                )
                md = _prepend_trunc_note(final_ok, reason_txt, final_k)
            else:
                md = _prepend_trunc_note(
                    last_md or md, reason_txt, last_k if last_md else None
                )
        else:
            md = _ensure_reply_only(md)

    return md, cleaned_ocr_text, raw_ocr_text


__all__ = [
    "run_pipeline",
    "call_llm_markdown",
    "call_llm_markdown_with_meta",
]
