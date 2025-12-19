from __future__ import annotations

import os
import io
import re
import time
import base64
import json
from typing import Optional, Dict, Any, List, Tuple
from concurrent.futures import ProcessPoolExecutor, as_completed

import requests
import fitz  # PyMuPDF
from PIL import Image, ImageSequence
import tempfile  # Used for merged-output temporary files.
from statistics import median

from pathlib import Path
import sys

from util.tool_function.model_paths import model_path

FILE_DIR = Path(__file__).resolve().parent
PROJ_ROOT = FILE_DIR.parent.parent
if str(PROJ_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJ_ROOT))

# Reuse the shared parameterized ensure_model_main (it never reads globals; callers pass everything in).
from util.tool_function.vllm_manager import (
    ensure_model_main,
    DEFAULT_VLLM_BASE_URL,
    DEFAULT_VLLM_API_KEY,
    DEFAULT_VLLM_PORT,
    DEFAULT_VLLM_HEALTH_TIMEOUT,
    DEFAULT_VLLM_POLL_INTERVAL,
    DEFAULT_VLLM_PID_FILE,
    DEFAULT_VLLM_LOG_FILE,
    DEFAULT_VLLM_LOCK_FILE,
    DEFAULT_VLLM_KEEP_ON_EXIT,
    DEFAULT_VLLM_MANAGE_LOCAL,
    DEFAULT_LLM_TIMEOUT,
)


# -------------------- Endpoint / Model Config --------------------


# Force local vLLM (ignore external/cloud endpoints):
API_ENDPOINT = DEFAULT_VLLM_BASE_URL
MODEL_ID = "llm-model-ocr"
API_KEY = DEFAULT_VLLM_API_KEY
VLLM_PORT = DEFAULT_VLLM_PORT

# === Recommended/anti-repetition sampling knobs (OpenAI/vLLM compatible) ===
TEMPERATURE = 0.3  # 0.2~0.4
TOP_P = 0.92  # 0.9~0.95
TOP_K = 20  # Enable top-k sampling.
MIN_P = 0.05  # Requires vLLM >= 0.6.x.

# Mild penalties (keep them gentle).
PRESENCE_PENALTY = 0.5
FREQUENCY_PENALTY = 0.1
REPETITION_PENALTY = 1.05


# Stop strings
_DEFAULT_STOPS: List[str] = []
STOP_STRINGS = _DEFAULT_STOPS

# Soft/Hard word control for "[illegible]"
BAN_ILLEGIBLE = True
ILLEGIBLE_REGEX = r"\[illegible\]"
ILLEGIBLE_TOKEN_IDS: List[int] = []
ILLEGIBLE_LOGIT_BIAS = -15.0

# Heuristic anti-loop controls
STOP_ON_REPEAT = 8  # threshold to consider "too repetitive"
RETRY_ON_REPEAT = True  # do a second pass if needed

# Thinking controls
ENABLE_THINKING = False
PARSE_REASONING = False  # if server started with --reasoning-parser qwen3
REASONING_STRIP_THINK = True  # strip <think> blocks from content

# Server boot/management (local only)
MANAGE_LOCAL_SERVER = DEFAULT_VLLM_MANAGE_LOCAL

_DEFAULT_BOOT = (
    f"python -m vllm.entrypoints.openai.api_server "
    f"--model {model_path(MODEL_ID)} "
    f"--served-model-name {MODEL_ID} "
    f"--quantization bitsandbytes "
    f"--max-model-len 20000 --enforce-eager "
    f"--gpu-memory-utilization 0.8"
)
# _DEFAULT_BOOT = (
#     f"python -m vllm.entrypoints.openai.api_server "
#     f"--model {model_path(MODEL_ID)} "
#     f"--served-model-name {MODEL_ID} "
#     f"--quantization bitsandbytes "
#     f"--max-model-len 32768 --enforce-eager"
# )

# Add reasoning flags at boot if reasoning parser support is needed
REASONING_BOOT_FLAGS = "--reasoning-parser qwen3"
BOOT_CMD = _DEFAULT_BOOT

# Shared lock/log/health parameters (only passed through; ensure_model_main decides whether to use them).
LOCK_FILE = DEFAULT_VLLM_LOCK_FILE
PID_FILE = DEFAULT_VLLM_PID_FILE
LOG_FILE = DEFAULT_VLLM_LOG_FILE
HEALTH_TIMEOUT = DEFAULT_VLLM_HEALTH_TIMEOUT
POLL_INTERVAL = DEFAULT_VLLM_POLL_INTERVAL
KEEP_SERVER_ON_EXIT = DEFAULT_VLLM_KEEP_ON_EXIT

GLOBAL_OCR_TOKEN_LIMIT = 40000
GLOBAL_OCR_TRUNCATION_NOTE = (
    "> **Warning:** OCR text was truncated because the global 40k-token budget was hit."
)
GLOBAL_OCR_SKIP_NOTE = "> **Warning:** OCR text skipped because the global 40k-token budget was already exhausted."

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


def _trim_text_to_token_limit(text: str, max_tokens: int) -> Tuple[str, int]:
    """
    Return text trimmed so that its rough token count does not exceed max_tokens.
    Also returns the rough token count of the trimmed text.
    """
    if not text or max_tokens <= 0:
        return "", 0

    cjk = 0
    non = 0
    for idx, ch in enumerate(text):
        prev_tokens = cjk + (non // 4)
        if _is_cjk_char(ch):
            cjk += 1
        else:
            non += 1
        new_tokens = cjk + (non // 4)
        if new_tokens > max_tokens:
            return text[:idx], prev_tokens
    final_tokens = cjk + (non // 4)
    return text, final_tokens


# -------------------- Rendering / Output --------------------

BASE_DPI = 700
MAX_LONG_EDGE = 8000
# BASE_DPI = 450
# MAX_LONG_EDGE = 6000
# BASE_DPI = 350
# MAX_LONG_EDGE = 5000
MAX_PARALLEL_PAGES = 8  # upper bound for concurrent page-level OCR tasks
# MAX_PARALLEL_PAGES = 2


PAGE_SEP = "\f\n"
OCR_DEBUG = True

# Parallelism: always enable parallel processing; minimum page threshold = 1.
PARALLEL_ENABLED = True
PARALLEL_MIN_PAGES = 1

IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".bmp",
    ".tif",
    ".tiff",
    ".webp",
    ".gif",
}

# Warm-up strategy: lazy by default (start/check vLLM only when OCR is actually triggered).
WARM_EARLY = False  # 0=lazy (default), 1=prewarm


def _debug(msg: str) -> None:
    if OCR_DEBUG:
        print(msg, flush=True)


# -------------------- Text-layer config (speed-first) --------------------

LAYER_MIN_CHARS = 60
LAYER_MIN_LINES = 2
FALLBACK_OCR_IF_SHORT = True

FAST_SORT_FIRST = True  # Try sort=True first.
HF_ENABLED = True
HF_TOP_RATIO = 0.09
HF_BOTTOM_RATIO = 0.10
HF_MIN_SHARE = 0.6
HF_NORMALIZE_DIGITS = True
HF_OVERDELETE_RATIO = 0.3

HYPHEN_FIX = True
NUMBER_HEAL = True

_NOISE_TOKENS = {"nan", "null", "none", "n/a", "na"}


# -------------------- Backend readiness (LOCAL ONLY) --------------------


def ensure_backend_ready() -> None:
    """
    Ensure the OCR model is ready on the local OpenAI-compatible vLLM endpoint.
    If WARM_EARLY is False, you normally want to call this **only when OCR is required**.
    """
    manage = MANAGE_LOCAL_SERVER  # Keep the local-management default while still honoring env overrides.

    ensure_model_main(
        served_model_name=MODEL_ID,
        base_url=API_ENDPOINT,
        port=VLLM_PORT,
        api_key=API_KEY,
        boot_cmd=BOOT_CMD,
        health_timeout=HEALTH_TIMEOUT,
        poll_interval=POLL_INTERVAL,
        pid_file=PID_FILE,
        log_file=LOG_FILE,
        lock_file=LOCK_FILE,
        manage_local_server=manage,
        enable_reasoning=PARSE_REASONING,
        reasoning_flags=REASONING_BOOT_FLAGS,
        keep_server_on_exit=KEEP_SERVER_ON_EXIT,
    )


# -------------------- Page rendering (for OCR fallback) --------------------


def _render_page_to_image(page: fitz.Page) -> Image.Image:
    t0 = time.time()
    rect = page.rect

    # Compute the theoretical pixel count when rendering at BASE_DPI.
    scale = BASE_DPI / 72.0  # 1 inch = 72 PDF points
    est_w = int(rect.width * scale)
    est_h = int(rect.height * scale)

    # Cap the long edge: fall back to a smaller effective DPI when needed, otherwise keep ratio=1.
    ratio = (
        min(1.0, MAX_LONG_EDGE / max(est_w, est_h)) if max(est_w, est_h) > 0 else 1.0
    )
    eff_dpi = max(1, int(round(BASE_DPI * ratio)))

    # Render directly by DPI (RGB, no alpha channel).
    t1 = time.time()
    pix = page.get_pixmap(dpi=eff_dpi, colorspace=fitz.csRGB, alpha=False)
    t2 = time.time()
    try:
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    finally:
        del pix
    t3 = time.time()
    print(
        f"[TIMER] _render_page_to_image total: {t3 - t0:.3f}s (pixmap: {t2 - t1:.3f}s, tobytes: {t3 - t2:.3f}s)",
        flush=True,
    )
    return img


def _pil_to_data_url(img: Image.Image, fmt: str = "PNG") -> str:
    t0 = time.time()
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
    data_url = f"data:image/{fmt.lower()};base64,{b64}"
    print(
        f"[TIMER] _pil_to_data_url: {time.time()-t0:.3f}s (size={len(b64)} b64 chars)",
        flush=True,
    )
    return data_url


# -------------------- Image helpers --------------------


def _image_to_pdf(image_path: str) -> str:
    frames: List[Image.Image] = []
    with Image.open(image_path) as img:
        for frame in ImageSequence.Iterator(img):
            frames.append(frame.convert("RGB"))
        if not frames:
            frames.append(img.convert("RGB"))

    first, *rest = frames
    fd, tmp_path = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    try:
        first.save(
            tmp_path,
            format="PDF",
            resolution=BASE_DPI,
            save_all=bool(rest),
            append_images=rest,
        )
    finally:
        first.close()
        for frame in rest:
            frame.close()
    return tmp_path


# -------------------- HTTP helpers --------------------


def _headers_json() -> Dict[str, str]:
    h = {"Content-Type": "application/json"}
    if API_KEY:
        h["Authorization"] = f"Bearer {API_KEY}"
    return h


def _post_chat_completions(payload: Dict[str, Any]) -> requests.Response:
    url = f"{API_ENDPOINT}/chat/completions"
    headers = _headers_json()
    t0 = time.time()
    resp = requests.post(
        url, headers=headers, data=json.dumps(payload), timeout=DEFAULT_LLM_TIMEOUT
    )
    print(
        f"[TIMER] _post_chat_completions HTTP roundtrip: {time.time()-t0:.3f}s (status={resp.status_code})",
        flush=True,
    )
    return resp


# -------------------- Qwen3-VL messages & call --------------------


def _build_messages_for_page(
    page_index: int, page_count: int, data_url: str
) -> List[Dict[str, Any]]:
    t0 = time.time()
    # Per Qwen’s OpenAI-compatible guide, **do not use a system message** for Qwen3-VL.

    instr = """You are an OCR → key–value transcriber. Read the page image and return exactly ONE JSON object.

Rules:
- Coverage: capture every readable word/number/symbol from the image (body text, tables, stamps, handwritten notes, footnotes). Traverse the page top→bottom and left→right so nothing is skipped, even if it looks repetitive or unstructured.
- Output JSON ONLY (no prose, no tables, no code fences, no page headers).
- Key certainty: create a key only when the label is unambiguous. If not, set the key name to "" and still output the key–value pair (do not invent keys).
- Values: copy exactly as printed (numbers/units/punctuation/casing). Do not translate proper nouns (company/product/vessel names).
- Units: if any measurement unit appears with a number in the source, include that unit in the value—never omit it.
- Repeats: if the same key appears multiple times, return an array for that key in reading order.
- Uncertain/illegible/ambiguous: set the value to null. Never guess.
- Return the single JSON object only.

"""

    user = {
        "role": "user",
        "content": [
            {"type": "image_url", "image_url": {"url": data_url, "detail": "high"}},
            {"type": "text", "text": instr},
        ],
    }
    print(f"[TIMER] _build_messages_for_page: {time.time()-t0:.3f}s", flush=True)
    return [user]


def _strip_thinking(content: str) -> str:
    t0 = time.time()
    if not content or not REASONING_STRIP_THINK:
        print(f"[TIMER] _strip_thinking (skip): {time.time()-t0:.3f}s", flush=True)
        return content
    # Remove <think>...</think> blocks (Qwen3 Thinking)
    out = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
    print(f"[TIMER] _strip_thinking (regex): {time.time()-t0:.3f}s", flush=True)
    return out


def _collapse_repeats(text: str) -> str:
    """Collapse pathological repeats without changing normal outputs."""
    if not text:
        return text
    # Collapse multiple consecutive occurrences of [illegible]
    if BAN_ILLEGIBLE:
        text = re.sub(rf"(?:\s*{ILLEGIBLE_REGEX}\s*)+", "", text, flags=re.IGNORECASE)
    else:
        text = re.sub(
            rf"(?:\s*{ILLEGIBLE_REGEX}\s*){{2,}}",
            " [illegible] ",
            text,
            flags=re.IGNORECASE,
        )

    # Collapse identical consecutive lines repeated >=3 times
    lines = text.splitlines()
    out_lines: List[str] = []
    i = 0
    while i < len(lines):
        j = i + 1
        while j < len(lines) and lines[j] == lines[i]:
            j += 1
        repeats = j - i
        if repeats >= 3:
            out_lines.append(lines[i])
        else:
            out_lines.extend(lines[i:j])
        i = j
    return "\n".join(out_lines)


def _too_many_illegible(text: str) -> bool:
    if not text:
        return False
    cnt = len(re.findall(ILLEGIBLE_REGEX, text, flags=re.IGNORECASE))
    return cnt >= max(1, STOP_ON_REPEAT)


def _prepare_payload(messages):
    payload = {
        "model": MODEL_ID,
        "messages": messages,
        "temperature": TEMPERATURE,
        "top_p": TOP_P,
        "top_k": TOP_K,
        "min_p": MIN_P,
        "presence_penalty": PRESENCE_PENALTY,
        "frequency_penalty": FREQUENCY_PENALTY,
        "repetition_penalty": REPETITION_PENALTY,
        # "response_format": {"type": "json_object"},
        "chat_template_kwargs": {"enable_thinking": ENABLE_THINKING},
        "stop": STOP_STRINGS or ["\f\n"],
    }
    return payload


def _call_ocr_model_for_image(
    pil_img: Image.Image, page_index: int, page_count: int
) -> str:
    t_total = time.time()

    # Lazy warm-up: only start/check vLLM when OCR work is actually enqueued.
    if not WARM_EARLY:
        t_warm = time.time()
        ensure_backend_ready()
        print(
            f"[TIMER] _call_ocr_model_for_image.ensure_backend_ready (lazy): {time.time()-t_warm:.3f}s",
            flush=True,
        )

    # Prepare the payload.
    t1 = time.time()
    data_url = _pil_to_data_url(pil_img)
    print(
        f"[TIMER] _call_ocr_model_for_image._pil_to_data_url: {time.time()-t1:.3f}s",
        flush=True,
    )

    t2 = time.time()
    messages = _build_messages_for_page(page_index, page_count, data_url)
    print(
        f"[TIMER] _call_ocr_model_for_image._build_messages_for_page: {time.time()-t2:.3f}s",
        flush=True,
    )

    payload = _prepare_payload(messages)
    print(f"[TIMER] _call_ocr_model_for_image.payload_prep: 0.000s", flush=True)

    def _request_once(pay: Dict[str, Any]) -> str:
        t4 = time.time()
        resp = _post_chat_completions(pay)
        print(
            f"[TIMER] _call_ocr_model_for_image._post_chat_completions: {time.time()-t4:.3f}s",
            flush=True,
        )
        t5 = time.time()
        if resp.status_code != 200:
            body = resp.text[:500]
            print(
                f"[TIMER] _call_ocr_model_for_image HTTP error handling: {time.time()-t5:.3f}s",
                flush=True,
            )
            return f"[HTTP {resp.status_code}: {body}]"
        data = resp.json()
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message", {}) or {}
        content = message.get("content", "")
        t6 = time.time()
        if isinstance(content, list):
            parts = []
            for c in content:
                if isinstance(c, dict) and c.get("type") == "text":
                    parts.append(c.get("text", ""))
                elif isinstance(c, str):
                    parts.append(c)
            content = "\n".join([p for p in parts if p])
        print(
            f"[TIMER] _call_ocr_model_for_image.parse_content: {time.time()-t6:.3f}s",
            flush=True,
        )
        t7 = time.time()
        if isinstance(content, str):
            content = _strip_thinking(content)
            content = _collapse_repeats(content)
        print(
            f"[TIMER] _call_ocr_model_for_image._strip+sanitize: {time.time()-t7:.3f}s",
            flush=True,
        )
        return (content or "").strip()

    # First attempt
    text = _request_once(payload)

    # Optional retry with stronger anti-repeat if we detect pathological repetition
    if RETRY_ON_REPEAT and _too_many_illegible(text):
        _debug(
            "[OCR] Detected excessive '[illegible]' repeats — retrying with stronger anti-repeat settings."
        )
        payload_retry = dict(payload)
        payload_retry["presence_penalty"] = (
            float(payload_retry.get("presence_penalty", 0.0)) + 0.5
        )
        payload_retry["repetition_penalty"] = (
            float(payload_retry.get("repetition_penalty", 1.0)) + 0.1
        )
        payload_retry["top_p"] = min(0.95, float(payload_retry.get("top_p", 1.0)) + 0.1)
        payload_retry["no_repeat_ngram_size"] = max(
            int(payload.get("no_repeat_ngram_size", 0) or 0), 4
        )
        text = _request_once(payload_retry)

    print(
        f"[TIMER] _call_ocr_model_for_image total: {time.time()-t_total:.3f}s",
        flush=True,
    )
    return text


# -------------------- Text-layer helpers (fast path) --------------------


def _strip_control_chars(s: str) -> str:
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s or "")


def _clean_text(text: str) -> str:
    if not text:
        return ""
    out: List[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        toks = [
            t for t in s.split() if t.strip() and t.strip().lower() not in _NOISE_TOKENS
        ]
        s2 = " ".join(toks).strip()
        if s2:
            out.append(s2)
    return "\n".join(out)


def _too_weak_layer(s: str) -> bool:
    if not s:
        return True
    n_chars = len(s)
    n_lines = s.count("\n") + 1
    return (n_chars < LAYER_MIN_CHARS) or (n_lines < LAYER_MIN_LINES)


def _extract_words(page: fitz.Page, textpage: Optional[fitz.TextPage] = None):
    items = (textpage.extractWORDS() if textpage else page.get_text("words")) or []
    out = []
    for x0, y0, x1, y1, txt, *_ in items:
        if txt:
            out.append({"x0": x0, "y0": y0, "x1": x1, "y1": y1, "text": txt})
    return out


def _adaptive_y_tol(words) -> float:
    hs = [(w["y1"] - w["y0"]) for w in words if "y1" in w and "y0" in w]
    if not hs:
        return 2.0
    return max(2.0, 0.35 * float(median(hs)))


def _group_lines(words, y_tol: float):
    if not words:
        return []
    words = sorted(words, key=lambda w: (w["y0"], w["x0"]))
    lines, cur = [], []

    def midy(w):
        return (w["y0"] + w["y1"]) / 2.0

    for w in words:
        if not cur:
            cur = [w]
            continue
        if abs(midy(w) - midy(cur[-1])) <= y_tol:
            cur.append(w)
        else:
            lines.append(sorted(cur, key=lambda x: x["x0"]))
            cur = [w]
    if cur:
        lines.append(sorted(cur, key=lambda x: x["x0"]))
    return lines


def _lines_to_text(lines):
    out = []
    for line in lines:
        y_mid = sum((w["y0"] + w["y1"]) / 2.0 for w in line) / max(1, len(line))
        txt = " ".join(w["text"] for w in line if w["text"]).strip()
        txt = _clean_text(txt)
        if txt:
            out.append((y_mid, txt))
    return out


def _normalize_for_compare(s: str, strip_digits: bool = False) -> str:
    s2 = re.sub(r"\s+", " ", (s or "").strip().lower())
    return re.sub(r"\d+", "#", s2) if strip_digits else s2


def _collect_hf_repeats(pdf_path: str):
    """Collect cross-page repeating header/footer lines plus per-page boundaries."""
    if not HF_ENABLED:
        return set(), set(), {}
    header_counter: Dict[str, int] = {}
    footer_counter: Dict[str, int] = {}
    page_bounds: Dict[int, Tuple[float, float]] = {}
    try:
        with fitz.open(pdf_path) as doc:
            for i in range(doc.page_count):
                p = doc[i]
                H = float(p.rect.height)
                top_y = H * HF_TOP_RATIO
                bot_y = H - H * HF_BOTTOM_RATIO
                page_bounds[i] = (top_y, bot_y)
                tp = p.get_textpage()
                words = _extract_words(p, tp)
                y_tol = _adaptive_y_tol(words)
                lines = _group_lines(words, y_tol)
                lines_xy = _lines_to_text(lines)
                for y, t in lines_xy:
                    key = _normalize_for_compare(t, HF_NORMALIZE_DIGITS)
                    if y <= top_y:
                        header_counter[key] = header_counter.get(key, 0) + 1
                    if y >= bot_y:
                        footer_counter[key] = footer_counter.get(key, 0) + 1
        need = max(2, int(HF_MIN_SHARE * max(1, len(page_bounds))))
        header_set = {k for k, c in header_counter.items() if c >= need}
        footer_set = {k for k, c in footer_counter.items() if c >= need}
        return header_set, footer_set, page_bounds
    except Exception:
        return set(), set(), {}


def _filter_hf(lines_xy, top_y, bot_y, header_set, footer_set):
    if not HF_ENABLED or not (header_set or footer_set):
        return lines_xy
    out = []
    for y, t in lines_xy:
        nt = _normalize_for_compare(t, HF_NORMALIZE_DIGITS)
        if y <= top_y and nt in header_set:
            continue
        if y >= bot_y and nt in footer_set:
            continue
        out.append((y, t))
    return out


def _hyphen_and_number_heal(line_texts):
    if not line_texts:
        return []
    out: List[str] = []
    i = 0
    while i < len(line_texts):
        cur = line_texts[i]
        if HYPHEN_FIX and cur.endswith("-") and i + 1 < len(line_texts):
            nxt = line_texts[i + 1]
            if re.match(r"^[A-Za-z].*", nxt):
                out.append(cur[:-1] + nxt)
                i += 2
                continue
        out.append(cur)
        i += 1
    if NUMBER_HEAL:
        out = [re.sub(r"(?<=\d)\s+(?=\d{3}(\D|$))", "", s) for s in out]
    return out


def _extract_textlayer_or_empty(
    page: fitz.Page,
    tp: fitz.TextPage,
    page_index: int,
    page_count: int,
    header_set: Optional[set],
    footer_set: Optional[set],
    page_h_bounds: Optional[Dict[int, Tuple[float, float]]],
) -> Tuple[str, str]:
    """
    Return (text, origin) using only the PDF text layer—no rendering or model calls.
    origin is one of "layer_sort", "layer_reflow", "layer_plain", or "" on failure.
    """
    # ---------- 1) Fast path: sort=True ----------
    if FAST_SORT_FIRST and not (header_set or footer_set):
        try:
            t = tp.extractTEXT(sort=True) or ""
            t = _clean_text(_strip_control_chars(t))
            if not _too_weak_layer(t):
                return t, "layer_sort"
        except Exception:
            pass

    # ---------- 2) Reflow-lite: words → lines → hf filter ----------
    try:
        words = _extract_words(page, tp)
        if words:
            y_tol = _adaptive_y_tol(words)
            lines = _group_lines(words, y_tol)
            lines_xy = _lines_to_text(lines)
            rect = page.rect
            top_y, bot_y = (page_h_bounds or {}).get(
                page_index,
                (
                    rect.height * HF_TOP_RATIO,
                    rect.height - rect.height * HF_BOTTOM_RATIO,
                ),
            )
            before = list(lines_xy)
            lines_xy = _filter_hf(
                lines_xy, top_y, bot_y, header_set or set(), footer_set or set()
            )
            # Over-removal guard: revert the filter if too much content was dropped.
            if before and (len(lines_xy) / len(before) < (1.0 - HF_OVERDELETE_RATIO)):
                lines_xy = before
            lines_xy.sort(key=lambda x: x[0])
            lines_text = _hyphen_and_number_heal([t for _, t in lines_xy])
            t2 = "\n".join(lines_text).strip()
            if t2:
                return t2, "layer_reflow"
    except Exception:
        pass

    # ---------- 3) Plain: sort=False + coordinate filtering when HF is enabled ----------
    try:
        t = tp.extractTEXT(sort=False) or ""
        t = _clean_text(_strip_control_chars(t))
        if t and HF_ENABLED and (header_set or footer_set):
            words = _extract_words(page, tp)
            y_tol = _adaptive_y_tol(words)
            lines = _group_lines(words, y_tol)
            lines_xy = _lines_to_text(lines)
            rect = page.rect
            top_y, bot_y = (page_h_bounds or {}).get(
                page_index,
                (
                    rect.height * HF_TOP_RATIO,
                    rect.height - rect.height * HF_BOTTOM_RATIO,
                ),
            )
            lines_xy = _filter_hf(
                lines_xy, top_y, bot_y, header_set or set(), footer_set or set()
            )
            t = "\n".join(
                [txt for _, txt in sorted(lines_xy, key=lambda x: x[0])]
            ).strip()
        if t:
            return t, "layer_plain"
    except Exception:
        pass

    return "", ""


# -------------------- Per-page extraction --------------------


def _extract_single_page(
    pdf_path: str,
    page_index: int,
    page_count: Optional[int] = None,
    header_override: Optional[str] = None,
    header_set: Optional[set] = None,
    footer_set: Optional[set] = None,
    page_h_bounds: Optional[Dict[int, Tuple[float, float]]] = None,
) -> str:
    """
    Extract a single page with an optional header_override.
    - page_index/page_count typically represent the global index within the currently opened PDF.
    - When reading from a merged “mega PDF,” header_override allows injecting the source page number/total to keep legacy formatting.
    All pages are rasterized and sent through the VLM OCR; PDF text layers are ignored.
    """
    _ = (header_set, footer_set, page_h_bounds)  # Unused; kept for API compatibility.
    t_total = time.time()
    t0 = time.time()
    with fitz.open(pdf_path) as doc:
        if page_count is None:
            page_count = doc.page_count
        page = doc[page_index]
        print(
            f"[TIMER] _extract_single_page.open_and_index: {time.time()-t0:.3f}s",
            flush=True,
        )

        t1 = time.time()
        img = _render_page_to_image(page)
        print(
            f"[TIMER] _extract_single_page.render_page: {time.time()-t1:.3f}s",
            flush=True,
        )

    t2 = time.time()
    text = _call_ocr_model_for_image(img, page_index, page_count)
    used_vlm = True
    print(
        f"[TIMER] _extract_single_page.model_call: {time.time()-t2:.3f}s",
        flush=True,
    )

    # Allow overriding the header to stay backward compatible with the previous format.
    if header_override is not None:
        header = f"{header_override}\n"
    else:
        header = f"Page {page_index + 1}/{page_count}\n"

    result = f"{header}{text}".strip()
    print(
        f"[TIMER] _extract_single_page total (page {page_index+1}/{page_count}, vlm={used_vlm}): {time.time()-t_total:.3f}s",
        flush=True,
    )
    return result


# -------------------- Public API --------------------


def pdf_to_text(
    pdf_path: str,
    *,
    reflow: bool = True,  # kept for API compatibility; unused
    kv_spec: Optional[Dict[str, Any]] = None,  # kept for API compatibility; unused
) -> str:
    t_total = time.time()
    if not pdf_path or not os.path.exists(pdf_path):
        print(
            f"[TIMER] pdf_to_text early-exit (path missing): {time.time()-t_total:.3f}s",
            flush=True,
        )
        return ""

    with fitz.open(pdf_path) as _doc_probe:
        n_pages = _doc_probe.page_count
    print(
        f"[TIMER] pdf_to_text.probe_pages: {time.time()-t_total:.3f}s (pages={n_pages})",
        flush=True,
    )

    # Optional: prewarm vLLM ahead of time when explicitly requested.
    if WARM_EARLY:
        t1 = time.time()
        ensure_backend_ready()
        print(
            f"[TIMER] pdf_to_text.ensure_backend_ready: {time.time()-t1:.3f}s",
            flush=True,
        )

    # Max pages processed at once (see MAX_PARALLEL_PAGES), regardless of total pages or CPU
    max_workers = min(n_pages, MAX_PARALLEL_PAGES)

    parts: List[Optional[str]] = [None] * n_pages

    t3 = time.time()
    with ProcessPoolExecutor(max_workers=max_workers) as ex:
        futures = {
            ex.submit(_extract_single_page, pdf_path, i, n_pages): i
            for i in range(n_pages)
        }
        for fut in as_completed(futures):
            idx = futures[fut]
            parts[idx] = fut.result()

    print(
        f"[TIMER] pdf_to_text.parallel_pages: {time.time()-t3:.3f}s (workers={max_workers})",
        flush=True,
    )

    result = PAGE_SEP.join([p for p in parts if p is not None]).strip()
    print(f"[TIMER] pdf_to_text total: {time.time()-t_total:.3f}s", flush=True)
    return result


# =============== Merge into a global-page PDF, process in parallel, and map results back ===============


def merge_pdfs_with_manifest(pdf_paths: List[str], out_path: Optional[str] = None):
    """
    Merge multiple PDFs into one and return (merged_pdf_path, manifest).
    manifest is a List[Dict] describing which source file and page each merged page came from.
    """
    out_doc = fitz.open()
    manifest: List[Dict[str, Any]] = []
    global_index = 0

    for p in pdf_paths:
        abs_p = os.path.abspath(p)
        with fitz.open(abs_p) as src:
            src_n = src.page_count
            # Record manifest entries first (merge order follows insertion order) before inserting.
            for i in range(src_n):
                manifest.append(
                    {
                        "global_index": global_index,  # 0-based index within the merged PDF.
                        "src_path": abs_p,  # Absolute path of the source PDF.
                        "src_index": i,  # 0-based page index inside the source.
                        "src_page_count": src_n,  # Total page count of the source PDF.
                    }
                )
                global_index += 1
            out_doc.insert_pdf(src)

    if out_path is None:
        fd, out_path = tempfile.mkstemp(suffix=".pdf")
        os.close(fd)
    out_doc.save(out_path)
    out_doc.close()
    return out_path, manifest


def pdfs_to_text(pdf_paths, *, max_workers=None):
    """
    New design: merge every PDF (and images converted to PDF) into a single “mega PDF,”
    process pages in global order with parallel workers, and stitch page results back to
    the originating files joined via PAGE_SEP.
    Preserve the legacy interface/return value of {attachment_abs_path: OCR text}.
    """
    t_total = time.time()
    out: Dict[str, str] = {}
    temp_pdf_paths: List[str] = []
    conversion_errors: Dict[str, str] = {}

    try:
        # 1) Filter valid paths and normalize them to absolutes; convert images to PDF first.
        jobs: List[Dict[str, str]] = []
        for p in pdf_paths or []:
            if not (isinstance(p, str) and os.path.exists(p)):
                continue
            original_abs = os.path.abspath(p)
            ext = os.path.splitext(original_abs)[1].lower()
            if ext == ".pdf":
                jobs.append({"original": original_abs, "working": original_abs})
            elif ext in IMAGE_EXTENSIONS:
                try:
                    converted = _image_to_pdf(original_abs)
                except Exception as exc:
                    conversion_errors[original_abs] = (
                        f"[Image → PDF failed: {type(exc).__name__}: {exc}]"
                    )
                    continue
                temp_pdf_paths.append(converted)
                jobs.append(
                    {"original": original_abs, "working": os.path.abspath(converted)}
                )
            else:
                continue

        if not jobs:
            return conversion_errors

        # 2) Optionally warm the backend in the parent to avoid child cold-start; disabled by default.
        if WARM_EARLY:
            t0 = time.time()
            ensure_backend_ready()
            print(
                f"[TIMER] pdfs_to_text.ensure_backend_ready: {time.time()-t0:.3f}s",
                flush=True,
            )

        working_paths = [job["working"] for job in jobs]

        # 3) Merge all PDFs to produce merged.pdf + manifest.
        merged_pdf_path, manifest = merge_pdfs_with_manifest(
            working_paths, out_path=None
        )
        alias_map = {job["working"]: job["original"] for job in jobs}
        for entry in manifest:
            src = entry.get("src_path")
            if src in alias_map:
                entry["src_path"] = alias_map[src]

        total_pages = len(manifest)
        print(
            f"[TIMER] pdfs_to_text.merge_and_manifest: pages={total_pages}", flush=True
        )

        # 4) Prepare buckets per source file to preserve original page order.
        per_file_page_counts: Dict[str, int] = {}
        per_file_parts: Dict[str, List[Optional[str]]] = {}
        for entry in manifest:
            sp = entry["src_path"]
            pc = entry["src_page_count"]
            per_file_page_counts[sp] = pc
            if sp not in per_file_parts:
                per_file_parts[sp] = [None] * pc

        # 5) Run page-level parallelism (upper-bound via MAX_PARALLEL_PAGES/max_workers).
        worker_cap = (
            MAX_PARALLEL_PAGES
            if max_workers is None
            else min(MAX_PARALLEL_PAGES, max_workers)
        )
        effective_workers = min(worker_cap, total_pages)
        with ProcessPoolExecutor(max_workers=effective_workers) as ex:
            fut2meta = {}
            for entry in manifest:
                gi = entry["global_index"]  # Global page index after merging.
                sp = entry["src_path"]  # Source file path (mapped back to the attachment).
                si = entry["src_index"]  # 0-based index inside the source.
                spc = entry["src_page_count"]  # Total page count of the source file.

                # Override the header with "source page/total" to match historical output.
                header_override = f"Page {si + 1}/{spc}"
                fut = ex.submit(
                    _extract_single_page,
                    merged_pdf_path,
                    gi,
                    total_pages,  # For logging only.
                    header_override,
                )
                fut2meta[fut] = (sp, si)

            for fut in as_completed(fut2meta):
                sp, si = fut2meta[fut]
                try:
                    page_text = fut.result()
                except Exception as e:
                    page_text = f"[ERROR] {e}"
                per_file_parts[sp][si] = page_text

        # 6) Assemble each source file's text in source-page order while respecting PAGE_SEP.
        remaining_tokens = GLOBAL_OCR_TOKEN_LIMIT
        for sp, parts in per_file_parts.items():
            joined = PAGE_SEP.join([p for p in parts if p is not None]).strip()
            if not joined:
                out[sp] = joined
                continue

            if remaining_tokens <= 0:
                out[sp] = GLOBAL_OCR_SKIP_NOTE
                continue

            tokens = _rough_token_count(joined)
            if tokens <= remaining_tokens:
                out[sp] = joined
                remaining_tokens -= tokens
            else:
                trimmed_text, _ = _trim_text_to_token_limit(joined, remaining_tokens)
                trimmed_text = trimmed_text.rstrip()
                if trimmed_text and not trimmed_text.endswith("\n"):
                    trimmed_text += "\n"
                if trimmed_text:
                    trimmed_text += GLOBAL_OCR_TRUNCATION_NOTE
                else:
                    trimmed_text = GLOBAL_OCR_TRUNCATION_NOTE
                out[sp] = trimmed_text
                remaining_tokens = 0

        # 7) Optionally clean up the temporary merged PDF.
        try:
            os.remove(merged_pdf_path)
        except Exception:
            pass

        print(
            f"[TIMER] pdfs_to_text total: {time.time()-t_total:.3f}s (workers={effective_workers}, files={len(jobs)}, pages={total_pages})",
            flush=True,
        )
        if conversion_errors:
            out.update(conversion_errors)
        return out
    finally:
        for tmp in temp_pdf_paths:
            try:
                os.remove(tmp)
            except OSError:
                pass


# =============== Legacy helper: sequential per-page processing for a single PDF ===============


def _process_one_pdf_sequential(pdf_path: str) -> str:
    """
    Sequential page-by-page processing for a single PDF (kept for callers that still need it;
    pdfs_to_text no longer uses this helper).
    """
    t_total = time.time()
    if not pdf_path or not os.path.exists(pdf_path):
        return ""
    with fitz.open(pdf_path) as doc:
        n_pages = doc.page_count
        parts: List[str] = []
        max_workers = MAX_PARALLEL_PAGES  # cap concurrent pages consistently

        # Process pages with the shared concurrency cap
        with ProcessPoolExecutor(max_workers=max_workers) as ex:
            futures = {
                ex.submit(_extract_single_page, pdf_path, i, n_pages): i
                for i in range(n_pages)
            }
            for fut in as_completed(futures):
                idx = futures[fut]
                parts.append(fut.result())

    result = PAGE_SEP.join(parts).strip()
    print(
        f"[TIMER] _process_one_pdf_sequential total: {time.time()-t_total:.3f}s",
        flush=True,
    )
    return result
