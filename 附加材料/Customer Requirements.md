# Customer Requirements Overview

## General Requirements

- Support multi-language emails and multi-format attachments (PDF/image/Excel/CSV/TXT); every conclusion must be traceable to provided body/attachments with no guessing.
- All modules use LLM calls and must follow strict output formats; missing info stays empty or is marked per rules—no extra explanations.

## Module 1: Email Auto-Reply & Entity Extraction

- Goal: decide if a reply is needed (0/1), extract 13 quote-critical fields, and generate a non-marketing reply (with translation when needed).
- Input: email body plus all attachments; run language detection first, then intent judgment and entity extraction on the full content.
- Intent rules: first exclude ads/peer promotion/bulk marketing (unsubscribe, weekly rate sheet, agency pitches, etc.); if any of quote request, progress check, ops/doc request, or complaint needing action is present → reply needed (1), otherwise 0.
- Entity extraction: output a strict 13-item JSON array (Transport Mode, Pickup Address, Port/Airport of Loading, Delivery Address, Port/Airport of Discharge, Incoterm, Weight, Dimensions, Container Type, Containerized Transport, Stackable, Cargo Description, Dangerous or Not). Quote original phrasing, keep original units, no inference; do not mix ports with addresses; fill container-related fields only when trigger terms appear; for Excel/CSV with >5 rows, summarize and note that details are in the attachment.
- Reply generation: build the main reply text from the detected intent/entities and translate to the target language when needed.

## Module 2: Document OCR Audit

- Goal: for a single OCR_TEXT (page-labeled), identify document presence/completeness and verify cross-document consistency.
- Task 1 (document ID & completeness): detect Commercial Invoice, Packing List, Certificate of Origin, and transport document (AWB/BL); provide evidence quotes with page numbers; mark missing types as Missing.
- Task 2 (cross-document consistency): within identified documents, strictly match and compare Shipper/Consignee, document IDs (PO/Invoice/BL/AWB, etc.), and quantity/weight fields. Compare only same/equivalent labels; absence is not a failure; citations must include page references and source text.
- Output: follow the prompt to emit structured audit results plus FINAL_CONCLUSION; zero conjecture; missing fields are not treated as inconsistencies; every comparison needs evidence.

## Module 3: Dangerous Goods & Cross-File Consistency Check

- Goal: across multiple files’ OCR_TEXT (grouped by [File: filename]), perform cross-file consistency checks, prioritizing DG, dimensions, and weight fields.
- Pre-check: list FILES_PROCESSED; if fewer than 2 files, skip comparisons. Each citation must be a literal substring of the cited file, and comparisons must be across different files.
- Field capture/matching: extract only fields with explicit labels and values; DG/dimension/weight items must contain label and value on the same line (e.g., “VGM: 24000 kg”). Labels must match or be justified as equivalent (quote both sides); VGM compares only to VGM; gross weight must match scope and units.
- Output: plain text—first FILES_PROCESSED, then cross-file comparison records (field name, files, citations, conclusion), and FINAL_CONCLUSION. If no comparable fields exist, state that no common fields were found.
