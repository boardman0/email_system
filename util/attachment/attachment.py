# -*- coding: utf-8 -*-
"""
Attachment → plain-text toolkit (revamp: everything except PDF now goes through an
LLM prompt that returns exactly one JSON object):
- Supports .pdf / common images (.png/.jpg/.jpeg/.bmp/.tif/.tiff/.webp/.gif) /
  .csv / .xlsx / .xls / .txt.
- Excel expands merged cells by default (.xlsx only, configurable).
- For CSV/Excel/TXT: build an LLM-friendly TSV + schema + preview before calling
  the model to extract a **single JSON object**.
- Do not rely on JSON/Structured Outputs or vLLM guided_json; use custom stop
  sequences for termination control.
- Added util.tool_function.extract_think_and_reply._extract_think_and_reply to
  strip thinking/reasoning content and keep only the final answer.
- Preserve the original Chinese error messages.
"""
import os
import io
import re
import json
import tempfile
from typing import List, Dict, Union, Optional
import unicodedata

import pandas as pd

from util.tool_function.model_paths import model_path

# When this lives under util, prefer absolute imports to stay consistent with the rest of the code.
from util.ocr.ocr_pdf import pdfs_to_text  # Keep as-is.

# ============= LLM call dependencies (mirrors the provided example approach) =============
from util.tool_function.post_with_retry import (
    _post_with_retry,
    LLMCallError,
    format_llm_error,
)
from util.tool_function.vllm_manager import (
    ensure_model_main,
    DEFAULT_VLLM_BASE_URL,
    DEFAULT_VLLM_API_KEY,
    DEFAULT_VLLM_PORT,
    DEFAULT_VLLM_PID_FILE,
    DEFAULT_VLLM_LOG_FILE,
    DEFAULT_VLLM_LOCK_FILE,
    DEFAULT_VLLM_HEALTH_TIMEOUT,
    DEFAULT_VLLM_POLL_INTERVAL,
    DEFAULT_VLLM_MANAGE_LOCAL,
    DEFAULT_VLLM_KEEP_ON_EXIT,
)  # Parameterized ensure_model_main helper.
from util.tool_function.extract_think_and_reply import (
    _extract_think_and_reply,
)  # Added: strip the reasoning section.

MODEL_ID = "llm-model"
# Skip hidden worksheets? (reliable only for .xlsx/.xlsm/.xltx/.xltm).
SKIP_HIDDEN_SHEETS = True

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


def _build_boot_cmd(served_model_name: str) -> str:
    return (
        "python -m vllm.entrypoints.openai.api_server "
        f"--model {model_path('model')} "
        f"--served-model-name {served_model_name} "
        "--quantization bitsandbytes "
        "--max-model-len 32768 --enforce-eager"
    )


def _ensure_main_server(served_model_name: str, base_url: str) -> None:
    """
    Ensure the service is ready right before each request:
    - Local endpoints with managed hosting will spawn/switch vLLM as needed.
    - Remote endpoints or disabled hosting only get readiness checks (no auto spawn).
    """
    boot_cmd = _build_boot_cmd(served_model_name)
    ensure_model_main(
        served_model_name=served_model_name,
        base_url=base_url.rstrip("/"),
        port=DEFAULT_VLLM_PORT,
        api_key=DEFAULT_VLLM_API_KEY,
        boot_cmd=boot_cmd,
        health_timeout=DEFAULT_VLLM_HEALTH_TIMEOUT,
        poll_interval=DEFAULT_VLLM_POLL_INTERVAL,
        pid_file=DEFAULT_VLLM_PID_FILE,
        log_file=DEFAULT_VLLM_LOG_FILE,
        lock_file=DEFAULT_VLLM_LOCK_FILE,
        manage_local_server=DEFAULT_VLLM_MANAGE_LOCAL,
        enable_reasoning=False,
        reasoning_flags="",
        keep_server_on_exit=DEFAULT_VLLM_KEEP_ON_EXIT,
    )


# =========================
# Global conventions for LLM-friendly formatting
# =========================
NA_SENTINEL = "<NA>"  # Placeholder for missing values.
IN_CELL_NL = "\\n"  # Placeholder for newlines inside a cell.
LLM_PREVIEW_ROWS = 200  # Preview rows emitted per table.
EXCEL_ROW_CAP = 50  # Only keep the first N rows per sheet (discard the rest).
EXCEL_COL_CAP = 50  # Maximum columns to read to avoid memory stalls.
EXPAND_MERGES_XLSX = True  # Automatically expand merged cells for .xlsx.

# =========================
# System prompt dedicated to KV extraction (no JSON/Structured Outputs)
# =========================
KV_SYSTEM_PROMPT = (
    "You are a universal document → key–value transcriber. "
    "Read the provided content from any file type "
    "(scanned image/OCR text, PDF, spreadsheet/CSV, plain text, forms, "
    "emails, logs) and return exactly ONE JSON object.\n"
    "\n"
    "Rules (accuracy & completeness first):\n"
    "- Output JSON ONLY (no prose, no tables, no code fences, "
    "no page headers).\n"
    "- Extract ALL explicit information present in the source. "
    "Do not omit any value that appears in the content.\n"
    "- Keys: English snake_case; translate labels to English; map "
    "obvious synonyms to the same key.\n"
    '- Key certainty: create a key only when the label is unambiguous. '
    'If not, set the key name to "" and still output the key–value pair '
    "(do not invent keys).\n"
    "- Values: copy exactly as printed "
    "(numbers/units/punctuation/casing/whitespace within the value). "
    "Do not translate proper nouns (company/product/vessel names).\n"
    "- Units: when a measurement unit appears with a number, include "
    "that unit in the value—never omit it.\n"
    "- Repeats: if the same key appears multiple times, output an array for "
    "that key in reading order.\n"
    "- Tables/lists: preserve row/entry order. If a row is a key–value pair, "
    "extract it; if a column header acts as the key, use it.\n"
    "- Dates/times/numbers: preserve the original formatting "
    "(thousands separators, leading zeros, symbols).\n"
    "- Uncertain/illegible/ambiguous: set the value to null. Never guess.\n"
    "- If nothing can be extracted, return {}.\n"
    "- Return the single JSON object only.\n"
)


# Sentinel tags (used with stop sequences; no reliance on structured outputs).
_JSON_BEGIN = "<JSON>"
_JSON_END = "</JSON>"


# =========================
# Helper functions for the LLM-friendly format
# =========================
def _normalize_df_for_llm(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()

    # 1) Normalize empty strings/whitespace-only values to NA (critical step).
    df = df.replace(r"^\s*$", pd.NA, regex=True)

    # 2) Drop fully empty columns/rows first to cut noise.
    df = df.dropna(axis=1, how="all").dropna(axis=0, how="all")

    # 3) Handle duplicate column names.
    seen, new_cols = {}, []
    for c in map(str, df.columns):
        if c not in seen:
            seen[c] = 0
            new_cols.append(c)
        else:
            seen[c] += 1
            new_cols.append(f"{c}_{seen[c]}")
    df.columns = new_cols

    # 4) Convert to pandas StringDtype and fill missing values with the sentinel.
    df = df.astype("string").fillna(NA_SENTINEL)

    def _fix(s):
        if s is pd.NA:
            return NA_SENTINEL
        s = str(s)
        s = (
            s.replace("\r\n", IN_CELL_NL)
            .replace("\n", IN_CELL_NL)
            .replace("\r", IN_CELL_NL)
        )
        s = s.replace("\t", "\\t")
        return s

    return df.map(_fix)


def _infer_schema(
    df: pd.DataFrame,
    cat_threshold: int = 20,
    min_ratio: float = 0.9,
):
    """
    Infer column types: try numeric first, then datetime (both with errors='coerce'),
    and decide type by the share of non-null entries.
    """
    schema = []
    for col in df.columns:
        s = df[col]
        s0 = s.replace(NA_SENTINEL, pd.NA)

        col_type = "string"

        # Numeric share.
        num = pd.to_numeric(s0, errors="coerce")
        if float(num.notna().mean()) >= min_ratio:
            col_type = "float"
        else:
            # Date share (avoid infer_datetime_format to reduce noise/deprecation).
            dt = pd.to_datetime(s0, errors="coerce", utc=False)
            if float(dt.notna().mean()) >= min_ratio:
                col_type = "datetime"
            else:
                nunique = s0.dropna().replace("", pd.NA).dropna().nunique()
                if nunique <= cat_threshold:
                    col_type = "categorical"

        ex = next((v for v in s if v != NA_SENTINEL and v != ""), "")
        notes = ""
        if col_type == "categorical":
            cats = s0.dropna().replace("", pd.NA).dropna().unique().tolist()
            if cats:
                notes = (
                    "{"
                    + ", ".join(map(str, cats[:10]))
                    + ("…}" if len(cats) > 10 else "}")
                )

        schema.append((str(col), col_type, str(ex), notes))
    return pd.DataFrame(schema, columns=["name", "type", "example", "notes"])


def _df_to_tsv(df: pd.DataFrame) -> str:
    buf = io.StringIO()
    df.to_csv(buf, sep="\t", index=False, lineterminator="\n")
    return buf.getvalue().rstrip("\n")


def _format_llm_block(title: str, df: pd.DataFrame) -> str:
    """
    Produce:
    === SHEET: title ===
    ROWS: N  COLS: M
    MISSING: <NA>  IN_CELL_NEWLINE: \n
    DATE_FMT: ISO8601 (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS)
    SCHEMA (name<TAB>type<TAB>example<TAB>notes):
    <schema.tsv>

    DATA (first K rows; tab-separated)
    <data.tsv>
    """
    norm = _normalize_df_for_llm(df)
    schema_df = _infer_schema(norm)
    head = norm.iloc[:LLM_PREVIEW_ROWS, :]

    parts = [
        f"=== SHEET: {title} ===",
        f"ROWS: {len(norm)}  COLS: {norm.shape[1]}",
        f"MISSING: {NA_SENTINEL}  IN_CELL_NEWLINE: {IN_CELL_NL}",
        "DATE_FMT: ISO8601 (YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS)",
        "SCHEMA (name<TAB>type<TAB>example<TAB>notes):",
        _df_to_tsv(schema_df),
        f"\nDATA (first {len(head)} rows; tab-separated)",
        _df_to_tsv(head),
    ]
    return "\n".join(parts)


# =========================
# Utilities for extracting a single JSON object from model output
# =========================
def _extract_first_json_block(text: str) -> str:
    """
    Extract the first top-level JSON object substring from any text; fall back to the
    original trimmed text when parsing fails. Use bracket counting instead of regex
    recursion to avoid truncation mistakes.
    """
    if not text:
        return ""
    s = text.strip()
    # Strip a potential ``` wrapper.
    m = re.search(r"^\s*```[a-zA-Z0-9_-]*\n(.*?)[\r\n]?```", s, re.DOTALL)
    if m:
        s = m.group(1).strip()

    start = s.find("{")
    if start == -1:
        return s
    depth = 0
    in_str = False
    esc = False
    for i, ch in enumerate(s[start:], start=start):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    candidate = s[start:i + 1].strip()
                    try:
                        json.loads(candidate)
                        return candidate
                    except Exception:
                        break
    return s


def _extract_between_json_tags(text: str) -> str:
    """
    Extract the content between <JSON> ... </JSON> (the API may remove the stop token,
    so the closing tag might be missing). If <JSON> is absent, fall back to the first
    JSON object found in the text.
    """
    if not text:
        return ""
    m = re.search(rf"{re.escape(_JSON_BEGIN)}\s*(.*)$", text, re.DOTALL)
    chunk = m.group(1).strip() if m else text.strip()
    return _extract_first_json_block(chunk)


# =========================
# LLM call that produces a single JSON object (without JSON/Structured Outputs or guided_json)
# =========================
def _call_llm_kv_json(
    content: str,
    *,
    model_name: Optional[str] = None,
    base_url: Optional[str] = None,
    temperature: float = 0.2,
    top_p: float = 0.9,
    presence_penalty: float = 0.2,
    frequency_penalty: float = 0.2,
    repetition_penalty: float = 1.15,  # vLLM-compatible sampling knob; ignored if unsupported.
    max_tokens: int = 1024,
    timeout: int = 120,
) -> str:
    """
    Avoid response_format/json_object and guided_json.
    Leverage custom sentinel tags + stop=</JSON> for termination, then parse locally to
    keep only the first valid JSON object. Use _extract_think_and_reply to strip any
    think/reasoning block so only the final output remains.
    """
    use_model = (model_name or MODEL_ID).strip()
    use_base = (base_url or DEFAULT_VLLM_BASE_URL).strip().rstrip("/")

    _ensure_main_server(use_model, use_base)

    url = f"{use_base}/chat/completions"
    headers = {"Content-Type": "application/json"}

    user_content = "\n".join(
        [
            (
                "Read the following content between <BEGIN_CONTENT> "
                "and <END_CONTENT>."
            ),
            (
                "Return exactly one JSON object ONLY, placed between <JSON> "
                "and </JSON>."
            ),
            (
                "Start your reply with <JSON> on the first line. "
                "Do not include anything after the JSON object."
            ),
            "<BEGIN_CONTENT>",
            content or "",
            "<END_CONTENT>",
        ]
    )

    payload = {
        "model": use_model,
        "temperature": float(temperature),
        "top_p": float(top_p),
        "max_tokens": int(max_tokens),
        "presence_penalty": float(presence_penalty),
        "frequency_penalty": float(frequency_penalty),
        "repetition_penalty": float(
            repetition_penalty
        ),  # vLLM sampling parameter (ignored if unavailable).
        "messages": [
            {"role": "system", "content": KV_SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
        ],
        "stop": ["</JSON>"],  # Stop immediately once matched; the stop token itself is removed.
    }

    print("Showing user_content (\\t replaced with <TAB> for inspection)")
    print(user_content)

    try:
        r = _post_with_retry(
            url, headers, payload, tries=3, base_sleep=0.8, timeout=timeout
        )
    except LLMCallError as exc:
        return f"[{str(exc)}]"
    except Exception as e:
        error_text = f"{type(e).__name__}: {e}"
        return f"[{format_llm_error(error_text)}]"

    if r.status_code != 200:
        detail = f"HTTP {r.status_code}: {r.text[:500]}"
        return f"[{format_llm_error(detail)}]"

    try:
        data = r.json()
        choices = data.get("choices") or [{}]
        message = (choices[0].get("message") or {}) if choices else {}
        raw = message.get("content") or ""
    except Exception as e:
        detail = f"response_json_parse_error: {e}: {r.text[:500]}"
        return f"[{format_llm_error(detail)}]"

    print("Showing raw content")
    print(raw)

    # Strip the reasoning first so only the final reply remains.
    try:
        _think, reply = _extract_think_and_reply(raw)
    except Exception:
        reply = raw  # Graceful fallback: use the raw text if extraction fails.

    # Strategy: (1) prefer the body after <JSON>; (2) fall back to the first balanced {...}.
    json_only = _extract_between_json_tags(reply)
    return json_only if json_only else "[LLM empty response]"


# =========================
# Direct JSON construction (CSV / Excel)
# =========================
def _snake_case_keep_unicode(s: str) -> str:
    if s is None:
        s = ""
    s = unicodedata.normalize("NFKC", str(s))
    s = re.sub(r"\s+", "_", s, flags=re.UNICODE)
    s = re.sub(r"[^\w]", "_", s, flags=re.UNICODE)
    s = re.sub(r"_+", "_", s)
    s = s.strip("_").lower()
    return s or "col"


def _dedupe_names(names: List[str]) -> List[str]:
    seen: Dict[str, int] = {}
    out: List[str] = []
    for n in names:
        base = n or "col"
        k = base
        if k not in seen:
            seen[k] = 0
            out.append(k)
        else:
            seen[k] += 1
            out.append(f"{base}_{seen[k]}")
    return out


def _build_sheet_json(sheet_name: str, df: pd.DataFrame) -> Dict:
    norm = _normalize_df_for_llm(df)
    schema_df = _infer_schema(norm)

    raw_names = [str(c) for c in norm.columns]
    norm_names = [_snake_case_keep_unicode(c) for c in raw_names]
    norm_names = _dedupe_names(norm_names)
    name_map = dict(zip(raw_names, norm_names))

    schema = []
    for _, row in schema_df.iterrows():
        raw = str(row["name"])
        schema.append(
            {
                "raw_name": raw,
                "name": name_map.get(raw, _snake_case_keep_unicode(raw)),
                "type": str(row["type"]),
                "example": (
                    str(row["example"]) if pd.notna(row["example"]) else ""
                ),
                "notes": (
                    str(row["notes"]) if pd.notna(row["notes"]) else ""
                ),
            }
        )

    records: List[Dict] = []
    for _, r in norm.iterrows():
        item = {}
        for raw_col, v in r.items():
            key = name_map[raw_col]
            if v == NA_SENTINEL:
                item[key] = None
            else:
                item[key] = v
        records.append(item)

    return {
        "name": str(sheet_name),
        "rows": int(len(norm)),
        "cols": int(norm.shape[1]),
        "missing": NA_SENTINEL,
        "in_cell_newline": IN_CELL_NL,
        "schema": schema,
        "data": records,
    }


# ======================
# File readers (CSV / Excel / TXT)
# ======================
def csv_to_text(path: str) -> str:
    """
    Read a CSV file, emit an LLM-friendly TSV + schema + preview, then call the LLM
    to convert the content into a single JSON object.
    """
    basename = os.path.basename(path)
    for enc in (None, "utf-8", "utf-8-sig", "gb18030", "latin1"):
        try:
            df = pd.read_csv(
                path,
                dtype=str,
                keep_default_na=False,
                encoding=enc,
            )
            # Updated: build the single JSON directly (no extra LLM call).
            sheet_json = _build_sheet_json(f"CSV: {basename}", df)
            payload = {
                "type": "tabular",
                "version": "1.0",
                "source_file": basename,
                "sheets": [sheet_json],
            }
            return json.dumps(payload, ensure_ascii=False)
        except Exception:
            continue
    return f"[CSV read failed: {basename}]"


def _unmerge_xlsx_to_temp(path: str) -> str:
    """
    .xlsx only: expand merged cells by filling the entire region with the top-left value.
    Return a temporary file path; on failure return the original path so the pipeline continues.
    """
    if not EXPAND_MERGES_XLSX:
        return path
    try:
        from openpyxl import load_workbook

        wb = load_workbook(path, data_only=True)
        for ws in wb.worksheets:
            for rng in list(ws.merged_cells.ranges):
                v = ws.cell(rng.min_row, rng.min_col).value
                ws.unmerge_cells(str(rng))
                for row in ws.iter_rows(
                    min_row=rng.min_row,
                    max_row=rng.max_row,
                    min_col=rng.min_col,
                    max_col=rng.max_col,
                ):
                    for c in row:
                        if c.value in (None, ""):
                            c.value = v
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx").name
        wb.save(tmp)
        return tmp
    except Exception:
        return path  # Silent fallback.


def excel_to_text(path: str) -> str:
    """
    Minimal, general-purpose Excel reader (now supports skipping hidden sheets):
    - Do not expand merged cells (preserve the original structure).
    - No schema inference/sample/preview/statistics headers.
    - Read only the first EXCEL_ROW_CAP rows per sheet; discard subsequent rows.
    - Convert each visible sheet directly to TSV (header row first) with a separator title.
    - Call the LLM once to generate a **single JSON object**.
    - Hidden-sheet filtering is reliable only for openpyxl-based suffixes (.xlsx/.xlsm/.xltx/.xltm); .xls falls back to reading everything.
    """
    try:
        xls = pd.ExcelFile(path)
    except Exception as e:
        ext = os.path.splitext(path)[1].lower()
        if ext == ".xls":
            return f"[Excel read failed: xlrd may be missing or this .xls is unsupported: {e}]"
        return f"[Excel read failed: {type(e).__name__}: {e}]"

    # Determine which worksheets need to be read.
    sheet_names_to_read = list(xls.sheet_names)

    if SKIP_HIDDEN_SHEETS:
        ext = os.path.splitext(path)[1].lower()
        # Hide filtering applies only to formats supported by openpyxl.
        if ext in (".xlsx", ".xlsm", ".xltx", ".xltm"):
            try:
                # Prefer ExcelFile.book to avoid re-opening; otherwise fall back to load_workbook.
                visible_names = None
                if hasattr(xls, "book") and hasattr(xls.book, "worksheets"):
                    # openpyxl Workbook
                    visible_names = [
                        ws.title
                        for ws in xls.book.worksheets
                        if getattr(ws, "sheet_state", "visible") == "visible"
                    ]
                else:
                    from openpyxl import load_workbook

                    wb = load_workbook(path, read_only=True, data_only=True)
                    visible_names = [
                        ws.title
                        for ws in wb.worksheets
                        if getattr(ws, "sheet_state", "visible") == "visible"
                    ]
                if visible_names is not None:
                    # Keep only visible sheets while preserving the original order.
                    visible_names_set = set(visible_names)
                    sheet_names_to_read = [
                        s for s in xls.sheet_names if s in visible_names_set
                    ]

                    if not sheet_names_to_read:
                        return "[Excel read failed: no visible worksheets found (all sheets are hidden)]"
            except Exception:
                # Silent fallback: keep the original behavior if visibility cannot be determined.
                pass
        # Other formats (e.g., .xls) skip the visibility filter for compatibility.

    sheets_json: List[Dict] = []
    for sheet in sheet_names_to_read:
        try:
            # Keep the rawest form possible: avoid automatic type conversion.
            df = xls.parse(
                sheet_name=sheet,
                dtype=str,
                keep_default_na=False,
                nrows=EXCEL_ROW_CAP,
            )
            # Updated: build the single JSON directly (no additional LLM call).
            sheets_json.append(_build_sheet_json(str(sheet), df))
        except Exception as e:
            sheets_json.append(
                {
                    "name": str(sheet),
                    "error": f"Read failed: {type(e).__name__}: {e}",
                }
            )

    payload = {
        "type": "tabular",
        "version": "1.0",
        "source_file": os.path.basename(path),
        "sheets": sheets_json,
    }
    return json.dumps(payload, ensure_ascii=False)


def txt_to_text(path: str) -> str:
    """
    Read plain text files verbatim (the LLM already handles plain text well).
    """
    for enc in ("utf-8", "utf-8-sig", "gb18030", "latin1"):
        try:
            with open(path, "r", encoding=enc, errors="ignore") as f:
                return f.read()
        except Exception:
            continue
    return f"[TXT read failed: {os.path.basename(path)}]"


# Legacy implementation reference:
# def txt_to_text(path: str) -> str:
#     """
#     Read the text as-is → wrap it as an LLM block → ask the LLM to emit one JSON object.
#     """
#     for enc in ("utf-8", "utf-8-sig", "gb18030", "latin1"):
#         try:
#             with open(path, "r", encoding=enc, errors="ignore") as f:
#                 raw = f.read()
#                 block = "\n".join([
#                     f"=== TXT: {os.path.basename(path)} ===",
#                     f"ROWS: ~  COLS: ~",
#                     f"MISSING: {NA_SENTINEL}  IN_CELL_NEWLINE: {IN_CELL_NL}",
#                     "DATA:",
#                     raw
#                 ])
#                 return _call_llm_kv_json(block)
#         except Exception:
#             continue
#     return f"[TXT read failure: {os.path.basename(path)}]"


# =========================
# Aggregation entry point (preserve the original structure and error wording)
# =========================
def files_to_text(file_paths: Union[str, List[str]]) -> Dict[str, str]:
    """
    Convert various attachment types to text/JSON, returning {filename: content_string}.
    Supported: .pdf/common images/.csv/.xlsx/.xls/.txt.
    - ocr_pdf.pdfs_to_text handles PDFs/images in batch.
    - **Guarantee:** process/write all PDFs before moving to other types.
    - Preserve the legacy error structure and duplicate-name resolution rules.
    """
    if not file_paths:
        return {}

    paths: List[str] = []
    if isinstance(file_paths, (list, tuple)):
        for p in file_paths:
            if isinstance(p, str) and os.path.exists(p):
                paths.append(p)
    elif isinstance(file_paths, str):
        if os.path.exists(file_paths):
            paths.append(file_paths)

    if not paths:
        return {}

    # Separate PDF/image paths from other types.
    pdf_paths: List[str] = []
    other_paths: List[str] = []
    for p in paths:
        ext = os.path.splitext(p)[1].lower()
        if ext == ".pdf" or ext in IMAGE_EXTENSIONS:
            pdf_paths.append(p)
        else:
            other_paths.append(p)

    # Process all PDFs first (parallel across files).
    pdf_results: Dict[str, str] = {}
    if pdf_paths:
        try:
            # Return {absolute_path: text or error string}.
            pdf_results = pdfs_to_text(pdf_paths)
        except Exception as e:
            pdf_results = {
                p: f"[PDF batch processing failed: {type(e).__name__}: {e}]"
                for p in pdf_paths
            }

    results: Dict[str, str] = {}
    name_counts: Dict[str, int] = {}

    def _emit_one(p: str) -> None:
        base = os.path.basename(p)
        ext = os.path.splitext(base)[1].lower()

        # Resolve duplicate keys (match the original behavior).
        n = name_counts.get(base, 0) + 1
        name_counts[base] = n
        out_key = base if n == 1 else f"{base} ({n})"

        try:
            if ext == ".pdf" or ext in IMAGE_EXTENSIONS:
                # Handle pdfs_to_text returning absolute-path keys.
                content = pdf_results.get(p)
                if content is None:
                    content = pdf_results.get(os.path.abspath(p))
                if not isinstance(content, str) or not content:
                    content = f"[PDF parsing failed: {base}]"
            elif ext == ".csv":
                content = csv_to_text(p)  # Updated: returns a single JSON object.
            elif ext in (".xlsx", ".xls"):
                content = excel_to_text(p)  # Updated: returns a single JSON object.
            elif ext == ".txt":
                content = txt_to_text(p)  # Updated: returns a single JSON object.
            else:
                content = f"[Attachment type not supported yet: {ext}]"
        except Exception as e:
            content = f"[Attachment parsing failed: {type(e).__name__}: {e}]"

        # Leverage Python 3.7+ dict insertion order to keep PDFs first.
        results[out_key] = content

    # **Ordering is critical: emit all PDFs first, then other files.**
    for p in pdf_paths:
        _emit_one(p)
    for p in other_paths:
        _emit_one(p)

    return results


__all__ = [
    "files_to_text",
    "csv_to_text",
    "excel_to_text",
    "txt_to_text",
]
