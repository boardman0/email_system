# -*- coding: utf-8 -*-
from __future__ import annotations

import inspect
import logging
import sys
from pathlib import Path
from typing import Dict, List, Optional
from uuid import uuid4

# Ensure the project root is on sys.path so we can import the existing frontends/backends.
FILE_DIR = Path(__file__).resolve().parent
PROJ_ROOT = FILE_DIR.parent
if str(PROJ_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJ_ROOT))

import gradio as gr
from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
    status,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from backend.module1_backend import run_pipeline as run_module1_pipeline  # noqa: E402
from backend.module2_backend import run_pipeline as run_module2_pipeline  # noqa: E402
from backend.module3_backend import run_pipeline as run_module3_pipeline  # noqa: E402
from frontend import module1_frontend, module2_frontend, module3_frontend  # noqa: E402
from util.tool_function.tempdirs import (  # noqa: E402
    SHARED_TMP_DIR,
    temporary_directory,
)

from .security import (
    build_basic_auth_challenge,
    require_api_key,
    verify_frontend_basic_auth,
)
from .settings import Settings, get_settings

logger = logging.getLogger("gradio_api")


def _load_settings_or_defaults() -> Settings:
    try:
        return get_settings()
    except Exception:
        logger.exception(
            "Failed to load project_settings.json; falling back to safe defaults."
        )
        return Settings(
            api_keys=[],
            cors_origins=["*"],
            queue_concurrency=1,
            queue_max_size=64,
            queue_enabled=True,
            frontend_basic_auth_enabled=False,
            frontend_basic_auth_username=None,
            frontend_basic_auth_password_hash=None,
            frontend_basic_auth_realm="Gradio Frontend",
        )


settings = _load_settings_or_defaults()


def _intent_to_display(value: object) -> str:
    if value is None:
        return "N/A"
    s = str(value).strip().lower()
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


def _prepare_demo(blocks: gr.Blocks) -> gr.Blocks:
    if settings.queue_enabled:
        queue_fn = getattr(blocks, "queue", None)
        if callable(queue_fn):
            sig_params = inspect.signature(queue_fn).parameters
            kwargs = {}
            if "concurrency_count" in sig_params:
                kwargs["concurrency_count"] = settings.queue_concurrency
            if "max_size" in sig_params:
                kwargs["max_size"] = settings.queue_max_size
            try:
                queue_fn(**kwargs)
            except TypeError:
                queue_fn()
    return blocks


GRADIO_MOUNTS: Dict[str, Dict[str, object]] = {
    "module1": {
        "title": "Module 1 – Email Reply",
        "subtitle": "Draft multilingual, intent-aware replies with attachment context.",
        "demo": _prepare_demo(module1_frontend.demo),
    },
    "module2": {
        "title": "Module 2 – Customs Docs OCR Audit",
        "subtitle": "Validate customs documentation completeness and highlight issues.",
        "demo": _prepare_demo(module2_frontend.demo),
    },
    "module3": {
        "title": "Module 3 – DGD Consistency Check",
        "subtitle": "Cross-check Dangerous Goods Declarations and translations.",
        "demo": _prepare_demo(module3_frontend.demo),
    },
}


app = FastAPI(
    title="Gradio Frontend Hub",
    description="FastAPI server exposing the Module 1–3 Gradio interfaces and secured APIs.",
    version="1.1.0",
    docs_url="/docs",
    redoc_url="/redoc",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.state.settings = settings


@app.middleware("http")
async def enforce_frontend_basic_auth(request: Request, call_next):
    if request.scope.get("type") != "http":
        return await call_next(request)

    path = request.url.path or "/"
    if path.startswith("/api") or path.startswith("/health"):
        return await call_next(request)

    if request.method == "OPTIONS":
        return await call_next(request)

    frontend_settings = request.app.state.settings
    if not frontend_settings.frontend_basic_auth_enabled:
        return await call_next(request)

    authorization = request.headers.get("Authorization")
    if verify_frontend_basic_auth(authorization, frontend_settings):
        return await call_next(request)

    return build_basic_auth_challenge(frontend_settings)


@app.get("/health", tags=["system"])
async def health() -> dict[str, str]:
    return {"status": "ok"}


async def _persist_upload(
    upload: UploadFile,
    directory: Path,
) -> tuple[str, int]:
    await upload.seek(0)
    original_name = Path(upload.filename or f"upload-{uuid4().hex}").name
    if not Path(original_name).suffix:
        original_name = f"{original_name}.bin"

    target_path = directory / original_name
    stem = target_path.stem
    suffix = target_path.suffix
    counter = 1
    while target_path.exists():
        target_path = directory / f"{stem}_{counter}{suffix}"
        counter += 1

    bytes_written = 0
    try:
        with open(target_path, "wb") as buffer:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                bytes_written += len(chunk)
                buffer.write(chunk)
    finally:
        await upload.close()

    return str(target_path), bytes_written


async def _store_uploads(
    uploads: List[UploadFile],
    directory: Path,
) -> List[str]:
    stored_paths: List[str] = []
    for upload in uploads:
        try:
            path, _written = await _persist_upload(upload, directory)
        except Exception:
            logger.exception("Failed to persist uploaded file %s", upload.filename)
            raise
        stored_paths.append(path)

    return stored_paths


class Module1Response(BaseModel):
    reply_text: str
    reasoning: str
    should_reply: str
    language: str
    translated_reply: Optional[str] = None
    raw_intent: Optional[str] = None
    raw_language: Optional[str] = None


class Module2Response(BaseModel):
    markdown: str
    raw_ocr_text: str


class Module3Response(BaseModel):
    reply_markdown: str
    translated_reply: Optional[str] = None
    raw_ocr_text: str


api_router = APIRouter(prefix="/api", tags=["secure"], dependencies=[Depends(require_api_key)])


@api_router.get("/health", tags=["system"])
async def secure_health() -> dict[str, str]:
    return {"status": "ok"}


@api_router.post("/module1/run", response_model=Module1Response, tags=["module1"])
async def run_module1(
    text: str = Form(..., description="Email body content."),
    files: List[UploadFile] | None = File(
        default=None,
        description="Optional attachments (PDF, images: PNG/JPG/JPEG, CSV/Excel/TXT).",
    ),
) -> Module1Response:
    with temporary_directory(prefix="gradio-module1-") as target_dir:
        stored_paths: List[str] = []
        if files:
            try:
                stored_paths = await _store_uploads(
                    files,
                    target_dir,
                )
            except HTTPException:
                raise
            except Exception as exc:  # pragma: no cover - defensive
                logger.exception("Failed to persist upload for module 1.")
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Failed to persist uploaded files.",
                ) from exc

        try:
            result = await run_in_threadpool(run_module1_pipeline, text, stored_paths)
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("Module 1 pipeline execution failed.")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Pipeline execution failed.",
            ) from exc

    reply_text = ""
    reasoning = ""
    intent = None
    language = None
    translated = None

    if isinstance(result, (list, tuple)):
        reply_text = str(result[0] or "")
        reasoning = str(result[1] or "") if len(result) > 1 else ""
        intent = result[2] if len(result) > 2 else None
        language = result[3] if len(result) > 3 else None
        translated = result[4] if len(result) > 4 else None
    else:
        reply_text = str(result or "")

    return Module1Response(
        reply_text=reply_text,
        reasoning=reasoning,
        should_reply=_intent_to_display(intent),
        language=str(language or "").strip() or "N/A",
        translated_reply=str(translated or "").strip() or None,
        raw_intent=None if intent is None else str(intent),
        raw_language=None if language is None else str(language),
    )


@api_router.post(
    "/module2/run",
    response_model=Module2Response,
    tags=["module2"],
)
async def run_module2(
    files: List[UploadFile] = File(..., description="Attachments for audit."),
) -> Module2Response:
    if not files:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="At least one file is required.")

    with temporary_directory(prefix="gradio-module2-") as target_dir:
        try:
            stored_paths = await _store_uploads(
                files,
                target_dir,
            )
        except HTTPException:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("Failed to persist upload for module 2.")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to persist uploaded files.",
            ) from exc

        try:
            markdown, _cleaned_ocr_text, raw_ocr_text = await run_in_threadpool(
                run_module2_pipeline,
                stored_paths,
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("Module 2 pipeline execution failed.")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Pipeline execution failed.",
            ) from exc

    return Module2Response(
        markdown=markdown,
        raw_ocr_text=raw_ocr_text,
    )


@api_router.post(
    "/module3/run",
    response_model=Module3Response,
    tags=["module3"],
)
async def run_module3(
    files: List[UploadFile] = File(..., description="Attachments for DGD verification."),
) -> Module3Response:
    if not files:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="At least one file is required.")

    with temporary_directory(prefix="gradio-module3-") as target_dir:
        try:
            stored_paths = await _store_uploads(
                files,
                target_dir,
            )
        except HTTPException:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("Failed to persist upload for module 3.")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Failed to persist uploaded files.",
            ) from exc

        try:
            reply_text, attachments_block, translated_reply = await run_in_threadpool(
                run_module3_pipeline,
                "",
                stored_paths,
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("Module 3 pipeline execution failed.")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Pipeline execution failed.",
            ) from exc

    translated_value = str(translated_reply or "").strip() or None

    return Module3Response(
        reply_markdown=reply_text,
        translated_reply=translated_value,
        raw_ocr_text=str(attachments_block or ""),
    )


app.include_router(api_router)


for mount_path, config in GRADIO_MOUNTS.items():
    gr.mount_gradio_app(app, config["demo"], path=f"/{mount_path}")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("gradio_api.app:app", host="0.0.0.0", port=9000)
