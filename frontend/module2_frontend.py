# -*- coding: utf-8 -*-
"""
Frontend for Module 2 (Gradio):
- Upload files → call backend.run_pipeline
- Show audit Markdown and cleaned OCR_TEXT (used in prompt)
- Keeps the original English UI/labels unchanged
- Frontend display trims output to only the portion AFTER 'think'
- Added: Advanced runtime options to match backend parameters
"""
import gradio as gr
from pathlib import Path
import sys
import re

FILE_DIR = Path(__file__).resolve().parent
PROJ_ROOT = FILE_DIR.parent
if str(PROJ_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJ_ROOT))

from backend.module2_backend import run_pipeline  # fixed SiliconFlow 14B backend
from util.tool_function.post_with_retry import LLM_ERROR_PREFIX


# from backend.module2_backend_without_truncated import run_pipeline

CSS = """
.reply-wrap { border:1px solid #e5e7eb; border-radius:8px; padding:10px; background:#fff; }
"""


def _after_think(text: str) -> str:
    """
    Return only the portion of `text` after the 'think' section.

    Heuristics handled:
    1) XML-like tags: <think> ... </think>  → return content after </think>
    2) Section header: 'think:' (case-insensitive, incl. fullwidth colon) → return content after it
    3) Fallback: first occurrence of 'think' (case-insensitive) → return content after it
    If no 'think' marker is found, return text unchanged.
    """
    if not text:
        return text

    lower = text.lower()

    # Case 1: explicit tags
    start_tag = "<think>"
    end_tag = "</think>"
    if start_tag in lower and end_tag in lower:
        end_idx = lower.find(end_tag) + len(end_tag)
        return text[end_idx:].lstrip()

    # Case 2: 'think:' or 'think：'
    for marker in ("think:", "think："):
        pos = lower.find(marker)
        if pos != -1:
            return text[pos + len(marker) :].lstrip()

    # Case 3: bare 'think'
    pos = lower.find("think")
    if pos != -1:
        return text[pos + len("think") :].lstrip()

    return text


def _none_if_blank(v):
    if v is None:
        return None
    if isinstance(v, str) and v.strip() == "":
        return None
    return v


def _is_error_text(s: str) -> bool:
    """Detect backend error-string patterns from _request_chat."""
    if not s:
        return False
    s = s.strip()
    return s.startswith(LLM_ERROR_PREFIX)

_TRUNCATION_PROGRESS_NOTE_RE: re.Pattern[str] = re.compile(
    r"^\s*> \*\*Note:\*\* Due to [^\n]*\n\n",
    re.DOTALL,
)


def _strip_truncation_progress_note(md: str) -> str:
    """
    Hide backend truncation progress notes like:
    - '> **Note:** Due to ..., this run only processed up to Page N...'

    Keep the truncation mechanism; only suppress this UI-facing note.
    """
    if not md:
        return md
    if "> **Note:** Due to " not in md:
        return md
    return _TRUNCATION_PROGRESS_NOTE_RE.sub("", md, count=1).lstrip()


with gr.Blocks(title="Customs Docs OCR Audit", css=CSS) as demo:
    gr.HTML("<h1 style='text-align:center;margin:0;'>Module 2 - Completeness & Cross-Checks</h1>")

    with gr.Row():
        inp_files = gr.File(
            label="Upload attachments (PDF, images (PNG/JPG/JPEG), CSV/Excel/TXT; multiple allowed)",
            file_types=[
                ".pdf",
                ".png",
                ".jpg",
                ".jpeg",
                ".bmp",
                ".tif",
                ".tiff",
                ".webp",
                ".gif",
                ".csv",
                ".xlsx",
                ".xls",
                ".txt",
            ],
            type="filepath",  # keep your original behavior (paths)
            file_count="multiple",
        )

    # ===== Removed: Advanced (LLM/Runtime Options) UI =====

    # Invisible defaults to keep callback signature unchanged
    fld_max_chars = gr.State(None)
    fld_temperature = gr.State(0.0)
    fld_timeout = gr.State(120)
    fld_base_url = gr.State("")
    fld_model_name = gr.State("")
    fld_api_key = gr.State("")

    btn_run = gr.Button("Run", variant="primary")

    # Audit result
    gr.HTML("<div class='reply-wrap'>Output (Markdown):</div>")
    out_md = gr.Markdown(value="(Click “Run” to see results here.)")

    # Cleaned OCR_TEXT preview (used in prompt)
    with gr.Accordion("Input (OCR_TEXT used in prompt)", open=True):
        clean_preview = gr.Textbox(
            label="CLEANED_OCR_TEXT",
            value="",
            lines=20,
            show_copy_button=True,
            interactive=False,
            placeholder="SiliconFlow-cleaned text will appear here. It still contains the 'Page N:' and '[File: …]' headers, but the body should be tidier.",
        )

    def on_run(files, max_chars, temperature, timeout, base_url, model_name, api_key):
        # Normalize optional params
        base_url = _none_if_blank(base_url)
        model_name = _none_if_blank(model_name)
        api_key = _none_if_blank(api_key)

        # Convert numeric types
        max_chars_int = None
        if max_chars is not None:
            try:
                max_chars_int = int(max_chars)
            except Exception:
                max_chars_int = None

        timeout_int = None
        if timeout is not None:
            try:
                timeout_int = int(timeout)
            except Exception:
                timeout_int = 120

        temperature_f = 0.0
        if temperature is not None:
            try:
                temperature_f = float(temperature)
            except Exception:
                temperature_f = 0.0

        # Call backend
        md, cleaned_text, _raw_text = run_pipeline(
            files=files or [],
            model_name=model_name,
            base_url=base_url,
            api_key=api_key,
            max_chars=max_chars_int,
            timeout=timeout_int if timeout_int is not None else 120,
            temperature=temperature_f,
        )

        # Post-process (only show AFTER 'think')
        md_shown = _strip_truncation_progress_note(_after_think(md or ""))
        cleaned_shown = _after_think(cleaned_text or "")

        # Soft warnings (do not change your labels, only append info)
        warnings = []
        if _is_error_text(md or ""):
            warnings.append("> **Note:** Audit generation encountered an error, showing raw output above.")
        if "[TRUNCATED]" in (cleaned_text or ""):
            warnings.append("> **Warning:** OCR text was truncated due to `max_chars` limit.")

        if warnings:
            md_shown = (md_shown or "") + "\n\n" + "\n".join(warnings)

        return md_shown, cleaned_shown

    btn_run.click(
        on_run,
        inputs=[
            inp_files,
            fld_max_chars,
            fld_temperature,
            fld_timeout,
            fld_base_url,
            fld_model_name,
            fld_api_key,
        ],
        outputs=[out_md, clean_preview],  # (audit_md, cleaned)
    )

if __name__ == "__main__":
    demo.launch()
