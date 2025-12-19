# -*- coding: utf-8 -*-
"""
Frontend for Module 3 (Gradio):
- Upload files → call backend.run_pipeline
- Show Verification Markdown and merged ATTACHMENTS_BLOCK
"""
import gradio as gr
from pathlib import Path
import sys
import re

FILE_DIR = Path(__file__).resolve().parent
PROJ_ROOT = FILE_DIR.parent
if str(PROJ_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJ_ROOT))

from backend.module3_backend import run_pipeline

CSS = """
/* Make the attachments preview scrollable for full context */
#attachments_preview textarea {
  height: 420px !important;
  max-height: 420px !important;
  overflow: auto !important;
  white-space: pre-wrap;
}
"""

_TRUNCATION_PROGRESS_NOTE_RE: re.Pattern[str] = re.compile(
    r"^\s*> \*\*Note:\*\* Due to [^\n]*\n\n",
    re.DOTALL,
)


def _strip_truncation_progress_note(md: str) -> str:
    """
    Hide backend truncation progress notes like:
    - '> **Note:** Due to ..., Stopped at File ... Unprocessed files/pages: ...'

    Keep the truncation mechanism; only suppress this UI-facing note.
    """
    if not md:
        return md
    if "> **Note:** Due to " not in md:
        return md
    return _TRUNCATION_PROGRESS_NOTE_RE.sub("", md, count=1).lstrip()


with gr.Blocks(css=CSS) as demo:
    gr.HTML("<h1 style='text-align:center;margin:0;'>Module 3 - DGD Cross-Document Consistency Check</h1>")

    with gr.Row():
        inp_files = gr.File(
            label=(
                "Attachments (upload all related files; supports PDF, images (PNG/JPG/JPEG), "
                "CSV/Excel/TXT; multiple)"
            ),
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
        btn_run = gr.Button("Run Check", variant="primary")

    with gr.Row():
        gr.HTML("<div class='section-title' style='font-weight:600;margin:8px 0 6px;'>Verification Output</div>")
    reply_box = gr.Markdown(value="")
    with gr.Column(visible=False) as translated_section:
        gr.HTML("<div class='section-title' style='font-weight:600;margin:8px 0 6px;'>Japanese Translation</div>")
        translated_box = gr.Textbox(
            label="",
            value="",
            lines=16,
            show_copy_button=True,
            show_label=False,
        )

    with gr.Accordion("Input (OCR_TEXT used in prompt)", open=True):
        attachments_preview = gr.Textbox(
            label="ATTACHMENTS_BLOCK",
            value="",
            lines=18,
            show_copy_button=True,
            interactive=False,
            placeholder="The merged (and optionally cleaned) attachments text fed into the model will appear here.",
            elem_id="attachments_preview",
        )

    def on_run_files(files):
        reply_text, attachments_block, translated_reply = run_pipeline("", files)
        reply_text = _strip_truncation_progress_note(reply_text or "")
        translated_value = (translated_reply or "").strip()
        translated_section_update = gr.update(visible=False)
        if translated_value:
            translated_section_update = gr.update(visible=True)
        return reply_text, translated_value, translated_section_update, attachments_block

    btn_run.click(
        on_run_files,
        inputs=[inp_files],
        outputs=[reply_box, translated_box, translated_section, attachments_preview],
    )

if __name__ == "__main__":
    demo.launch()
