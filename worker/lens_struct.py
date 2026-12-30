"""Lens A (Structural Stream Extractor) — runs inside air-gapped `cb-worker-a`.

Inspects raw digital structure WITHOUT raster OCR:
- `.csv` -> deterministic Decimal bank statement parser
- `.pdf` -> `pdftotext -layout` raw text stream + `pdfplumber` metadata & embedded-image inventory
            (+ `exiftool` JSON metadata when present on PATH)
- `.png`/`.jpg` -> reports `0` structural text chars (`IMAGE_ONLY_NO_TEXT_STREAM`)
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import shutil
import subprocess
from decimal import Decimal
from typing import Any

import pdfplumber
from PIL import Image

from worker.decimal_utils import ZERO, to_cents

_DATE_ISO_RE = re.compile(r"\b(202[5-7]-\d{2}-\d{2})\b")
_INVOICE_ID_RE = re.compile(r"(?:Invoice|Folio|Receipt)\s*(?:#|No\.?|ID)?\s*[:#]?\s*([A-Z0-9-]{4,20})", re.I)
_TOTAL_LINE_RE = re.compile(
    r"(?:total\s+paid|total\s+charged|amount\s+due|balance\s+charged|grand\s+total|^total)\b[^\d$-]*([+-]?\$?\d[\d,]*\.\d{2})",
    re.I,
)
_SUBTOTAL_LINE_RE = re.compile(r"\b(?:subtotal|base\s+retainer|fare)\b[^\d$-]*(\$?\d[\d,]*\.\d{2})", re.I)
_ALL_MONEY_RE = re.compile(r"\$\s*(\d[\d,]*\.\d{2})")


def parse_bank_csv(filename: str, raw_bytes: bytes) -> dict[str, Any]:
    """Deterministically parse the bank statement CSV using exact `Decimal` cents."""
    text = raw_bytes.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    rows: list[dict[str, Any]] = []
    total_outflows = ZERO

    for idx, row in enumerate(reader, start=1):
        norm = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        txn_id = norm.get("txn_id") or norm.get("id") or f"ROW-{idx:03d}"
        date_str = norm.get("date") or norm.get("posting_date") or ""
        descriptor = norm.get("descriptor") or norm.get("description") or norm.get("merchant") or ""
        amt_raw = norm.get("amount") or "0.00"
        signed_amt = to_cents(amt_raw)
        # Bank statement outflows are negative debits (e.g. -142.50); track positive outflow magnitude
        outflow = abs(signed_amt) if signed_amt < ZERO else ZERO
        total_outflows += outflow
        rows.append(
            {
                "row_index": idx,
                "txn_id": txn_id,
                "date": date_str,
                "descriptor": descriptor,
                "signed_amount": str(signed_amt),
                "outflow": str(outflow),
            }
        )

    return {
        "filename": filename,
        "kind": "bank_csv",
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "size_bytes": len(raw_bytes),
        "row_count": len(rows),
        "total_outflows": str(total_outflows),
        "rows": rows,
    }


def _extract_exiftool_meta(raw_bytes: bytes) -> dict[str, Any]:
    exif_bin = shutil.which("exiftool")
    if not exif_bin:
        return {}
    try:
        done = subprocess.run(
            [exif_bin, "-j", "-"],
            input=raw_bytes,
            capture_output=True,
            timeout=15,
            check=False,
        )
        if done.returncode == 0 and done.stdout:
            arr = json.loads(done.stdout.decode("utf-8", "replace"))
            if arr and isinstance(arr[0], dict):
                return {
                    k: v
                    for k, v in arr[0].items()
                    if k in ("FileType", "MIMEType", "PageCount", "Producer", "Creator", "Title", "Author")
                }
    except Exception:
        return {}
    return {}


def parse_text_amounts(text: str) -> dict[str, Any]:
    """Extract date, invoice_id, vendor hint, labeled total, subtotal, and all currency tokens."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    vendor_hint = lines[0][:80] if lines else ""

    date_match = _DATE_ISO_RE.search(text)
    inv_match = _INVOICE_ID_RE.search(text)

    labeled_totals: list[Decimal] = []
    subtotals: list[Decimal] = []
    for ln in lines:
        m_tot = _TOTAL_LINE_RE.search(ln)
        if m_tot:
            labeled_totals.append(abs(to_cents(m_tot.group(1))))
        m_sub = _SUBTOTAL_LINE_RE.search(ln)
        if m_sub:
            subtotals.append(abs(to_cents(m_sub.group(1))))

    all_amounts = [to_cents(m) for m in _ALL_MONEY_RE.findall(text)]
    primary_total: Decimal | None = None
    if labeled_totals:
        primary_total = labeled_totals[-1]
    elif subtotals:
        primary_total = subtotals[-1]
    elif all_amounts:
        primary_total = max(all_amounts)

    return {
        "vendor_hint": vendor_hint,
        "date": date_match.group(1) if date_match else None,
        "invoice_id": inv_match.group(1) if inv_match else None,
        "primary_total": str(primary_total) if primary_total is not None else None,
        "subtotal": str(subtotals[-1]) if subtotals else None,
        "all_amounts": [str(a) for a in all_amounts],
    }


def extract_pdf_structural(filename: str, raw_bytes: bytes) -> dict[str, Any]:
    """Run `pdftotext -layout` + `pdfplumber` structural inspection on a PDF."""
    done = subprocess.run(
        ["pdftotext", "-layout", "-", "-"],
        input=raw_bytes,
        capture_output=True,
        timeout=30,
        check=False,
    )
    raw_text = done.stdout.decode("utf-8", "replace").strip() if done.returncode == 0 else ""

    page_count = 0
    embedded_images = 0
    pdf_info: dict[str, Any] = {}
    plumber_words: list[str] = []
    with pdfplumber.open(io.BytesIO(raw_bytes)) as pdf:
        page_count = len(pdf.pages)
        pdf_info = {k: str(v)[:120] for k, v in (pdf.metadata or {}).items() if v}
        for page in pdf.pages:
            embedded_images += len(page.images or [])
            page_txt = page.extract_text() or ""
            if page_txt:
                plumber_words.append(page_txt)

    effective_text = raw_text if raw_text else "\n".join(plumber_words).strip()
    parsed = parse_text_amounts(effective_text)
    exif_meta = _extract_exiftool_meta(raw_bytes)

    status = "STRUCTURAL_TEXT_OK" if effective_text else "PDF_NO_TEXT_STREAM"
    return {
        "filename": filename,
        "kind": "pdf",
        "lens": "A_STRUCTURAL",
        "status": status,
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "size_bytes": len(raw_bytes),
        "page_count": page_count,
        "embedded_image_count": embedded_images,
        "char_count": len(effective_text),
        "text_excerpt": effective_text[:1200],
        "metadata": {**pdf_info, **exif_meta},
        **parsed,
    }


def extract_image_structural(filename: str, raw_bytes: bytes) -> dict[str, Any]:
    """Structural pass on raster images: records image geometry and 0 text stream chars."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        width, height = img.size
        fmt = img.format or "IMAGE"
    return {
        "filename": filename,
        "kind": "image",
        "lens": "A_STRUCTURAL",
        "status": "IMAGE_ONLY_NO_TEXT_STREAM",
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "size_bytes": len(raw_bytes),
        "image_format": fmt,
        "dimensions": [width, height],
        "char_count": 0,
        "text_excerpt": "",
        "vendor_hint": "",
        "date": None,
        "invoice_id": None,
        "primary_total": None,
        "subtotal": None,
        "all_amounts": [],
    }


def run_lens_a(files: dict[str, bytes]) -> dict[str, Any]:
    """Run Lens A across all staged files in deterministic filename order."""
    bank_csv: dict[str, Any] | None = None
    documents: list[dict[str, Any]] = []

    for name in sorted(files.keys()):
        raw = files[name]
        lower = name.lower()
        if lower.endswith(".csv"):
            bank_csv = parse_bank_csv(name, raw)
        elif lower.endswith(".pdf"):
            documents.append(extract_pdf_structural(name, raw))
        elif lower.endswith((".png", ".jpg", ".jpeg")):
            documents.append(extract_image_structural(name, raw))

    return {
        "lens": "A_STRUCTURAL",
        "bank_csv": bank_csv,
        "documents": documents,
    }
