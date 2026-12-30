"""Lens B (Visual Render + Per-Word Confidence OCR) — runs inside air-gapped `cb-worker-b`.

Renders every PDF page via `pdftoppm -png -r <dpi>` (default 200 DPI; auto-upscales small images),
deskews rotated receipt photos via fast Pillow horizontal projection-variance search, and runs
`tesseract stdin stdout --psm 6 -l eng tsv` to obtain per-word confidence scores (`0.0–100.0`).

Crucial Zero-Hallucination Guards:
1. Measures the TSV confidence specifically on the **currency amount token** on the total line
   (so crisp headers never mask a smudged digit!).
2. Checks internal receipt arithmetic (`subtotal + extras == printed_total`) when line items exist:
   if smudged digits cause an arithmetic contradiction or TSV confidence `< 75.0`, marks the
   document `low_confidence_or_smudged = True` so the Mechanical Gate quarantines it as
   `NEEDS_HUMAN_EYE` instead of guessing.
"""
from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import subprocess
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any

from PIL import Image, ImageFilter, ImageOps

from worker.decimal_utils import ZERO, to_cents

CONFIDENCE_THRESHOLD = 75.0

_DATE_ISO_RE = re.compile(r"\b(202[5-7]-\d{2}-\d{2})\b")
_INVOICE_ID_RE = re.compile(r"(?:Invoice|Folio|Receipt)\s*(?:#|No\.?|ID)?\s*[:#]?\s*([A-Z0-9-]{4,20})", re.I)
_MONEY_TOKEN_RE = re.compile(r"^\$?(\d[\d,]*\.\d{2})$")
_PARTIAL_SMUDGE_MONEY_RE = re.compile(r"^\$?[0-9?IlSsB]{1,4}\.\d{2}$")

_TOTAL_KEYWORDS = ("total paid", "total charged", "amount due", "balance charged", "grand total", "total")
_SUBTOTAL_KEYWORDS = ("subtotal", "base retainer", "fare")
_EXTRA_KEYWORDS = ("tax", "tip", "urgent turnaround", "rush fee", "surcharge")


def _tesseract_env_and_bin() -> tuple[str, dict[str, str]]:
    """Locate system `tesseract` (on Sprite VM) or `.venv/sysroot` userspace `tesseract` (local dev)."""
    env = dict(os.environ)
    sys_bin = shutil.which("tesseract")
    if sys_bin:
        return sys_bin, env

    repo_root = Path(__file__).resolve().parent.parent
    local_sysroot = repo_root / ".venv" / "sysroot"
    candidate = local_sysroot / "usr" / "bin" / "tesseract"
    if candidate.exists():
        lib_dir = local_sysroot / "usr" / "lib" / "x86_64-linux-gnu"
        env["LD_LIBRARY_PATH"] = f"{lib_dir}:{env.get('LD_LIBRARY_PATH', '')}".rstrip(":")
        tessdata_matches = list(local_sysroot.rglob("eng.traineddata"))
        if tessdata_matches:
            env["TESSDATA_PREFIX"] = str(tessdata_matches[0].parent)
        return str(candidate), env

    raise RuntimeError("tesseract binary not found on PATH or .venv/sysroot")


def deskew_and_preprocess(img: Image.Image) -> tuple[Image.Image, float]:
    """Auto-orient, deskew small rotation angles [-7°, +7°], upscale small images, and sharpen contrast."""
    gray = ImageOps.exif_transpose(img).convert("L")

    # Downsample to ~450px wide to measure horizontal row variance across candidate angles in <15ms
    thumb_w = 450
    scale = min(1.0, thumb_w / max(gray.width, 1))
    thumb = gray.resize((max(1, int(gray.width * scale)), max(1, int(gray.height * scale))), Image.Resampling.BILINEAR)
    # Invert so dark ink pixels have high values
    inv = ImageOps.invert(ImageOps.autocontrast(thumb, cutoff=2))

    def row_variance(im: Image.Image) -> float:
        w, h = im.size
        raw = im.tobytes()
        row_sums = [sum(raw[r * w : (r + 1) * w]) for r in range(h)]
        mean = sum(row_sums) / max(h, 1)
        return sum((s - mean) ** 2 for s in row_sums) / max(h, 1)

    base_score = row_variance(inv)
    best_angle = 0.0
    best_score = base_score
    for deg in (-6.0, -5.0, -4.0, -3.5, -3.0, -2.0, 2.0, 3.0, 3.5, 4.0, 5.0, 6.0):
        rot = inv.rotate(deg, resample=Image.Resampling.BILINEAR, expand=False, fillcolor=0)
        sc = row_variance(rot)
        if sc > best_score * 1.04:
            best_score = sc
            best_angle = deg

    if best_angle != 0.0:
        # Rotate original grayscale by `best_angle` using bright paper fill
        corners = [
            gray.getpixel((0, 0)),
            gray.getpixel((gray.width - 1, 0)),
            gray.getpixel((0, gray.height - 1)),
            gray.getpixel((gray.width - 1, gray.height - 1)),
        ]
        bg = int(sorted(corners)[2])
        gray = gray.rotate(best_angle, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=bg)

    if gray.width < 1300:
        factor = 2
        gray = gray.resize((gray.width * factor, gray.height * factor), Image.Resampling.BICUBIC)

    clean = ImageOps.autocontrast(gray, cutoff=1)
    clean = clean.filter(ImageFilter.SHARPEN)
    return clean, best_angle


def render_pdf_pages(raw_bytes: bytes, dpi: int = 200) -> list[Image.Image]:
    """Render PDF bytes to PNG pages via `pdftoppm -png -r <dpi>`."""
    with tempfile.TemporaryDirectory(prefix="cb_ppm_") as tmpdir:
        pdf_path = os.path.join(tmpdir, "doc.pdf")
        out_prefix = os.path.join(tmpdir, "page")
        with open(pdf_path, "wb") as fh:
            fh.write(raw_bytes)
        done = subprocess.run(
            ["pdftoppm", "-png", "-r", str(dpi), pdf_path, out_prefix],
            capture_output=True,
            timeout=60,
            check=False,
        )
        if done.returncode != 0:
            raise RuntimeError(f"pdftoppm failed: {done.stderr.decode('utf-8', 'replace')[:200]}")
        page_files = sorted(p for p in os.listdir(tmpdir) if p.startswith("page") and p.endswith(".png"))
        images: list[Image.Image] = []
        for pf in page_files:
            with Image.open(os.path.join(tmpdir, pf)) as im:
                images.append(im.copy())
        return images


def run_tesseract_tsv(img: Image.Image) -> list[dict[str, Any]]:
    """Run `tesseract stdin stdout --psm 6 -l eng tsv` and return parsed word records."""
    tess_bin, env = _tesseract_env_and_bin()
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    done = subprocess.run(
        [tess_bin, "stdin", "stdout", "--psm", "6", "-l", "eng", "tsv"],
        input=buf.getvalue(),
        capture_output=True,
        env=env,
        timeout=60,
        check=False,
    )
    if done.returncode != 0:
        raise RuntimeError(f"tesseract failed: {done.stderr.decode('utf-8', 'replace')[:200]}")

    tsv_text = done.stdout.decode("utf-8", "replace")
    lines = tsv_text.splitlines()
    if not lines:
        return []

    headers = lines[0].split("\t")
    words: list[dict[str, Any]] = []
    for raw_ln in lines[1:]:
        cols = raw_ln.split("\t")
        if len(cols) != len(headers):
            continue
        rec = dict(zip(headers, cols))
        if rec.get("level") != "5":
            continue
        txt = (rec.get("text") or "").strip()
        if not txt:
            continue
        try:
            conf = float(rec.get("conf", "-1"))
        except ValueError:
            conf = -1.0
        if conf < 0:
            continue
        words.append(
            {
                "page": int(rec.get("page_num", "1")),
                "block": int(rec.get("block_num", "0")),
                "par": int(rec.get("par_num", "0")),
                "line": int(rec.get("line_num", "0")),
                "text": txt,
                "conf": round(conf, 2),
                "bbox": [
                    int(rec.get("left", "0")),
                    int(rec.get("top", "0")),
                    int(rec.get("width", "0")),
                    int(rec.get("height", "0")),
                ],
            }
        )
    return words


def analyze_visual_words(words: list[dict[str, Any]]) -> dict[str, Any]:
    """Group TSV words into visual lines, extract amounts, token confidences, and arithmetic checks."""
    grouped: dict[tuple[int, int, int, int], list[dict[str, Any]]] = {}
    for w in words:
        key = (w["page"], w["block"], w["par"], w["line"])
        grouped.setdefault(key, []).append(w)

    visual_lines: list[dict[str, Any]] = []
    for key in sorted(grouped.keys()):
        line_words = grouped[key]
        joined = " ".join(w["text"] for w in line_words)
        min_conf = min(w["conf"] for w in line_words)
        avg_conf = sum(w["conf"] for w in line_words) / len(line_words)
        visual_lines.append({"text": joined, "words": line_words, "min_conf": min_conf, "avg_conf": avg_conf})

    full_text = "\n".join(vl["text"] for vl in visual_lines)
    vendor_hint = visual_lines[0]["text"][:80] if visual_lines else ""
    date_match = _DATE_ISO_RE.search(full_text)
    inv_match = _INVOICE_ID_RE.search(full_text)

    total_candidates: list[tuple[Decimal, float, str]] = []
    subtotals: list[tuple[Decimal, float]] = []
    extras: list[tuple[Decimal, float]] = []
    all_amounts: list[str] = []
    smudge_detected_on_total_line = False
    smudge_line_conf: float | None = None

    seen_subtotal = False
    for vl in visual_lines:
        lower_line = vl["text"].lower().lstrip("*-•| ")
        is_subtotal = lower_line.startswith(_SUBTOTAL_KEYWORDS)
        is_extra = (not is_subtotal) and seen_subtotal and lower_line.startswith(_EXTRA_KEYWORDS)
        is_total = (not is_subtotal) and lower_line.startswith(_TOTAL_KEYWORDS)
        if is_subtotal:
            seen_subtotal = True

        line_money_tokens: list[tuple[Decimal, float]] = []
        for idx, w in enumerate(vl["words"]):
            tok = w["text"].strip(".,;:")
            # Handle split "$ 180.00" across two adjacent words
            if tok == "$" and idx + 1 < len(vl["words"]):
                nxt = vl["words"][idx + 1]
                nxt_tok = nxt["text"].strip(".,;:")
                if _MONEY_TOKEN_RE.match(nxt_tok):
                    amt = to_cents(nxt_tok)
                    conf = min(w["conf"], nxt["conf"])
                    line_money_tokens.append((amt, conf))
                    all_amounts.append(str(amt))
                    continue

            m = _MONEY_TOKEN_RE.match(tok)
            if m:
                # Avoid double-counting if preceded by standalone "$"
                if idx > 0 and vl["words"][idx - 1]["text"].strip() == "$":
                    continue
                amt = to_cents(m.group(1))
                line_money_tokens.append((amt, w["conf"]))
                all_amounts.append(str(amt))
            elif is_total and (_PARTIAL_SMUDGE_MONEY_RE.match(tok) or "$" in tok):
                smudge_detected_on_total_line = True
                smudge_line_conf = min(smudge_line_conf or 100.0, w["conf"])

        if is_total:
            if line_money_tokens:
                amt, conf = line_money_tokens[-1]
                total_candidates.append((amt, conf, vl["text"]))
            else:
                # Total keyword appeared on line, but currency digits were too smudged to match \d+\.\d{2}!
                smudge_detected_on_total_line = True
                smudge_line_conf = min(smudge_line_conf or 100.0, vl["min_conf"])
        elif is_subtotal and line_money_tokens:
            subtotals.append(line_money_tokens[-1])
        elif is_extra and line_money_tokens:
            extras.append(line_money_tokens[-1])

    primary_total: Decimal | None = None
    total_token_conf: float = 0.0
    if total_candidates:
        primary_total, total_token_conf, _ = total_candidates[-1]

    # Internal receipt arithmetic cross-check (Subtotal + Extras vs Printed Total)
    arithmetic_mismatch = False
    computed_from_components: Decimal | None = None
    if subtotals and extras:
        sub_amt, sub_conf = subtotals[-1]
        ext_sum = sum((e[0] for e in extras), ZERO)
        ext_min_conf = min(e[1] for e in extras)
        if sub_conf >= 80.0 and ext_min_conf >= 80.0:
            computed_from_components = sub_amt + ext_sum
            if primary_total is None or primary_total != computed_from_components:
                arithmetic_mismatch = True

    if smudge_detected_on_total_line and primary_total is None:
        total_token_conf = min(smudge_line_conf if smudge_line_conf is not None else 45.0, 60.0)

    needs_human_eye = (
        primary_total is None
        or total_token_conf < CONFIDENCE_THRESHOLD
        or arithmetic_mismatch
        or (smudge_detected_on_total_line and total_token_conf < CONFIDENCE_THRESHOLD)
    )

    overall_avg_conf = round(sum(w["conf"] for w in words) / len(words), 2) if words else 0.0
    return {
        "vendor_hint": vendor_hint,
        "date": date_match.group(1) if date_match else None,
        "invoice_id": inv_match.group(1) if inv_match else None,
        "primary_total": str(primary_total) if primary_total is not None else None,
        "total_token_confidence": round(total_token_conf, 2),
        "overall_word_confidence": overall_avg_conf,
        "subtotal": str(subtotals[-1][0]) if subtotals else None,
        "extras_total": str(sum((e[0] for e in extras), ZERO)) if extras else None,
        "computed_from_components": str(computed_from_components) if computed_from_components is not None else None,
        "arithmetic_mismatch": arithmetic_mismatch,
        "smudge_detected": smudge_detected_on_total_line,
        "needs_human_eye": needs_human_eye,
        "all_amounts": all_amounts,
        "text_excerpt": full_text[:1200],
        "word_count": len(words),
    }


def extract_visual_document(filename: str, raw_bytes: bytes, dpi: int = 200) -> dict[str, Any]:
    """Run Lens B visual render + deskew + Tesseract TSV extraction on one PDF or image."""
    lower = filename.lower()
    pages: list[Image.Image] = []
    if lower.endswith(".pdf"):
        pages = render_pdf_pages(raw_bytes, dpi=dpi)
        kind = "pdf"
    else:
        with Image.open(io.BytesIO(raw_bytes)) as im:
            pages = [im.copy()]
        kind = "image"

    all_words: list[dict[str, Any]] = []
    deskew_angles: list[float] = []
    for page_idx, page_img in enumerate(pages, start=1):
        pre_img, angle = deskew_and_preprocess(page_img)
        deskew_angles.append(angle)
        page_words = run_tesseract_tsv(pre_img)
        for w in page_words:
            w["page"] = page_idx
        all_words.extend(page_words)

    analysis = analyze_visual_words(all_words)
    status = "VISUAL_QUARANTINED_LOW_CONF" if analysis["needs_human_eye"] else "VISUAL_OCR_OK"
    return {
        "filename": filename,
        "kind": kind,
        "lens": "B_VISUAL_OCR",
        "dpi": dpi if kind == "pdf" else None,
        "deskew_angles": deskew_angles,
        "status": status,
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "size_bytes": len(raw_bytes),
        **analysis,
    }


def run_lens_b(files: dict[str, bytes], dpi: int = 200) -> dict[str, Any]:
    """Run Lens B across all PDF and image files in deterministic filename order."""
    documents: list[dict[str, Any]] = []
    for name in sorted(files.keys()):
        if name.lower().endswith((".pdf", ".png", ".jpg", ".jpeg")):
            documents.append(extract_visual_document(name, files[name], dpi=dpi))
    return {
        "lens": "B_VISUAL_OCR",
        "dpi": dpi,
        "documents": documents,
    }
