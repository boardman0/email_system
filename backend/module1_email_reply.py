# -*- coding: utf-8 -*-
from __future__ import annotations

import re
import json
import pandas as pd
from typing import Any, Dict, List, Optional, Tuple, Union, cast

from util.tool_function.model_paths import model_path

# Prompts and helper functions.
from util.prompt.module1_prompt import prompt_system
from util.prompt.module1_pickup_specificity_prompt import (
    prompt_system as prompt_pickup_specificity,
)
from util.tool_function.extract_think_and_reply import _extract_think_and_reply
from util.tool_function.post_with_retry import (
    _post_with_retry,
    LLMCallError,
    format_llm_error,
)
from util.tool_function.vllm_manager import (
    ensure_model_main,
    DEFAULT_VLLM_BASE_URL,
    DEFAULT_VLLM_PORT,
    DEFAULT_VLLM_API_KEY,
    DEFAULT_VLLM_HEALTH_TIMEOUT,
    DEFAULT_LLM_TIMEOUT,
    DEFAULT_VLLM_RETRY_TRIES,
    DEFAULT_VLLM_RETRY_BASE_SLEEP,
    DEFAULT_VLLM_INPUT_TOKEN_LIMIT,
)

LLM_DEFAULT_TEMPERATURE = 0.5
MODEL_ID = "llm-model-main"
BOOT_CMD = (
    "python -m vllm.entrypoints.openai.api_server "
    f"--model {model_path(MODEL_ID)} "
    f"--served-model-name {MODEL_ID} "
    "--quantization bitsandbytes "
    "--max-model-len 32768 --enforce-eager"
)


# ================= Precompiled regexes (same style as previous samples) =================
_RE_CODE_FENCE: re.Pattern[str] = re.compile(
    r"^\s*```[a-zA-Z0-9_-]*\n(.*?)[\r\n]?```", re.DOTALL
)
_RE_FIRST_BINARY: re.Pattern[str] = re.compile(r"(?<!\d)([01])(?!\d)")

# ================= Helper utilities =================
def _strip_code_fences(text: str) -> str:
    """Remove the first ``` wrapper (language tag allowed); otherwise strip whitespace."""
    if not text:
        return ""
    t = text.strip()
    m = _RE_CODE_FENCE.search(t)
    return (m.group(1) if m else t).strip()


def _extract_binary_label(text: str) -> str:
    """Extract the first standalone 0/1 from the text (code fences allowed)."""
    t = _strip_code_fences(text)
    m = _RE_FIRST_BINARY.search(t)
    return m.group(1) if m else ""


def _rows_to_dataframe(rows: Any) -> pd.DataFrame:
    """
    Convert rows (expected shape: [{field,value}, ...]) to a DataFrame;
    return a DataFrame with an error column when the structure looks wrong.
    """
    if not isinstance(rows, list):
        return pd.DataFrame(
            [{"error": "LLM output is not a JSON array", "raw": str(rows)[:2000]}]
        )
    df = pd.DataFrame(rows)
    want = ["field", "value"]
    for col in want:
        if col not in df.columns:
            df[col] = ""
    return df[want]


def _safe_json_loads(text: str) -> Union[Dict[str, Any], List[Any]]:
    """
    Extract the first complete JSON snippet from the model output (handles code fences).
    Keep the original “scan for the first JSON fragment” logic, but strip code fences first.
    """
    t = _strip_code_fences(text or "")

    # Extract the first complete JSON fragment starting from the first { or [ using bracket matching.
    start_candidates = [p for p in (t.find("{"), t.find("[")) if p != -1]
    start = min(start_candidates, default=-1)
    if start == -1:
        raise ValueError("No JSON opening bracket found")

    stack: List[str] = []
    end: Optional[int] = None
    for i, ch in enumerate(t[start:], start=start):
        if ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if not stack:
                raise ValueError("JSON brackets do not match")
            left = stack.pop()
            if (left, ch) not in (("{", "}"), ("[", "]")):
                raise ValueError("JSON bracket types do not match")
            if not stack:
                end = i + 1
                break
    if end is None:
        raise ValueError("No complete JSON fragment found")
    return json.loads(t[start:end])


def _ensure_main_server(base_url: str) -> None:
    """
    Ensure the service is ready just before we call it:
    - Local endpoints with managed hosting spawn/switch vLLM when needed.
    - Remote endpoints or disabled hosting only get readiness checks.
    (spawn/locking/health-check details are handled inside ensure_model_main.)
    """
    ensure_model_main(
        served_model_name=MODEL_ID,
        base_url=base_url.rstrip("/"),
        port=DEFAULT_VLLM_PORT,
        api_key=DEFAULT_VLLM_API_KEY,
        boot_cmd=BOOT_CMD,
        health_timeout=DEFAULT_VLLM_HEALTH_TIMEOUT,
    )


# ================= LLM request (local vLLM OpenAI-compatible endpoint) =================
def call_llm_entity_identification(
    prompt_user: str,
    *,
    model_name: Optional[str] = None,
    base_url: Optional[str] = None,
    temperature: float = LLM_DEFAULT_TEMPERATURE,
    timeout: int = DEFAULT_LLM_TIMEOUT,
) -> Tuple[pd.DataFrame, str, Dict[str, Any]]:
    """
    Call the local vLLM OpenAI-compatible Chat Completions endpoint with a fixed model:
      llm-model

    Return contract (holds the external API unchanged):
      - Tuple[pd.DataFrame, str, Dict[str, Any]]: (structured DataFrame, reasoning, meta)
        * Success: DataFrame has two columns [field, value].
        * Error: DataFrame contains an "error" column (error summary uses the shared prefix)
          - "LLM call failed after 3 attempts: ..."
        * The second return value is the model's think chain extracted from the raw content.
        * The third return value holds finish_reason/usage metadata for truncation checks.

    Notes:
      - `model_name` / `base_url` override defaults when provided; otherwise the priority is:
          1) Function arguments
          2) Module-level defaults
      - Downstream business logic (see build_reply_text) remains unchanged.
    """
    meta: Dict[str, Any] = {
        "finish_reason": None,
        "usage": None,
        "token_limit": DEFAULT_VLLM_INPUT_TOKEN_LIMIT,
    }

    if prompt_system is None:
        err_df = pd.DataFrame([{"error": format_llm_error("prompt_system not found")}])
        return err_df, "", meta

    use_model = (model_name or MODEL_ID).strip()
    use_base = (base_url or DEFAULT_VLLM_BASE_URL).strip().rstrip("/")

    # Added: ensure the model is ready before real requests when local hosting is allowed.
    _ensure_main_server(use_base)

    url = f"{use_base}/chat/completions"
    headers: Dict[str, str] = {"Content-Type": "application/json"}
    if DEFAULT_VLLM_API_KEY:
        headers["Authorization"] = f"Bearer {DEFAULT_VLLM_API_KEY}"
    payload: Dict[str, Any] = {
        "model": use_model,
        "temperature": float(temperature),
        "messages": [
            {"role": "system", "content": prompt_system},
            {"role": "user", "content": (prompt_user or "").strip()},
        ],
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
        return pd.DataFrame([{"error": str(exc)}]), "", meta
    except Exception as exc:
        formatted = format_llm_error(f"{type(exc).__name__}: {exc}")
        return pd.DataFrame([{"error": formatted}]), "", meta

    if r.status_code != 200:
        txt = r.text or ""
        formatted = format_llm_error(f"HTTP {r.status_code}: {txt[:2000]}")
        return pd.DataFrame([{"error": formatted, "detail": txt[:2000]}]), "", meta

    try:
        data = cast(Dict[str, Any], r.json())
    except Exception as e:
        formatted = format_llm_error(
            f"response_json_parse_error: {e}: {(r.text or '')[:1000]}"
        )
        return pd.DataFrame([{ "error": formatted }]), "", meta

    choices = cast(List[Dict[str, Any]], data.get("choices") or [])
    if not choices:
        raw = json.dumps(data)[:2000]
        formatted = format_llm_error("empty choices")
        return pd.DataFrame([{"error": formatted, "raw": raw}]), "", meta

    choice0 = choices[0]
    finish_reason = choice0.get("finish_reason")
    if not finish_reason:
        finish_reason = (
            (choice0.get("finish_details") or {}).get("type")
            if isinstance(choice0.get("finish_details"), dict)
            else None
        )
    meta["finish_reason"] = finish_reason
    meta["usage"] = data.get("usage") or choice0.get("usage")

    msg = cast(Dict[str, Any], choice0.get("message") or {})
    raw_content = cast(str, msg.get("content") or "")

    # Separate reasoning vs reply: prefer the reply as the JSON source; otherwise fall back to raw_content.
    rr = _extract_think_and_reply(raw_content)
    reasoning = cast(str, rr[0])
    reply = cast(str, rr[1])

    json_src = (reply or "").strip() or raw_content.strip()

    if not json_src:
        err = cast(str, data.get("error", {}).get("message", "Empty LLM response"))
        raw = json.dumps(data)[:2000]
        formatted = format_llm_error(err)
        return pd.DataFrame(
            [{"error": formatted, "raw": raw}]
        ), (reasoning or ""), meta

    # Parse into a DataFrame (same parsing/tolerance behavior as before).
    try:
        parsed = _safe_json_loads(json_src)
        if isinstance(parsed, dict):
            rows = parsed.get("rows")
        else:
            rows = parsed
    except Exception as e:
        formatted = format_llm_error(f"JSON parsing failed: {e}")
        return (
            pd.DataFrame([{ "error": formatted, "raw": json_src[:2000]}]),
            (reasoning or ""),
            meta,
        )

    df = _rows_to_dataframe(rows)
    return df, (reasoning or ""), meta


def _build_pickup_specificity_prompt(full_email_block: str, pickup_address: str) -> str:
    """Format the user message for the pickup-specificity check."""
    lines: List[str] = []
    lines.append((full_email_block or "").strip())
    lines.append("")
    lines.append("Candidate Pickup Address:")
    lines.append((pickup_address or "").strip())
    return "\n".join(lines).strip()


def call_llm_pickup_specificity(
    full_email_block: str,
    pickup_address: str,
    *,
    model_name: Optional[str] = None,
    base_url: Optional[str] = None,
    temperature: float = 0.0,
    timeout: int = DEFAULT_LLM_TIMEOUT,
) -> Optional[bool]:
    """
    Judge whether the extracted Pickup Address is sufficiently specific.
    Returns:
      - True: keep the pickup address as-is.
      - False: too vague → caller should clear it.
      - None: unable to decide (fallback to keeping the original).
    """
    if not pickup_address or not pickup_address.strip():
        return None
    if prompt_pickup_specificity is None:
        return None

    use_model = (model_name or MODEL_ID).strip()
    use_base = (base_url or DEFAULT_VLLM_BASE_URL).strip().rstrip("/")

    _ensure_main_server(use_base)

    url = f"{use_base}/chat/completions"
    headers: Dict[str, str] = {"Content-Type": "application/json"}
    if DEFAULT_VLLM_API_KEY:
        headers["Authorization"] = f"Bearer {DEFAULT_VLLM_API_KEY}"
    payload: Dict[str, Any] = {
        "model": use_model,
        "temperature": float(temperature),
        "messages": [
            {"role": "system", "content": prompt_pickup_specificity},
            {
                "role": "user",
                "content": _build_pickup_specificity_prompt(
                    full_email_block, pickup_address
                ),
            },
        ],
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
    except LLMCallError:
        return None
    except Exception:
        return None

    if r.status_code != 200:
        return None

    try:
        data = cast(Dict[str, Any], r.json())
    except Exception:
        return None

    choices = cast(List[Dict[str, Any]], data.get("choices") or [])
    if not choices:
        return None

    choice0 = choices[0]
    msg = cast(Dict[str, Any], choice0.get("message") or {})
    raw_content = cast(str, msg.get("content") or "")

    rr = _extract_think_and_reply(raw_content)
    reply = cast(str, rr[1])

    label = _extract_binary_label(reply)
    if label == "1":
        return True
    if label == "0":
        return False
    return None


# ================= Result assembly (business logic unchanged) =================
def build_reply_text(
    df_or_records: Union[pd.DataFrame, List[Dict[str, Any]]],
    *,
    force_clear_pickup: bool = False,
) -> str:
    
    print("Structured entity results:")
    print(df_or_records)

    """Assemble the DataFrame (or {field,value} list) into the final reply body."""
    if isinstance(df_or_records, list):
        df = _rows_to_dataframe(df_or_records)
    elif isinstance(df_or_records, pd.DataFrame):
        df = df_or_records.copy()
    else:
        return "# Result not generated yet."

    if not {"field", "value"}.issubset(df.columns):
        return "# Result format invalid; cannot render."

    df["field"] = df["field"].astype(str)
    df["value"] = df["value"].astype(str)

    def _norm(s: str) -> str:
        return (s or "").strip()

    def _is_no_need(v: str) -> bool:
        x = _norm(v).lower()
        return x in {
            "not needed",
            "not necessary",
            "no need",
            "no requirement",
            "not required",
            "none",
            "n/a",
            "na",
            "-",
            "/",
        }

    def _is_yes(v: str) -> bool:
        x = _norm(v).lower()
        return x in {"yes", "y", "true", "1", "yeah", "affirmative"}

    def _is_no(v: str) -> bool:
        x = _norm(v).lower()
        return x in {"no", "n", "false", "0", "nope", "negative"}

    # Keep the first instance when duplicate field names would break set_index.
    try:
        df = df.set_index("field", verify_integrity=True)
    except Exception:
        df = df.drop_duplicates(subset=["field"], keep="first").set_index(
            "field", verify_integrity=True
        )

    # Treat the DataFrame as Any to silence pandas type stub noise on indexers.
    df_any = cast(Any, df)

    def _get_val(name: str) -> str:
        return _norm(str(df_any.at[name, "value"])) if name in df.index else ""

    def _drop_if_exists(name: str) -> None:
        if name in df.index:
            df_any.drop(index=name, inplace=True)

    def _is_empty_or_no_need(name: str) -> bool:
        if name not in df.index:
            return False
        val = _norm(str(df_any.at[name, "value"]))
        return (val == "") or _is_no_need(val)

    # Convenient helper to read Incoterm repeatedly.
    def inc() -> str:
        return _get_val("Incoterm").upper()

    # ========= Business rules (original behavior) =========
    # Incoterm inference.
    if not _get_val("Incoterm"):
        if _get_val("Delivery Address"):
            df_any.at["Incoterm", "value"] = "DDP"
        elif _get_val("Pickup Address"):
            df_any.at["Incoterm", "value"] = "EXW"
        elif _get_val("Port/Airport of Loading"):
            df_any.at["Incoterm", "value"] = "FOB"

    # Pickup Address (match the original branching exactly).
    pua_val = _get_val("Pickup Address")
    if not pua_val:
        if inc() in {"FOB", "FCA", "CFR", "CIF", "CPT", "CIP", "DAP", "DPU"}:
            df_any.at["Pickup Address", "value"] = "Not needed"
        pol_val = _get_val("Port/Airport of Loading")
        if pol_val and not _is_no_need(pol_val):
            df_any.at["Pickup Address", "value"] = "Not needed"
        if inc() == "EXW":
            df_any.at["Pickup Address", "value"] = ""

    # Port/Airport of Loading (follow the original branch structure).
    pol_val = _get_val("Port/Airport of Loading")
    # Only evaluate the rest when the value is empty.
    if not pol_val:
        if inc() in {"EXW", "DDP"}:
            df_any.at["Port/Airport of Loading", "value"] = "Not needed"
        pua_val = _get_val("Pickup Address")
        if pua_val and not _is_no_need(pua_val):
            df_any.at["Port/Airport of Loading", "value"] = "Not needed"
        # Currently overwrites the result, so these branches fall back to empty strings.
        # if inc() in {"FOB", "FCA", "CFR", "CIF", "CPT", "CIP", "DAP", "DPU"}:
        #     df_any.at["Port/Airport of Loading", "value"] = ""

    # Port/Airport of Discharge
    if not _get_val("Port/Airport of Discharge") and inc() in ["DDP", "DAP", "DPU"]:
        df_any.at["Port/Airport of Discharge", "value"] = "Not needed"

    # Delivery Address
    if not _get_val("Delivery Address") and inc() not in {"DDP", "DAP", "DPU"}:
        df_any.at["Delivery Address", "value"] = "Not needed"

    # If Delivery Address has a value (and is not "Not needed"), Port/Airport of Discharge is empty,
    # and Incoterm is not FOB/CFR/CIF/CPT/CIP, set Port/Airport of Discharge to "Not needed."
    deliv_val = _get_val("Delivery Address")
    pad_val = _get_val("Port/Airport of Discharge")
    incoterm_val = inc()
    if deliv_val and (not _is_no_need(deliv_val)) and (not pad_val) and (incoterm_val not in ["FOB", "CFR", "CIF", "CPT", "CIP"]):
        df_any.at["Port/Airport of Discharge", "value"] = "Not needed"
        
    # If Port/Airport of Discharge is populated (and not "Not needed"), Delivery Address is empty,
    # and Incoterm is not DDP/DAP/DPU, mark Delivery Address as "Not needed."
    pad_val = _get_val("Port/Airport of Discharge")
    deliv_val = _get_val("Delivery Address")
    incoterm_val = inc()
    if pad_val and (not _is_no_need(pad_val)) and (not deliv_val) and (incoterm_val not in ["DDP", "DAP", "DPU"]):
        df_any.at["Delivery Address", "value"] = "Not needed"

    # Containerized Transport decision (later forced to "Not needed" regardless).


    cont_val = _get_val("Containerized Transport")
    has_lcl = "lcl" in _get_val("Container Type").lower()


    cont_yes = _is_yes(cont_val)
    cont_no = _is_no(cont_val)

    if cont_yes and (not has_lcl):
        for fname in ["Weight", "Dimensions"]:
            if _is_empty_or_no_need(fname):
                df_any.at[fname, "value"] = "Not needed"
    elif cont_no:
        # Missing container type should become "Not needed."
        if _is_empty_or_no_need("Container Type"):
            df_any.at["Container Type", "value"] = "Not needed"

    # Stackable rule #1: when Containerized Transport is yes, force "Not needed."
    if cont_yes:
        df_any.at["Stackable", "value"] = "Not needed"

    # Stackable rule #2: when Containerized Transport is not yes but Container Type
    # has a value (not "Not needed," not empty, not LCL), still force "Not needed."
    elif not cont_yes:
        cont_type_val = _get_val("Container Type").lower()
        if cont_type_val and (not _is_no_need(cont_type_val)) and ("lcl" not in cont_type_val):
            df_any.at["Stackable", "value"] = "Not needed"


    # Preserve the original logic: always set "Containerized Transport" to "Not needed."
    df_any.at["Containerized Transport", "value"] = "Not needed"


    # For air shipments with empty container type, fill in "Not needed."
    mode_val = _get_val("Transport Mode").lower()
    cont_type_val = _get_val("Container Type")
    if ("air" in mode_val) and (not cont_type_val):
        df_any.at["Container Type", "value"] = "Not needed"

    if force_clear_pickup and "Pickup Address" in df.index:
        df_any.at["Pickup Address", "value"] = ""


    # Drop every field whose value equals "Not needed."
    for fname in list(df.index):
        if _is_no_need(_get_val(fname)):
            _drop_if_exists(fname)

    df = df.reset_index()

    # ========= Build the reply text =========
    known_lines: List[str] = []
    unknown_lines: List[str] = []

    for _, row in df.iterrows():
        field = _norm(row.get("field", ""))
        value = _norm(row.get("value", ""))
        if value:
            known_lines.append(f"{len(known_lines) + 1}. {field}: {value}")
        else:
            unknown_lines.append(f"{len(unknown_lines) + 1}. {field}")

    known_block = "\n".join(known_lines) if known_lines else "(None yet — please provide.)"
    unknown_block = "\n".join(unknown_lines) if unknown_lines else "(None)"

    body = (
        "Dear customer,\n\n"
        "Based on the information in your email, we have structured the details as follows:\n\n"
        "Information we already have:\n"
        f"{known_block}\n\n"
        "Information we still need from you:\n"
        f"{unknown_block}\n\n"
        "The above is organized solely from the original content of your email. "
        "Please reply with the missing items so we can prepare a quotation and arrangements promptly."
    )
    return body


__all__ = [
    "call_llm_entity_identification",
    "call_llm_pickup_specificity",
    "build_reply_text",
]
