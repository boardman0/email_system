# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import re
import pandas as pd
from typing import Any, Dict, List, Tuple, Optional

from util.attachment.attachment import files_to_text
from backend.module1_email_reply import (
    call_llm_entity_identification,
    call_llm_pickup_specificity,
    build_reply_text,
)
from backend.module1_intent_detection import call_llm_intent_detection
from backend.module1_language_detection import call_llm_language_detection
from backend.module1_reply_translation import call_llm_translate_if_needed
from util.tool_function.pipeline_lock import pipeline_locked
from util.tool_function.vllm_manager import DEFAULT_VLLM_INPUT_TOKEN_LIMIT


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except Exception:
        pass
    return str(value)


def _safe_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _search_message(obj: Any) -> str:
    if isinstance(obj, dict):
        message = obj.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
        for key in ("error", "data", "detail"):
            if key in obj:
                found = _search_message(obj[key])
                if found:
                    return found
        for value in obj.values():
            found = _search_message(value)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _search_message(item)
            if found:
                return found
    return ""


def _extract_json_message(text: str) -> str:
    if not text:
        return ""
    s = str(text).strip()

    def _try(snip: str) -> str:
        try:
            data = json.loads(snip)
        except Exception:
            return ""
        return _search_message(data)

    message = _try(s)
    if message:
        return message

    start = s.find("{")
    end = s.rfind("}")
    if start != -1 and end != -1 and end > start:
        message = _try(s[start : end + 1])
        if message:
            return message

    match = re.search(r'"message"\s*:\s*"([^"\\]*(?:\\.[^"\\]*)*)"', s)
    if match:
        captured = match.group(1)
        try:
            return json.loads(f'"{captured}"')
        except Exception:
            return captured.strip()
    return ""


def _strip_trailing_none(message: str) -> str:
    if not message:
        return message
    cleaned = re.sub(r"(?:\s*[.!?])?\s*(?:None|null)\s*$", "", message, flags=re.IGNORECASE)
    return cleaned.strip() or message


def _format_frontend_error(err_val: str, detail: str, raw: str) -> str:
    message = (
        _extract_json_message(detail)
        or _extract_json_message(raw)
        or _extract_json_message(err_val)
        or (detail or "").strip()
        or (raw or "").strip()
        or (err_val or "")
    )
    message = _strip_trailing_none((message or "Model call failed.").strip())
    if not message.startswith("#"):
        return f"# {message}"
    return message


def _format_truncation_error(meta: Dict[str, Any]) -> str:
    usage = meta.get("usage") or {}
    prompt_tokens = _safe_int((usage or {}).get("prompt_tokens"))
    completion_tokens = _safe_int((usage or {}).get("completion_tokens"))
    total_tokens: Optional[int] = None
    if prompt_tokens is not None or completion_tokens is not None:
        total_tokens = (prompt_tokens or 0) + (completion_tokens or 0)
    token_limit = _safe_int(meta.get("token_limit")) or DEFAULT_VLLM_INPUT_TOKEN_LIMIT

    prompt_text = str(prompt_tokens) if prompt_tokens is not None else "Unknown"
    limit_text = str(token_limit) if token_limit else "Unknown"

    lines = [
        "# Model output was truncated because the context window limit was reached.",
        f"- Input tokens used: {prompt_text}",
        f"- Try to keep input tokens below {limit_text}",
        "Please shorten the email body or remove some attachments and try again.",
    ]
    if total_tokens is not None:
        lines.insert(2, f"- Total tokens (input + output): {total_tokens}")
    return "\n".join(lines)


# ===================== Prompt construction =====================

def prepare_prompt(text: Any, files: Any) -> Tuple[bool, str, str]:
    """
    Build two prompts:
    - body_prompt: email body only (for language detection).
    - full_prompt: body plus (possibly truncated) attachments (for entity detection / intent / rendering).
    Return (True, body_prompt, full_prompt) on success; (False, error_message, "") otherwise.
    """
    # —— Body validation ——
    text_str = (str(text).strip() if text is not None else "")
    if not text_str:
        return False, "# Please enter the email body on the left and click 'Run'.", ""

    # —— Attachment parsing ——
    try:
        attachments_map: Dict[str, str] = files_to_text(files) if files else {}
    except Exception as e:
        return (
            False,
            f"# Attachment parsing failed: {type(e).__name__}: {e}\n# Unable to generate for now.",
            "",
        )

    # —— Body content (no pre-truncation; rely on model limits) ——
    body = text_str

    # —— Plain-body prompt (for language detection) ——
    body_lines: List[str] = []
    body_lines.append("<EMAIL>")
    body_lines.append("Body:")
    body_lines.append(body)
    body_lines.append("</EMAIL>")
    body_prompt = "\n".join(body_lines)

    # —— Collect attachments (no pre-truncation; rely on model limits) ——
    attachments_trimmed: List[Tuple[str, str]] = []
    if attachments_map:
        for name, content in attachments_map.items():
            attachments_trimmed.append((str(name), (content or "").strip()))

    # —— Full prompt (entity extraction / intent detection / rendering) ——
    full_lines: List[str] = []
    full_lines.append("<EMAIL>")
    full_lines.append("Body:")
    full_lines.append(body)
    full_lines.append("")
    for idx, (name, content) in enumerate(attachments_trimmed, start=1):
        full_lines.append(f"Attachment {idx} ({name}):")
        full_lines.append(content)
        full_lines.append("")
    full_lines.append("</EMAIL>")
    full_prompt = "\n".join(full_lines).strip("\n")

    print("Language-detection prompt:\n", body_prompt)
    print("Entity extraction / intent detection / rendering prompt:\n", full_prompt)

    return True, body_prompt, full_prompt



# ================= Pipeline (front-end entry point) =================
@pipeline_locked
def run_pipeline(text: Any, files: Any):
    """
    Keep output compatible with the current front end:
    - prepare_prompt failed: return (error_message, "")
    - Model succeeded without translation: (reply_text, reasoning, intent, language)
    - Model succeeded with translation: (reply_text, reasoning, intent, language, translated_reply)
    - Upstream error DataFrame: (formatted_error_message, "")
    """
    ok, body_prompt, full_prompt = prepare_prompt(text, files)
    if not ok:
        return body_prompt, ""  # body_prompt holds the error message for this branch (legacy behavior).

    # —— Call the LLM and extract entities (full_prompt) ——
    df, reasoning, llm_meta = call_llm_entity_identification(full_prompt)

    finish_reason = str((llm_meta or {}).get("finish_reason") or "").lower()
    if finish_reason == "length":
        trunc_msg = _format_truncation_error(llm_meta or {})
        return trunc_msg, ""

    # —— Surface backend errors (DataFrame contains an error column) ——
    if isinstance(df, pd.DataFrame) and "error" in df.columns:
        detail = df.get("detail", pd.Series([""])).iloc[0] if "detail" in df.columns and not df.empty else ""
        raw = df.get("raw", pd.Series([""])).iloc[0] if "raw" in df.columns and not df.empty else ""
        err_val = df.loc[0, "error"] if not df.empty else "UnknownError"
        err_val_str = _clean_text(err_val)
        detail_str = _clean_text(detail)
        raw_str = _clean_text(raw)
        err_msg = _format_frontend_error(err_val_str, detail_str, raw_str)
        return (err_msg, "")

    # —— Validate pickup address specificity via a second model call ——
    force_clear_pickup = False
    pickup_candidate = ""
    if isinstance(df, pd.DataFrame) and {"field", "value"}.issubset(df.columns):
        try:
            pickup_rows = df[df["field"].astype(str) == "Pickup Address"]["value"]
            if not pickup_rows.empty:
                pickup_candidate = str(pickup_rows.iloc[0])
        except Exception:
            pickup_candidate = ""
    if pickup_candidate.strip():
        pickup_ok = call_llm_pickup_specificity(full_prompt, pickup_candidate)
        if pickup_ok is False:
            force_clear_pickup = True

    # —— Render the final reply body —— 
    try:
        reply_text = build_reply_text(df, force_clear_pickup=force_clear_pickup)
    except Exception as e:
        reply_text = f"# Render failed: {type(e).__name__}: {e}\n# Please check fields/duplicates."

    # —— Intent and language detection ——
    intent = call_llm_intent_detection(full_prompt)     # Still relies on the full context.
    language = call_llm_language_detection(body_prompt) # Uses the plain body only now.

    # —— Translate when needed ——
    translated_reply, translation_meta = call_llm_translate_if_needed(
        reply_text, language, return_meta=True
    )

    translation_finish = str((translation_meta or {}).get("finish_reason") or "").lower()
    if translation_finish == "length":
        trunc_msg = _format_truncation_error(translation_meta or {})
        return trunc_msg, ""
    if (
        isinstance(translated_reply, str)
        and translated_reply.strip()
        and translated_reply.strip() != (reply_text or "").strip()
    ):
        return reply_text, reasoning, intent, language, translated_reply
    return reply_text, reasoning, intent, language



__all__ = ["run_pipeline"]
