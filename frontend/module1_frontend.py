# -*- coding: utf-8 -*-
# Frontend: keep original English UI for Email Reply.
# Display fields are driven directly by backend.run_pipeline outputs:
#   reply_text, reasoning, intent -> Should Reply (Yes/No/N/A), language, translated_reply (optional)

import gradio as gr
from pathlib import Path
import sys
from typing import Any, Iterable

FILE_DIR = Path(__file__).resolve().parent
PROJ_ROOT = FILE_DIR.parent
if str(PROJ_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJ_ROOT))

from backend.module1_backend import run_pipeline  # unified pipeline

CSS = """
.section-title {
  font-size: 1rem;
  font-weight: 600;
  margin: 8px 0 6px;
  line-height: 1.2;
  display: inline-block;
}
"""


def _intent_to_display(v: Any) -> str:
    """Map backend intent to Yes/No/N/A."""
    if v is None:
        return "N/A"
    s = str(v).strip().lower()
    yes_set = {"1", "yes", "y", "true", "reply", "should_reply", "positive", "respond"}
    no_set = {
        "0",
        "no",
        "n",
        "false",
        "negative",
        "do_not_reply",
        "dont_reply",
        "don't_reply",
    }
    if s in yes_set:
        return "Yes"
    if s in no_set:
        return "No"
    return "N/A"


def _safe_get(seq: Iterable, idx: int, default=None):
    try:
        return list(seq)[idx]
    except Exception:
        return default


def on_run(text, files):
    # 1) Call unified backend
    result = run_pipeline(text, files)

    # 2) Parse results (compatible with 2-tuple, 4-tuple, or 5-tuple)
    reply_text = ""
    reasoning_text = ""
    intent = None
    language = None
    translated_text = ""

    if isinstance(result, (list, tuple)):
        reply_text = _safe_get(result, 0, "") or ""
        reasoning_text = _safe_get(result, 1, "") or ""
        intent = _safe_get(result, 2, None)
        language = _safe_get(result, 3, None)
        translated_text = _safe_get(result, 4, "") or ""
    else:
        # Extremely defensive: if backend returned a plain string, treat it as reply
        reply_text = str(result or "")

    # 3) Display-only fields from backend variables
    should_reply_display = _intent_to_display(intent)
    lang_display = (str(language).strip() if language else "") or "N/A"

    # 4) Translated reply visibility (only show when non-empty and different)
    translated_section_update = gr.update(visible=False)
    if (
        translated_text
        and translated_text.strip()
        and translated_text.strip() != (reply_text or "").strip()
    ):
        translated_section_update = gr.update(visible=True)

    return (
        reply_text,  # original reply
        reasoning_text,  # reasoning summary
        should_reply_display,  # Should Reply (Yes/No/N/A)
        lang_display,  # Language
        translated_text,  # translated reply (if any)
        translated_section_update,  # toggle translated section visibility
    )


with gr.Blocks(title="Email Reply", css=CSS) as demo:
    gr.HTML("<h1 style='text-align:center;margin:0;'>Module 1 - Email Reply</h1>")

    with gr.Row():
        inp_text = gr.Textbox(
            lines=8,
            label="Text (required)",
            placeholder="Paste/type the email body",
        )
        inp_files = gr.File(
            label="Attachments (PDF, images (PNG/JPG/JPEG), CSV/Excel/TXT; optional, multiple)",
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
            type="filepath",
            file_count="multiple",
        )

    with gr.Row():
        btn_run = gr.Button("Run", variant="primary")

    # ---- Display-only fields ----
    should_reply_box = gr.Textbox(
        label="Should Reply",
        value="",
        interactive=False,
    )
    language_box = gr.Textbox(
        label="Language",
        value="",
        interactive=False,
    )

    # Original reply (with title)
    with gr.Row():
        gr.HTML("<div class='section-title'>AI-generated email reply</div>")
    reply_box = gr.Textbox(
        label="",
        value="",
        lines=16,
        show_copy_button=True,
        show_label=False,
    )

    # Translated reply (no title), directly under original reply and before Reasoning summary
    with gr.Column(visible=False) as translated_section:
        translated_reply_box = gr.Textbox(
            label="",
            value="",
            lines=16,
            show_copy_button=True,
            show_label=False,
        )

    # Reasoning summary
    reasoning_box = gr.Textbox(
        label="Reasoning summary",
        value="",
        lines=8,
        show_copy_button=True,
    )

    # Bind callbacks (include translated section & box in outputs)
    btn_run.click(
        on_run,
        inputs=[inp_text, inp_files],
        outputs=[
            reply_box,  # original
            reasoning_box,
            should_reply_box,  # Yes/No/N/A
            language_box,
            translated_reply_box,  # translated (if any)
            translated_section,  # visibility toggle
        ],
    )


if __name__ == "__main__":
    demo.launch()
