# -*- coding: utf-8 -*-
from __future__ import annotations

import re
import unicodedata
from typing import Optional, Dict, Tuple, Any

from util.tool_function.model_paths import model_path

from util.tool_function.post_with_retry import (
    _post_with_retry,
    LLMCallError,
    format_llm_error,
)
from util.tool_function.extract_think_and_reply import _extract_think_and_reply
from util.tool_function.vllm_manager import (
    ensure_model_main,
    DEFAULT_VLLM_BASE_URL,
    DEFAULT_VLLM_API_KEY,
    DEFAULT_VLLM_PORT,
    DEFAULT_LLM_TIMEOUT,
    DEFAULT_VLLM_RETRY_TRIES,
    DEFAULT_VLLM_RETRY_BASE_SLEEP,
    DEFAULT_VLLM_INPUT_TOKEN_LIMIT,
)

MODEL_ID = "llm-model-translation"

BOOT_CMD = (
    "python -m vllm.entrypoints.openai.api_server "
    f"--model {model_path(MODEL_ID)} "
    f"--served-model-name {MODEL_ID} "
    "--quantization bitsandbytes "
    "--max-model-len 32768 --enforce-eager"
)
LLM_DEFAULT_TEMPERATURE = 0.0

_RE_CODE_FENCE = re.compile(r"^\s*```[a-zA-Z0-9_-]*\n(.*?)[\r\n]?```", re.DOTALL)


class TranslationError(RuntimeError):
    """Raised when the translation LLM call fails."""


def _strip_code_fences(text: str) -> str:
    if not text:
        return ""
    t = text.strip()
    m = _RE_CODE_FENCE.search(t)
    return (m.group(1) if m else t).strip()


def _normalize_lang_name(lang: str) -> str:
    return (lang or "").strip().lower()


def _is_english_or_unknown(lang: str) -> bool:
    l = (lang or "").strip().lower()
    if not l:
        return True
    if l in {"unknown", "n/a", "na", "english", "eng", "en", "en-us", "en_gb", "en-uk"}:
        return True
    if l.startswith("en-"):
        return True
    return False


def _ensure_main_server(base_url: str) -> None:
    ensure_model_main(
        served_model_name=MODEL_ID,
        base_url=base_url.rstrip("/"),
        port=DEFAULT_VLLM_PORT,
        api_key=DEFAULT_VLLM_API_KEY,
        boot_cmd=BOOT_CMD,
    )


# ------------------ Added: script detection and correction helpers ------------------

# Common Unicode blocks per script (extend as needed).
_SCRIPT_REGEXES = {
    "arabic": re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF]"),
    "cjk": re.compile(r"[\u3400-\u4DBF\u4E00-\u9FFF]"),
    "hiragana": re.compile(r"[\u3040-\u309F]"),
    "katakana": re.compile(r"[\u30A0-\u30FF\uFF65-\uFF9F]"),
    "hangul": re.compile(r"[\u1100-\u11FF\u3130-\u318F\uAC00-\uD7AF]"),
    "thai": re.compile(r"[\u0E00-\u0E7F]"),
    "cyrillic": re.compile(r"[\u0400-\u04FF]"),
    "hebrew": re.compile(r"[\u0590-\u05FF]"),
    "greek": re.compile(r"[\u0370-\u03FF]"),
    "devanagari": re.compile(r"[\u0900-\u097F]"),
}

# Target language → allowed scripts (Latin letters/digits/common punctuation/whitespace are always allowed).
_LANG_TO_ALLOWED_SCRIPTS = {
    # Arabic
    "arabic": {"arabic"},
    "ar": {"arabic"},
    "ar-sa": {"arabic"},
    "msa": {"arabic"},
    "arabic (modern standard)": {"arabic"},
    # Chinese (simplified/traditional share the CJK block).
    "chinese": {"cjk"},
    "zh": {"cjk"},
    "zh-cn": {"cjk"},
    "zh-hans": {"cjk"},
    "zh-hant": {"cjk"},
    "zh-tw": {"cjk"},
    # Japanese (Kana + Kanji).
    "japanese": {"hiragana", "katakana", "cjk"},
    "ja": {"hiragana", "katakana", "cjk"},
    # Korean (Hangul).
    "korean": {"hangul"},
    "ko": {"hangul"},
    "ko-kr": {"hangul"},
    # Thai.
    "thai": {"thai"},
    "th": {"thai"},
}

_LATIN_OR_DIGIT_OR_SPACE = re.compile(r"[A-Za-z0-9\s]")
_URL = re.compile(r"https?://\S+")
_EMAIL = re.compile(r"\b[\w\.-]+@[\w\.-]+\.\w+\b")


def _norm_key(s: str) -> str:
    return re.sub(r"[^a-z]", "", (s or "").lower())


def _strip_urls_emails(s: str) -> str:
    s = _URL.sub("", s)
    s = _EMAIL.sub("", s)
    return s


def _looks_like_target_language(text: str, target_language: str) -> bool:
    """
    Check whether the text appears to be written in the target language:
    - Allow digits, whitespace, ASCII punctuation, and Latin letters (for URLs/emails/code/product names).
    - The target language's script must dominate, and other scripts must not appear.
    """
    key = _norm_key(target_language)
    allowed_scripts = _LANG_TO_ALLOWED_SCRIPTS.get(key)
    if not allowed_scripts:
        # Unknown languages: only perform a loose “foreign script found” check.
        allowed_scripts = set()

    text2 = _strip_urls_emails(text)
    foreign_hits = 0
    target_hits = 0

    # Count script matches.
    for ch in text2:
        if _LATIN_OR_DIGIT_OR_SPACE.match(ch):
            continue  # Always allow Latin/digits/whitespace.
        cat = unicodedata.category(ch)
        if cat.startswith("P") or cat.startswith("S"):  # Punctuation/symbols.
            continue

        hit_any = False
        for name, rx in _SCRIPT_REGEXES.items():
            if rx.match(ch):
                hit_any = True
                if name in allowed_scripts:
                    target_hits += 1
                else:
                    foreign_hits += 1
                break

        if not hit_any:
            # Treat unknown scripts as foreign.
            foreign_hits += 1

    # Rules: foreign scripts are forbidden; if allowed scripts are defined, they must appear.
    if foreign_hits > 0:
        return False
    if allowed_scripts and target_hits == 0:
        return False
    return True


# ------------------ Original function: now with system prompt + validation retries ------------------


def call_llm_translate_if_needed(
    user_prompt: str,
    target_language: str,
    *,
    model_name: Optional[str] = None,
    base_url: Optional[str] = None,
    temperature: float = LLM_DEFAULT_TEMPERATURE,  # More stable.
    timeout: int = DEFAULT_LLM_TIMEOUT,
    api_key: Optional[str] = None,
    return_meta: bool = False,
):
    # 1) Fast path: no translation needed → return the original text.
    if _is_english_or_unknown(target_language):
        result = user_prompt.strip()
        if return_meta:
            return result, {"finish_reason": "", "usage": None, "token_limit": DEFAULT_VLLM_INPUT_TOKEN_LIMIT}
        return result

    # 2) Configuration/resolution.
    use_model = (model_name or MODEL_ID).strip()
    use_base = (base_url or DEFAULT_VLLM_BASE_URL).strip().rstrip("/")
    _ensure_main_server(use_base)
    url = f"{use_base}/chat/completions"

    headers: Dict[str, str] = {"Content-Type": "application/json"}
    use_api_key = (api_key or DEFAULT_VLLM_API_KEY).strip()
    if use_api_key:
        headers["Authorization"] = f"Bearer {use_api_key}"

    # 3) Enforce a strict system prompt and boundaries.
    system_prompt = "You are a professional business email translator. Translate EVERYTHING into the TARGET LANGUAGE only. HARD CONSTRAINTS: - Output MUST be in the TARGET LANGUAGE script only. Apart from proper nouns, no other languages should appear. - No explanations, no apologies, no code fences. Output the email body only."

    # Keep an extra blank line to prevent prompts from sticking together.
    user_content = (
        f"TARGET LANGUAGE: {target_language}\n\n"
        "EMAIL REPLY (translate fully into TARGET LANGUAGE):\n"
        f"<<EMAIL-BEGIN>>\n{user_prompt}\n<<EMAIL-END>>"
    )

    def _one_call(messages) -> Tuple[str, Dict[str, Any]]:
        payload = {
            "model": use_model,
            "temperature": float(temperature),
            "messages": messages,
            # "max_tokens": 2048,  # Uncomment if a custom limit is required.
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
            raise TranslationError(str(exc)) from exc
        except Exception as exc:
            raise TranslationError(
                format_llm_error(f"{type(exc).__name__}: {exc}")
            ) from exc
        if r.status_code != 200:
            raise TranslationError(
                format_llm_error(f"HTTP {r.status_code}: {r.text[:2000]}")
            )
        try:
            data = r.json()
        except Exception as exc:
            raise TranslationError(
                format_llm_error(f"response_json_parse_error: {exc}: {r.text[:1000]}")
            ) from exc
        choices = data.get("choices") or []
        if not choices:
            raise TranslationError(format_llm_error("empty choices"))
        choice0 = choices[0]
        msg = choice0.get("message") or {}
        raw_content = msg.get("content") or ""
        _, reply = _extract_think_and_reply(raw_content)
        cleaned = _strip_code_fences(reply).strip()
        if not cleaned:
            raise TranslationError(format_llm_error("empty reply"))
        finish_reason = choice0.get("finish_reason")
        if not finish_reason:
            details = choice0.get("finish_details")
            if isinstance(details, dict):
                finish_reason = details.get("type")
        usage = data.get("usage") or choice0.get("usage")
        meta = {
            "finish_reason": finish_reason,
            "usage": usage,
            "token_limit": DEFAULT_VLLM_INPUT_TOKEN_LIMIT,
        }
        return cleaned, meta

    # Initial translation.
    first_msgs = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]
    translated, translated_meta = _one_call(first_msgs)

    # Validate scripts; if it fails, attempt up to two corrective rewrites.
    if not _looks_like_target_language(translated, target_language):
        fix_prompt_template = (
            f"REWRITE STRICTLY in {target_language} ONLY.\n"
            f"No other writing systems allowed. Keep structure and meaning.\n"
            f"Fix the following output to satisfy the constraints. "
            f"Return ONLY the corrected email body:\n"
            f"<<PREVIOUS-OUTPUT>>\n{{output}}\n<<END>>"
        )
        current_output = translated
        for attempt in range(2):
            fix_prompt = fix_prompt_template.format(output=current_output)
            fix_msgs = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": fix_prompt},
            ]
            current_output, translated_meta = _one_call(fix_msgs)
            if _looks_like_target_language(current_output, target_language):
                translated = current_output
                break
        else:
            raise TranslationError(format_llm_error("translation_failed_language_validation"))

    final_text = translated.strip()
    if return_meta:
        return final_text, translated_meta
    return final_text
