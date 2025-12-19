# -*- coding: utf-8 -*-
from __future__ import annotations

import io
import re
import time
import json
import requests
from dataclasses import dataclass
from typing import List, Dict, Tuple, Optional, Any, Set

from util.tool_function.model_paths import model_path
from util.tool_function.pipeline_lock import pipeline_locked

from backend.module1_reply_translation import call_llm_translate_if_needed
from util.attachment.attachment import files_to_text
from util.prompt.module3_prompt import prompt_system
from util.tool_function.extract_think_and_reply import (
    _extract_think_and_reply,
)  # Critical: strips the chain-of-thought segment.
from util.tool_function.post_with_retry import (
    _post_with_retry,
    LLMCallError,
    LLM_ERROR_PREFIX,
    format_llm_error,
)
from util.tool_function.vllm_manager import (
    ensure_model_main,  # Parameterized version.
    DEFAULT_VLLM_BASE_URL,
    DEFAULT_VLLM_API_KEY,
    DEFAULT_VLLM_PORT,
    DEFAULT_VLLM_INPUT_TOKEN_LIMIT,
    DEFAULT_LLM_TIMEOUT,
    DEFAULT_VLLM_RETRY_TRIES,
    DEFAULT_VLLM_RETRY_BASE_SLEEP,
)

MODEL_ID = "llm-model-main"
ATTACH_CLEAN_ENABLED = False
CLEAN_MODEL_NAME = MODEL_ID
TRANSLATION_TARGET_LANGUAGE = "Japanese"
ATTACH_PLACEHOLDER = "{{ATTACHMENTS_TEXT}}"
M3_DEBUG = True
BOOT_CMD = (
    "python -m vllm.entrypoints.openai.api_server "
    f"--model {model_path(MODEL_ID)} "
    f"--served-model-name {MODEL_ID} "
    "--quantization bitsandbytes "
    "--max-model-len 32768 --enforce-eager"
)
LLM_DEFAULT_TEMPERATURE = 0.5
PAGE_TRIM_STEP = 2


def _pr(*args):
    if M3_DEBUG:
        print("[M3 DEBUG]", *args, flush=True)


def _is_llm_error(text: Optional[str]) -> bool:
    return isinstance(text, str) and text.startswith(LLM_ERROR_PREFIX)


def _ensure_main_server() -> None:
    """Ensure the local vLLM server is ready before making API calls."""
    ensure_model_main(
        served_model_name=MODEL_ID,
        base_url=DEFAULT_VLLM_BASE_URL,
        port=DEFAULT_VLLM_PORT,
        api_key=DEFAULT_VLLM_API_KEY,
        boot_cmd=BOOT_CMD,
    )


# ===================== Token & page helpers =====================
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


_PAGE_SPLIT_RE = re.compile(r"\f+")
_FALLBACK_PAGE_RE = re.compile(
    r"(?:^|\n)\s*Page\s+\d+(?:\s*/\s*\d+)?\s*(?:\n|$)", re.IGNORECASE
)
_LEADING_PAGE_HDR_RE = re.compile(r"^\s*Page\s+\d+(?:\s*/\s*\d+)?\s*\n", re.IGNORECASE)
_COALESCED_PAGE_SPLIT_RE = re.compile(
    r"(?=^Page\s+\d+:\n\[File:\s*[^\n]+\]\n)", re.MULTILINE
)


def _split_into_pages(content: str) -> List[str]:
    if not content:
        return []
    parts = [p for p in _PAGE_SPLIT_RE.split(content) if p.strip()]
    if len(parts) <= 1:
        parts = [p for p in _FALLBACK_PAGE_RE.split(content) if p.strip()] or [content]
    cleaned_parts = [_LEADING_PAGE_HDR_RE.sub("", p, count=1).strip() for p in parts]
    return [p for p in cleaned_parts if p]


@dataclass(frozen=True)
class PageMeta:
    global_page: int
    file_name: str
    file_page: int


def _coalesce_attachments_pages(
    attachments_map: Dict[str, str],
) -> Tuple[str, List[str], List[PageMeta]]:
    if not attachments_map:
        return "", [], []

    items = list(attachments_map.items())
    buf = io.StringIO()
    pages: List[str] = []
    meta: List[PageMeta] = []
    global_page = 1

    for fname, content in items:
        text = (content or "").strip()
        if not text:
            continue
        file_pages = _split_into_pages(text)
        if not file_pages:
            continue
        for idx, part in enumerate(file_pages, start=1):
            header = f"Page {global_page}:\n[File: {fname}]\n"
            body = f"{part}\n"
            entry = header + body
            buf.write(entry)
            pages.append(entry)
            meta.append(PageMeta(global_page, fname, idx))
            global_page += 1

    merged = buf.getvalue().strip()
    return merged, pages, meta


def _split_coalesced_into_pages(coalesced: str) -> List[str]:
    if not coalesced.strip():
        return []
    return [p for p in _COALESCED_PAGE_SPLIT_RE.split(coalesced) if p.strip()]


def _pages_to_text(pages: List[str], count: Optional[int] = None) -> str:
    if count is None:
        return "".join(pages).strip()
    return "".join(pages[: max(0, count)]).strip()


# ===================== “Reply-only” post-processing =====================
_RE_CODE_FENCE = re.compile(
    r"^\s*```[a-zA-Z0-9_\-]*\s*\n(.*?)(?:\n)?```(?:\s*)$", re.DOTALL
)

# Keep only the text after FINAL_CONCLUSION (leave untouched when the marker is absent).
_FINAL_CONCLUSION_RE = re.compile(r"(?i)\bFINAL_CONCLUSION\b\s*:?\s*")


def _after_final_conclusion(text: str) -> str:
    if not text:
        return ""
    m = _FINAL_CONCLUSION_RE.search(text)
    if not m:
        return text.strip()
    return text[m.end() :].strip()


def _strip_code_fences(text: str) -> str:
    if not text:
        return ""
    t = text.strip()
    m = _RE_CODE_FENCE.search(t)
    return (m.group(1) if m else t).strip()


def _ensure_reply_only(text: str) -> str:
    try:
        think, reply = _extract_think_and_reply(text)
        used = reply or text
    except Exception:
        used = text
    return _strip_code_fences(used)


# ===================== Truncation helpers =====================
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
    if s.startswith("http 413"):
        return True
    return False


def _is_prompt_silently_truncated(
    rough_prompt_tokens: int, usage: Optional[Dict[str, Any]], ctx_limit: int
) -> bool:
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


def _page_steps_desc(start: int, step: int = PAGE_TRIM_STEP) -> List[int]:
    if start <= 1:
        return [1]
    seq = list(range(start, 0, -step))
    if seq[-1] != 1:
        seq.append(1)
    return seq


def _build_prompt_within_limit(
    prompt_template: str, pages: List[str], ctx_limit: int
) -> Tuple[str, Optional[int], bool, int]:
    t = prompt_template
    if ATTACH_PLACEHOLDER not in t:
        raise ValueError("prompt_template missing placeholder {{ATTACHMENTS_TEXT}}")
    before, after = t.split(ATTACH_PLACEHOLDER, 1)

    used_pages: List[str] = []
    last_ok = before + after  # zero pages fits
    for pg in pages:
        candidate = before + "".join(used_pages + [pg]) + after
        if _rough_token_count(candidate) <= ctx_limit:
            used_pages.append(pg)
            last_ok = candidate
        else:
            break

    processed_up_to: Optional[int] = None
    if used_pages:
        m = re.search(r"^Page\s+(\d+):", used_pages[-1], re.MULTILINE)
        if m:
            try:
                processed_up_to = int(m.group(1))
            except Exception:
                processed_up_to = None

    truncated = len(used_pages) < len(pages)
    return last_ok, processed_up_to, truncated, len(used_pages)


def _format_truncation_note(
    md: str,
    reason_text: str,
    meta: List[PageMeta],
    processed_count: Optional[int],
) -> str:
    details: List[str] = []
    if not processed_count or processed_count <= 0 or processed_count > len(meta):
        remaining_files = sorted({m.file_name for m in meta})
        details.append("No attachment pages were processed.")
        if remaining_files:
            details.append("Skipped files: " + ", ".join(remaining_files) + ".")
    else:
        processed_slice = meta[:processed_count]
        last_meta = processed_slice[-1]
        ordered_processed_files: List[str] = []
        seen_processed: Set[str] = set()
        for info in processed_slice:
            if info.file_name not in seen_processed:
                seen_processed.add(info.file_name)
                ordered_processed_files.append(info.file_name)
        if ordered_processed_files:
            details.append(
                "Processed files: " + ", ".join(ordered_processed_files) + "."
            )
        details.append(
            f"Stopped at **File {last_meta.file_name} (page {last_meta.file_page})**."
        )
        remaining = meta[processed_count:]
        if remaining:
            seen: Dict[str, int] = {}
            for info in remaining:
                if info.file_name not in seen:
                    seen[info.file_name] = info.file_page
            skipped_desc = ", ".join(
                f"{fname} (from page {page})" for fname, page in seen.items()
            )
            details.append(f"Unprocessed files/pages: {skipped_desc}.")

    note_body = " ".join(details)
    return f"> **Note:** Due to {reason_text}, {note_body}\n\n" + (md or "")


# ===================== Translation (always Japanese) =====================
def _translate_reply_to_japanese(text: str) -> str:
    """Translate reply into Japanese using module1's translation pipeline."""
    content = (text or "").strip()
    if not content:
        return ""
    translated = call_llm_translate_if_needed(content, TRANSLATION_TARGET_LANGUAGE)
    return (translated or "").strip()


# ===================== vLLM (OpenAI-compatible) Client =====================
@dataclass(frozen=True)
class LLMConfig:
    base_url: str
    model_name: str
    api_key: str


def _resolve_config(
    model_name: Optional[str] = None,
) -> LLMConfig:
    use_model = (model_name or MODEL_ID).strip()
    return LLMConfig(
        base_url=DEFAULT_VLLM_BASE_URL,
        model_name=use_model,
        api_key=DEFAULT_VLLM_API_KEY,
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
    _ensure_main_server()

    url = f"{config.base_url}/chat/completions"
    headers = {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": config.model_name,
        "temperature": float(temperature),
        "messages": messages,
    }
    _pr("LLM POST", {"url": url, "model": config.model_name})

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
                    "body": r.text[:1000],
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
                    "raw_text": r.text[:1000],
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
        print(str({"llm_call": "chat.completions", "status": "ok_fallback"}))

    choices = data.get("choices") or []
    choice0 = choices[0] if choices else {}
    msg = choice0.get("message") or {}
    content = (msg.get("content") or "").strip()
    finish_reason = choice0.get("finish_reason") or choice0.get("stop_reason")
    usage = data.get("usage")

    if not content:
        err = format_llm_error("empty content")
        return (
            None,
            err,
            finish_reason,
            usage,
            data,
        )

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


# ===================== Light Cleaning via local vLLM =====================
def _clean_attachments_with_local(text: str, model: Optional[str] = None) -> str:
    if not text.strip():
        return text

    model_to_use = (model or CLEAN_MODEL_NAME or MODEL_ID).strip()
    _ensure_main_server()

    config = _resolve_config(model_name=model_to_use)
    user_prompt = f"""Description:
You are a cautious OCR text-cleaning assistant. Normalize and organize the input without fabricating any content.

Rules:
1. Wherever possible, do not delete any content; ensure no information is lost.
2. Strictly preserve and output the file header structure exactly as it appears in the input: a single line in the form '[File: …]'. Do not delete, modify, duplicate, or reorder these header lines.
3. After a '[File: …]' header line, tidy the body text only: fix broken line wraps and repair words that were split by hyphens at line breaks; otherwise make no changes.
4. Do not introduce or keep any page markers like 'Page 1', 'Page 2/10', etc., if they exist in the input they should be removed.
5. Output only the cleaned text/Markdown. Do not add any explanations.

Input:
{text}"""

    content, err, _, _, _ = _request_chat_with_meta(
        messages=[{"role": "user", "content": user_prompt}],
        config=config,
        temperature=LLM_DEFAULT_TEMPERATURE,
        timeout=DEFAULT_LLM_TIMEOUT,
    )
    if err or not content:
        return text
    return content.strip() or text


def _execute_llm_with_pages(
    prompt_template: str,
    pages: List[str],
    page_meta: List[PageMeta],
    *,
    model_name: Optional[str],
    temperature: float,
    timeout: int,
) -> Tuple[str, int]:
    if ATTACH_PLACEHOLDER not in prompt_template:
        raise ValueError("Prompt template missing attachments placeholder.")

    before, after = prompt_template.split(ATTACH_PLACEHOLDER, 1)
    ctx_limit = DEFAULT_VLLM_INPUT_TOKEN_LIMIT
    attachments_full = _pages_to_text(pages)
    final_prompt_full = before + attachments_full + after
    rough_prompt_tokens = _rough_token_count(final_prompt_full)
    _pr(
        "PROMPT TOKENS (rough)",
        {"rough_prompt_tokens": rough_prompt_tokens, "ctx_limit": ctx_limit},
    )

    md, fr, usage, err, _ = call_llm_markdown_with_meta(
        final_prompt_full,
        model_name=model_name,
        temperature=temperature,
        timeout=timeout,
    )
    _pr("FIRST CALL META", {"finish_reason": fr, "usage": usage, "err": err})

    ocr_pages = list(pages)
    processed_pages_final = len(ocr_pages)

    if _is_llm_error(md):
        if _is_context_length_error(md):
            _pr(
                "INPUT OVER-LIMIT detected on first call → enter 2-page decrement trim loop"
            )

            (
                fallback_prompt,
                _processed_up_to_page,
                was_truncated,
                used_count,
            ) = _build_prompt_within_limit(prompt_template, ocr_pages, ctx_limit)

            md2, fr2, usage2, err2, _ = call_llm_markdown_with_meta(
                fallback_prompt,
                model_name=model_name,
                temperature=temperature,
                timeout=timeout,
            )
            if _is_llm_error(md2) and _is_context_length_error(md2):
                max_k = used_count if used_count else max(0, len(ocr_pages) - 1)
                final_ok: Optional[str] = None
                final_k: Optional[int] = None
                last_md: Optional[str] = None
                last_k: Optional[int] = None
                for k in _page_steps_desc(max_k, step=PAGE_TRIM_STEP):
                    prompt_k = before + "".join(ocr_pages[:k]) + after
                    _pr("TRY (input-loop, k)", k)
                    md_try, fr_try, usage_try, err_try, _ = call_llm_markdown_with_meta(
                        prompt_k,
                        model_name=model_name,
                        temperature=temperature,
                        timeout=timeout,
                    )
                    if _is_llm_error(md_try):
                        last_md = md_try
                        last_k = k
                        continue
                    out_trunc = _is_model_output_truncated(fr_try, usage_try, md_try)
                    silent_trunc = _is_prompt_silently_truncated(
                        _rough_token_count(prompt_k), usage_try, ctx_limit
                    )
                    if not out_trunc and not silent_trunc:
                        final_ok = _ensure_reply_only(md_try)
                        final_k = k
                        break
                    _pr(
                        "INPUT-LOOP success but truncated → continue trim",
                        {"k": k, "finish_reason": fr_try, "silent": silent_trunc},
                    )
                    last_md = md_try
                    last_k = k

                if final_ok is not None and final_k:
                    processed_pages_final = final_k
                    md = _format_truncation_note(
                        final_ok,
                        "model context window limit (input over limit)",
                        page_meta,
                        final_k,
                    )
                else:
                    processed_pages_final = last_k or processed_pages_final
                    if last_md and not _is_llm_error(last_md):
                        md = _format_truncation_note(
                            _ensure_reply_only(last_md),
                            "model context window limit (input over limit) and output may still be truncated",
                            page_meta,
                            last_k,
                        )
                    else:
                        md = md2
            else:
                if not _is_llm_error(md2):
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
                        limit_k = used_count if used_count else len(ocr_pages)
                        final_ok: Optional[str] = None
                        final_k: Optional[int] = None
                        last_md = md2
                        last_k = limit_k
                        for k in _page_steps_desc(limit_k, step=PAGE_TRIM_STEP):
                            prompt_k = before + "".join(ocr_pages[:k]) + after
                            _pr("TRY (best-fit → output/silent trim, k)", k)
                            md_try, fr_try, usage_try, err_try, _ = (
                                call_llm_markdown_with_meta(
                                    prompt_k,
                                    model_name=model_name,
                                    temperature=temperature,
                                    timeout=timeout,
                                )
                            )
                            if _is_llm_error(md_try):
                                if _is_context_length_error(md_try):
                                    continue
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
                            last_md = md_try
                            last_k = k
                        if final_ok is not None and final_k:
                            processed_pages_final = final_k
                            md = _format_truncation_note(
                                final_ok,
                                reason_txt,
                                page_meta,
                                final_k,
                            )
                        else:
                            processed_pages_final = last_k or processed_pages_final
                            md = _format_truncation_note(
                                _ensure_reply_only(last_md or md2),
                                reason_txt,
                                page_meta,
                                last_k if last_md else None,
                            )
                    else:
                        if was_truncated and used_count:
                            processed_pages_final = used_count
                            md = _format_truncation_note(
                                _ensure_reply_only(md2),
                                "model context window limit (input over limit)",
                                page_meta,
                                used_count,
                            )
                        else:
                            md = _ensure_reply_only(md2)
                else:
                    md = md2
        return md, processed_pages_final

    out_trunc = _is_model_output_truncated(fr, usage, md)
    silent_prompt_trunc = _is_prompt_silently_truncated(
        rough_prompt_tokens, usage, ctx_limit
    )
    _pr(
        "SUCCESS checks",
        {"output_trunc": out_trunc, "silent_prompt_trunc": silent_prompt_trunc},
    )

    if out_trunc or silent_prompt_trunc:
        final_ok: Optional[str] = None
        final_k: Optional[int] = None
        last_md = md
        last_k = len(ocr_pages)
        reason_txt = (
            "model output length limit" if out_trunc else "input was silently truncated"
        )

        for k in _page_steps_desc(len(ocr_pages), step=PAGE_TRIM_STEP):
            prompt_k = before + "".join(ocr_pages[:k]) + after
            _pr("TRY (output/silent-loop, k)", k)
            md_try, fr_try, usage_try, err_try, _ = call_llm_markdown_with_meta(
                prompt_k,
                model_name=model_name,
                temperature=temperature,
                timeout=timeout,
            )

            if _is_llm_error(md_try):
                if _is_context_length_error(md_try):
                    continue
                last_md = md_try
                last_k = k
                break
            if not _is_model_output_truncated(fr_try, usage_try, md_try):
                new_rough = _rough_token_count(prompt_k)
                if not _is_prompt_silently_truncated(new_rough, usage_try, ctx_limit):
                    final_ok = _ensure_reply_only(md_try)
                    final_k = k
                    break
                last_md = md_try
                last_k = k
                continue
            last_md = md_try
            last_k = k

        if final_ok is not None and final_k:
            processed_pages_final = final_k
            md = _format_truncation_note(
                final_ok,
                reason_txt,
                page_meta,
                final_k,
            )
        else:
            processed_pages_final = last_k or processed_pages_final
            md = _format_truncation_note(
                last_md or md,
                reason_txt,
                page_meta,
                last_k if last_md else None,
            )
    else:
        md = _ensure_reply_only(md)

    return md, processed_pages_final

@pipeline_locked
def run_pipeline(text, files) -> Tuple[str, str, str]:
    if not text or not str(text).strip():
        text = ""

    try:
        attachments_map = files_to_text(files) if files else {}
    except Exception as e:
        return (
            f"# Attachment parsing failed: {type(e).__name__}: {e}\n# Unable to generate for now.",
            "",
            "",
        )

    _, pages, page_meta = _coalesce_attachments_pages(attachments_map)
    if not pages:
        return "# Unable to extract text from attachments.", "", ""

    prompt_template = (
        f"{prompt_system}\n\nAttachments (merged):\n{ATTACH_PLACEHOLDER}\n\n</EMAIL>"
    )

    reply_markdown, used_pages = _execute_llm_with_pages(
        prompt_template,
        pages,
        page_meta,
        model_name=None,
        temperature=LLM_DEFAULT_TEMPERATURE,
        timeout=DEFAULT_LLM_TIMEOUT,
    )

    attachments_used = _pages_to_text(pages, used_pages)
    if ATTACH_CLEAN_ENABLED and attachments_used:
        cleaned = _clean_attachments_with_local(attachments_used)
        if cleaned:
            attachments_used = cleaned

    reply_after_conclusion = _after_final_conclusion(reply_markdown)
    translated_reply = _translate_reply_to_japanese(reply_after_conclusion)
    return reply_markdown, attachments_used, translated_reply


__all__ = [
    "run_pipeline",
]
