# Intelligent Email and Document Assistant

This repository implements a multi‑module text/attachment processing system for internal use in cross‑border logistics. Overall, it exposes unified `/module1~3` Gradio pages and `/api/module*/run` REST endpoints via FastAPI, backed by in‑house OCR, attachment parsing, and vLLM inference pipelines.

## Customer Requirements

See `Customer Requirements.md` for scoped requirements per module.

## Module Functions

- **Module 1 - Email Reply**: Performs language detection, attachment OCR/structured parsing, and intent recognition to generate fields such as `reply_text`, `reasoning`, `should_reply`, `language`, and `translated_reply`. When needed, it triggers `module1_reply_translation` to output a target‑language copy.
- **Module 2 - Customs Docs OCR Audit**: Organizes OCR results into page‑level text segments. Based on `module2_prompt`, it calls the LLM to generate a Markdown audit report and outputs `CLEANED_OCR_TEXT` for manual cross‑checking.
- **Module 3 - DGD Consistency Check**: Re‑paginates multiple attachments, controls context length, and then calls the same vLLM service as Module 2 to perform cross‑language consistency checks, while also producing a Japanese translation.
- **Unified frontend–backend mechanism**: The FastAPI application handles queuing, access control, and file upload; the Gradio frontend provides browser interaction, and the REST endpoints are used for system‑to‑system integration.

## Code Structure

- `backend/`: Module inference pipelines.
  - `module1_backend.py`: Integrates language detection (`module1_language_detection.py`), intent recognition (`module1_intent_detection.py`), entity extraction and reply generation (`module1_email_reply.py`), and translation (`module1_reply_translation.py`), and parses attachments via `util.attachment.files_to_text`.
  - `module2_backend.py`, `module3_backend.py`: Handle document audit and DGD validation. They share logic for page‑level token estimation, context truncation, model retries, and `_extract_think_and_reply` post‑processing, and manage vLLM via `util.tool_function.vllm_manager.ensure_model_main`.
- `frontend/`: `module1_frontend.py`, `module2_frontend.py`, and `module3_frontend.py` define the Gradio Blocks UI, field mappings, and button callbacks.
- `gradio_api/`: FastAPI layer.
  - `app.py`: Loads the three Gradio apps, implements file upload caching, exposes the `/health` and `/api` routes, and applies CORS and queuing settings.
  - `security.py`, `settings.py`: Handle Basic Auth, API Key validation, and parsing of `project_settings.json`.
- `util/`: Common components.
  - `attachment/attachment.py`: Unified attachment entry point. Images/PDFs go through `ocr/ocr_pdf.py`; spreadsheets/CSV/TXT are converted into TSV + schema and then passed to the local vLLM for JSON extraction.
  - `prompt/`: Modular system prompts.
  - `tool_function/`: Includes `vllm_manager.py` (local model process management), `post_with_retry.py` (OpenAI/vLLM client with retries), `pipeline_lock.py` (serialized execution), `tempdirs.py`, `model_paths.py`, `extract_think_and_reply.py`, and others.
- Other directories and files:
  - `project_settings.json`: Central runtime configuration (model paths, API keys, Gradio Basic Auth, etc.).
  - `requirements.lock`: Locked list of Python dependencies.

The above structure supports three processing pipelines — email auto‑reply, document audit, and DGD validation — which can be used both from the browser and via REST APIs for integration with existing ticketing or document‑review systems.
