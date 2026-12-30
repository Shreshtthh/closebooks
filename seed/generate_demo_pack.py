#!/usr/bin/env python3
"""Deterministic 6-file `YearEnd-2026/` dataset generator + built-in OCR calibration gate.

Generates:
  1. `bank_statement_dec_2026.csv`  (7 outflow rows = $1,342.60 exact)
  2. `01_cloudhost_dec.pdf`         (clean vector PDF, Lens A == Lens B == $142.50; exposes duplicate row)
  3. `02_hotel_scanner_app.pdf`     (authentic ISO-32000 text-render-mode-3 invisible OCR layer reading
                                     $130.00 under a crisp scanned folio image reading $180.00)
  4. `03_apex_design_invoice.pdf`   (vector invoice base $400.00 + rasterized PNG stamp +$85.00 -> $485.00)
  5. `04_blue_bottle_photo.png`     (rotated -3.5° thermal photo receipt, 2026-12-17, $48.60, conf >= 90%)
  6. `05_smudged_cab_receipt.png`   (thermal cab receipt: Fare $28.00 + Tip $6.00, smudged total -> quarantined)

Run directly to generate AND assert all Dual-Lens & TSV confidence gates:
  .venv/bin/python -m seed.generate_demo_pack
"""
from __future__ import annotations

import io
import os
import random
from decimal import Decimal
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageFont
from reportlab.lib.pagesizes import letter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

DEFAULT_OUT_DIR = Path(__file__).resolve().parent / "generated_pack"

FONT_CANDIDATES_MONO = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
)
FONT_CANDIDATES_SANS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)
FONT_CANDIDATES_SANS_BOLD = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf",
)


def _load_font(candidates: tuple[str, ...], size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in candidates:
        if os.path.exists(path):
            return ImageFont.truetype(path, size=size)
    return ImageFont.load_default()


def build_bank_csv() -> bytes:
    lines = [
        "txn_id,date,descriptor,amount",
        "TXN-2026-1201,2026-12-03,CLOUDHOST INC,-142.50",
        "TXN-2026-1202,2026-12-03,CLOUDHOST INC,-142.50",
        "TXN-2026-1203,2026-12-09,GRAND HOTEL FOLIO,-180.00",
        "TXN-2026-1204,2026-12-14,APEX DESIGN LLC,-485.00",
        "TXN-2026-1205,2026-12-18,SQ *BLUE BOTTLE #042,-48.60",
        "TXN-2026-1206,2026-12-22,B&H PHOTO VIDEO,-310.00",
        "TXN-2026-1207,2026-12-27,CITY CAB CO,-34.00",
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


def build_01_cloudhost_pdf() -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    c.setTitle("CloudHost December 2026 Invoice")
    c.setAuthor("CloudHost Billing")

    c.setFont("Helvetica-Bold", 20)
    c.drawString(72, 720, "CLOUDHOST INC.")
    c.setFont("Helvetica", 12)
    c.drawString(72, 695, "Invoice #: CH-8841")
    c.drawString(72, 676, "Date: 2026-12-03")
    c.drawString(72, 657, "Customer: CloseBooks Studio")

    c.line(72, 640, 540, 640)
    c.setFont("Helvetica", 12)
    c.drawString(72, 612, "Dedicated Production VM + Object Storage (Dec 2026)        $130.00")
    c.drawString(72, 590, "Automated Snapshot Bandwidth                                $12.50")
    c.line(72, 570, 540, 570)

    c.setFont("Helvetica", 12)
    c.drawString(72, 546, "Subtotal: $142.50")
    c.drawString(72, 526, "Tax: $0.00")
    c.setFont("Helvetica-Bold", 15)
    c.drawString(72, 494, "Total Charged: $142.50")

    c.showPage()
    c.save()
    return buf.getvalue()


def build_02_hotel_scanner_pdf() -> bytes:
    """Create a realistic phone-scanner PDF:
    - Visual layer is a high-contrast scanned folio image showing $180.00.
    - Embedded invisible OCR layer (PDF Text Render Mode 3) has a scanner `3`-for-`8` typo ($130.00).
    """
    # 1. Draw crisp scanned folio page image (1600 x 2000 px)
    img = Image.new("RGB", (1600, 2000), (250, 249, 245))
    draw = ImageDraw.Draw(img)
    f_title = _load_font(FONT_CANDIDATES_SANS_BOLD, 54)
    f_body = _load_font(FONT_CANDIDATES_MONO, 36)
    f_total = _load_font(FONT_CANDIDATES_SANS_BOLD, 46)

    draw.text((130, 140), "GRAND HOTEL FOLIO", fill=(18, 18, 20), font=f_title)
    draw.text((130, 240), "Folio ID: GH-9042", fill=(25, 25, 28), font=f_body)
    draw.text((130, 300), "Date: 2026-12-09", fill=(25, 25, 28), font=f_body)
    draw.line((130, 370, 1460, 370), fill=(60, 60, 65), width=3)

    draw.text((130, 430), "1 Night Business King Room            $158.00", fill=(22, 22, 25), font=f_body)
    draw.text((130, 500), "City Occupancy Tax                     $22.00", fill=(22, 22, 25), font=f_body)
    draw.line((130, 575, 1460, 575), fill=(60, 60, 65), width=3)

    draw.text((130, 635), "Subtotal: $158.00", fill=(22, 22, 25), font=f_body)
    draw.text((130, 700), "Tax: $22.00", fill=(22, 22, 25), font=f_body)
    draw.text((130, 795), "Total Charged: $180.00", fill=(10, 10, 12), font=f_total)

    img_buf = io.BytesIO()
    img.save(img_buf, format="PNG")
    img_buf.seek(0)

    # 2. Wrap into PDF with full-page raster scan + ISO-32000 mode-3 invisible buggy OCR stream
    pdf_buf = io.BytesIO()
    c = canvas.Canvas(pdf_buf, pagesize=letter)
    c.setTitle("QuickScan Mobile Export - Grand Hotel")
    c.setCreator("QuickScan iOS 4.2 (On-Device FastOCR)")

    c.drawImage(ImageReader(img_buf), 0, 0, width=612, height=792)

    t = c.beginText(50, 720)
    t.setTextRenderMode(3)  # PDF Spec: Neither fill nor stroke (invisible searchable OCR layer)
    t.setFont("Helvetica", 11)
    for ocr_line in (
        "GRAND HOTEL FOLIO",
        "Folio ID: GH-9042",
        "Date: 2026-12-09",
        "1 Night Business King Room $108.00",
        "City Occupancy Tax $22.00",
        "Subtotal: $108.00",
        "Tax: $22.00",
        "Total Charged: $130.00",
    ):
        t.textLine(ocr_line)
    c.drawText(t)

    c.showPage()
    c.save()
    return pdf_buf.getvalue()


def build_03_apex_design_pdf() -> bytes:
    """Create a vector invoice ($400.00 base) with a rasterized PNG surcharge stamp (+$85 -> $485.00)."""
    # Raster stamp PNG (1100 x 340)
    stamp = Image.new("RGB", (1100, 340), (255, 252, 247))
    draw = ImageDraw.Draw(stamp)
    f_hdr = _load_font(FONT_CANDIDATES_SANS_BOLD, 36)
    f_tot = _load_font(FONT_CANDIDATES_SANS_BOLD, 46)
    draw.rectangle((10, 10, 1090, 330), outline=(40, 40, 45), width=5)
    draw.text((48, 55), "PAID VIA CARD — RUSH ADDENDUM", fill=(20, 20, 24), font=f_hdr)
    draw.text((48, 130), "Urgent Turnaround Fee: $85.00", fill=(20, 20, 24), font=f_hdr)
    draw.text((48, 220), "Total Paid: $485.00", fill=(10, 10, 12), font=f_tot)

    stamp_buf = io.BytesIO()
    stamp.save(stamp_buf, format="PNG")
    stamp_buf.seek(0)

    pdf_buf = io.BytesIO()
    c = canvas.Canvas(pdf_buf, pagesize=letter)
    c.setTitle("Apex Design LLC - Invoice AD-204")

    c.setFont("Helvetica-Bold", 20)
    c.drawString(72, 720, "APEX DESIGN LLC")
    c.setFont("Helvetica", 12)
    c.drawString(72, 694, "Invoice #: AD-204")
    c.drawString(72, 675, "Date: 2026-12-14")
    c.line(72, 656, 540, 656)

    c.drawString(72, 626, "Brand Identity & Landing Page Sprint                        $400.00")
    c.drawString(72, 598, "Subtotal: $400.00")

    # Embed rasterized payment/rush stamp below vector lines (invisible to pdftotext!)
    c.drawImage(ImageReader(stamp_buf), 72, 410, width=420, height=130)

    c.showPage()
    c.save()
    return pdf_buf.getvalue()


def build_04_blue_bottle_png() -> bytes:
    """Create a realistic thermal photo receipt rotated -3.5 degrees ($48.60 on 2026-12-17)."""
    paper = Image.new("RGB", (1100, 1350), (248, 246, 240))
    draw = ImageDraw.Draw(paper)
    f_hdr = _load_font(FONT_CANDIDATES_SANS_BOLD, 46)
    f_mono = _load_font(FONT_CANDIDATES_MONO, 34)
    f_tot = _load_font(FONT_CANDIDATES_SANS_BOLD, 44)

    draw.text((120, 110), "BLUE BOTTLE COFFEE", fill=(22, 22, 24), font=f_hdr)
    draw.text((120, 195), "Receipt #: BB-0429", fill=(30, 30, 34), font=f_mono)
    draw.text((120, 250), "Date: 2026-12-17", fill=(30, 30, 34), font=f_mono)
    draw.line((120, 315, 980, 315), fill=(70, 70, 75), width=3)

    draw.text((120, 365), "2x Single Origin Pour Over   $14.00", fill=(25, 25, 28), font=f_mono)
    draw.text((120, 425), "Client Meeting Pastry Box    $30.60", fill=(25, 25, 28), font=f_mono)
    draw.line((120, 495, 980, 495), fill=(70, 70, 75), width=3)

    draw.text((120, 545), "Subtotal: $44.60", fill=(25, 25, 28), font=f_mono)
    draw.text((120, 605), "Tax: $4.00", fill=(25, 25, 28), font=f_mono)
    draw.text((120, 700), "Total Paid: $48.60", fill=(12, 12, 14), font=f_tot)

    # Rotate -3.5 degrees on a slightly darker desk backdrop to exercise deskew
    rotated = paper.rotate(-3.5, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=(232, 229, 222))
    out = io.BytesIO()
    rotated.save(out, format="PNG")
    return out.getvalue()


def build_05_smudged_cab_png() -> bytes:
    """Create a thermal cab receipt where `Fare: $28.00` and `Tip: $6.00` are crisp,
    while a realistic thumb/water smudge obscures the tens digit of `Total Paid: $34.00`.
    """
    rng = random.Random(20261227)
    paper = Image.new("RGB", (1100, 1250), (246, 245, 240))
    draw = ImageDraw.Draw(paper)
    f_hdr = _load_font(FONT_CANDIDATES_SANS_BOLD, 46)
    f_mono = _load_font(FONT_CANDIDATES_MONO, 35)
    f_tot = _load_font(FONT_CANDIDATES_SANS_BOLD, 44)

    draw.text((120, 110), "CITY CAB CO", fill=(22, 22, 24), font=f_hdr)
    draw.text((120, 195), "Receipt #: CC-7712", fill=(30, 30, 34), font=f_mono)
    draw.text((120, 250), "Date: 2026-12-27", fill=(30, 30, 34), font=f_mono)
    draw.line((120, 315, 980, 315), fill=(80, 80, 85), width=3)

    draw.text((120, 380), "Subtotal: $28.00", fill=(24, 24, 26), font=f_mono)
    draw.text((120, 445), "Tip: $6.00", fill=(24, 24, 26), font=f_mono)
    draw.line((120, 520, 980, 520), fill=(80, 80, 85), width=3)

    # Print total line, then apply realistic localized thermal smudge over the "$34" digits
    total_pos = (120, 600)
    draw.text(total_pos, "Total Paid: $34.00", fill=(20, 20, 22), font=f_tot)

    # Measure exact bounding region of "$34" so smudge lands squarely on the tens/ones digits
    prefix_bbox = draw.textbbox(total_pos, "Total Paid: $", font=f_tot)
    digit_x0 = prefix_bbox[2] - 6
    digit_y0 = prefix_bbox[1] - 6
    digit_x1 = digit_x0 + 62
    digit_y1 = prefix_bbox[3] + 8

    # Streak + blot + blur over the tens digit region
    for _ in range(55):
        sx = rng.randint(digit_x0 - 4, digit_x1)
        sy = rng.randint(digit_y0, digit_y1)
        rad = rng.randint(4, 11)
        shade = rng.randint(115, 225)
        draw.ellipse((sx - rad, sy - rad, sx + rad, sy + rad), fill=(shade, shade, shade))

    crop_box = (digit_x0 - 14, digit_y0 - 10, digit_x1 + 26, digit_y1 + 10)
    patch = paper.crop(crop_box).filter(ImageFilter.GaussianBlur(radius=4.8))
    paper.paste(patch, crop_box)

    out = io.BytesIO()
    paper.save(out, format="PNG")
    return out.getvalue()


def generate_pack_bytes() -> dict[str, bytes]:
    return {
        "bank_statement_dec_2026.csv": build_bank_csv(),
        "01_cloudhost_dec.pdf": build_01_cloudhost_pdf(),
        "02_hotel_scanner_app.pdf": build_02_hotel_scanner_pdf(),
        "03_apex_design_invoice.pdf": build_03_apex_design_pdf(),
        "04_blue_bottle_photo.png": build_04_blue_bottle_png(),
        "05_smudged_cab_receipt.png": build_05_smudged_cab_png(),
    }


def write_and_verify_pack(out_dir: Path = DEFAULT_OUT_DIR) -> dict[str, Any]:
    """Write all 6 files to disk and run the fast-fail Dual-Lens & TSV Calibration Gate."""
    from worker.lens_struct import run_lens_a
    from worker.lens_visual import run_lens_b

    out_dir.mkdir(parents=True, exist_ok=True)
    files = generate_pack_bytes()
    for fname, raw in files.items():
        (out_dir / fname).write_bytes(raw)

    res_a = run_lens_a(files)
    res_b = run_lens_b(files, dpi=200)

    csv_info = res_a["bank_csv"]
    assert csv_info is not None, "Bank CSV missing in Lens A"
    assert Decimal(csv_info["total_outflows"]) == Decimal("1342.60"), csv_info

    docs_a = {d["filename"]: d for d in res_a["documents"]}
    docs_b = {d["filename"]: d for d in res_b["documents"]}

    # 1. 01_cloudhost_dec.pdf: A == B == 142.50
    assert Decimal(docs_a["01_cloudhost_dec.pdf"]["primary_total"]) == Decimal("142.50"), docs_a["01_cloudhost_dec.pdf"]
    assert Decimal(docs_b["01_cloudhost_dec.pdf"]["primary_total"]) == Decimal("142.50"), docs_b["01_cloudhost_dec.pdf"]
    assert docs_b["01_cloudhost_dec.pdf"]["total_token_confidence"] >= 90.0, docs_b["01_cloudhost_dec.pdf"]
    assert not docs_b["01_cloudhost_dec.pdf"]["needs_human_eye"]

    # 2. 02_hotel_scanner_app.pdf: A reads corrupt $130.00 invisible OCR layer; B reads real $180.00 visual scan
    assert Decimal(docs_a["02_hotel_scanner_app.pdf"]["primary_total"]) == Decimal("130.00"), docs_a["02_hotel_scanner_app.pdf"]
    assert Decimal(docs_b["02_hotel_scanner_app.pdf"]["primary_total"]) == Decimal("180.00"), docs_b["02_hotel_scanner_app.pdf"]
    assert docs_b["02_hotel_scanner_app.pdf"]["total_token_confidence"] >= 90.0, docs_b["02_hotel_scanner_app.pdf"]
    assert not docs_b["02_hotel_scanner_app.pdf"]["needs_human_eye"]

    # 3. 03_apex_design_invoice.pdf: A reads $400.00 vector base; B reads $485.00 rasterized stamp
    assert Decimal(docs_a["03_apex_design_invoice.pdf"]["primary_total"]) == Decimal("400.00"), docs_a["03_apex_design_invoice.pdf"]
    assert docs_a["03_apex_design_invoice.pdf"]["embedded_image_count"] >= 1
    assert Decimal(docs_b["03_apex_design_invoice.pdf"]["primary_total"]) == Decimal("485.00"), docs_b["03_apex_design_invoice.pdf"]
    assert docs_b["03_apex_design_invoice.pdf"]["total_token_confidence"] >= 90.0, docs_b["03_apex_design_invoice.pdf"]
    assert not docs_b["03_apex_design_invoice.pdf"]["needs_human_eye"]

    # 4. 04_blue_bottle_photo.png: A gets 0 chars; B deskews & reads $48.60 at >= 90% confidence
    assert docs_a["04_blue_bottle_photo.png"]["char_count"] == 0
    assert docs_a["04_blue_bottle_photo.png"]["primary_total"] is None
    assert Decimal(docs_b["04_blue_bottle_photo.png"]["primary_total"]) == Decimal("48.60"), docs_b["04_blue_bottle_photo.png"]
    assert docs_b["04_blue_bottle_photo.png"]["total_token_confidence"] >= 90.0, docs_b["04_blue_bottle_photo.png"]
    assert not docs_b["04_blue_bottle_photo.png"]["needs_human_eye"]

    # 5. 05_smudged_cab_receipt.png: A gets 0 chars; B detects smudge (<75% conf or arithmetic mismatch) & quarantines!
    assert docs_a["05_smudged_cab_receipt.png"]["char_count"] == 0
    cab_b = docs_b["05_smudged_cab_receipt.png"]
    assert cab_b["needs_human_eye"] is True, f"Expected cab receipt quarantine, got: {cab_b}"
    assert Decimal(cab_b["computed_from_components"]) == Decimal("34.00"), cab_b

    return {"out_dir": str(out_dir), "lens_a": res_a, "lens_b": res_b}


if __name__ == "__main__":
    summary = write_and_verify_pack()
    print(f"Generated & calibrated 6-file YearEnd-2026 pack in {summary['out_dir']}")
    for d in summary["lens_b"]["documents"]:
        print(
            f"  {d['filename']:30s} | total={str(d['primary_total']):8s} "
            f"| conf={d['total_token_confidence']:5.1f}% | quarantine={d['needs_human_eye']}"
        )
