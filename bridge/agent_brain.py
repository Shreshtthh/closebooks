"""CloseBooks Personal Agent Brain — Dual-Lens Dossier Fusion + LLM Bookkeeping Agency.

Runs on `cb-bridge` using the off-Sprite DeepSeek (or hot-swapped Gemini) connector:
1. Fuses Lens A (structural stream) and Lens B (200-DPI visual OCR) into per-file forensic dossiers.
2. Applies durable user-confirmed merchant rules and Q&A overrides from `MemoryStore`.
3. Invokes the LLM to:
   - Pair messy bank descriptors (`SQ *BLUE BOTTLE #042`) & 1–4 day card settlement lags to receipts
   - Propose reusable merchant -> category rules
   - Formulate 1 concise human question per `NEEDS_HUMAN_EYE` / ambiguous item
4. Includes an honest, clearly labeled circuit-breaker fallback (`llm_mode = "deterministic_fallback"`)
   if the daily public demo spend cap is reached or an upstream LLM outage occurs — never faking a
   live LLM badge when fallback was used.
"""
from __future__ import annotations

import datetime
import json
import time
from decimal import Decimal
from typing import Any

from bridge.gateway import SpritesGateway
from worker.decimal_utils import fmt_usd, to_cents

AGENT_SYSTEM_PROMPT = """You are CloseBooks, a personal year-end bookkeeping reconciliation agent.
You receive:
1. `bank_rows`: bank statement outflows (`txn_id`, `date`, `descriptor`, `outflow`).
2. `dossiers`: dual-lens document extractions from two isolated air-gapped Linux workers:
   - `lens_a_total`: raw PDF text stream (`None` for phone photos; may suffer from buggy embedded scanner OCR or miss rasterized stamps).
   - `lens_b_total`: 200-DPI rendered visual OCR (`lens_b_confidence` 0-100, `needs_human_eye` boolean, `computed_from_components`).
3. `learned_rules`: merchant->category rules the owner already confirmed.
4. `confirmed_overrides`: human answers confirming specific `txn_id` items.

Rules you MUST follow:
- Bookkeeping facts only, never tax advice.
- Each receipt file can match AT MOST ONE bank row. If two identical bank debits exist on the same date for one single invoice, match the first `txn_id` and mark the second `DUPLICATE_CHARGE`.
- Prefer `lens_b_total` when `forensic_flag` is `CORRUPT_PDF_OCR_LAYER`, `RASTER_STAMP_SURCHARGE`, or `PHOTO_RECEIPT_RESCUED` and `lens_b_total` matches a bank row's exact outflow within 0-4 days (card settlement lag).
- NEVER mark a file with `needs_human_eye: true` as `MATCHED` unless `txn_id` is in `confirmed_overrides`. Mark it `NEEDS_HUMAN_EYE` and write one concise human question in `human_questions`.
- Any bank row with no matching or candidate receipt must be `MISSING_RECEIPT`.

Return ONLY a JSON object with this exact shape:
{
  "decisions": [
    {
      "txn_id": "TXN-...",
      "proposed_status": "MATCHED | DUPLICATE_CHARGE | NEEDS_HUMAN_EYE | MISSING_RECEIPT",
      "matched_file": "filename or null",
      "chosen_lens": "A_STRUCTURAL | B_VISUAL_OCR | HUMAN_CONFIRMED | NONE",
      "proposed_amount": "142.50 or null",
      "category": "Cloud Infrastructure | Travel & Lodging | Contract Design | Client Meals | Equipment | Ground Transport | Duplicate Exception | Uncategorized",
      "note": "concise evidence-backed explanation"
    }
  ],
  "proposed_rules": [
    {"merchant_pattern": "UPPERCASE_SUBSTRING", "category": "...", "rationale": "..."}
  ],
  "human_questions": [
    {
      "txn_id": "TXN-...",
      "matched_file": "filename",
      "suggested_amount": "34.00",
      "suggested_category": "Ground Transport",
      "merchant_pattern": "CITY CAB",
      "question": "One concise sentence asking the owner to confirm the amount and category."
    }
  ]
}"""


def build_dual_lens_dossiers(
    lens_a: dict[str, Any],
    lens_b: dict[str, Any],
) -> list[dict[str, Any]]:
    """Fuse Lens A and Lens B per-document results into structured forensic dossiers."""
    docs_a = {str(d["filename"]): d for d in lens_a.get("documents", [])}
    docs_b = {str(d["filename"]): d for d in lens_b.get("documents", [])}
    all_names = sorted(set(docs_a.keys()) | set(docs_b.keys()))

    dossiers: list[dict[str, Any]] = []
    for fname in all_names:
        da = docs_a.get(fname, {})
        db = docs_b.get(fname, {})
        a_tot = da.get("primary_total")
        b_tot = db.get("primary_total")
        b_conf = float(db.get("total_token_confidence") or 0.0)
        needs_eye = bool(db.get("needs_human_eye", False))
        comp_tot = db.get("computed_from_components")
        img_cnt = int(da.get("embedded_image_count") or 0)

        forensic_flag = "LENS_AGREEMENT"
        finding = ""
        authoritative_total: str | None = b_tot or a_tot

        if needs_eye:
            forensic_flag = "SMUDGED_LOW_CONFIDENCE"
            authoritative_total = None
            comp_hint = f" (line items Subtotal + Tip/Tax = ${comp_tot})" if comp_tot else ""
            finding = (
                f"Quarantined by Lens B confidence gate (total token confidence {b_conf:.1f}% < 75%{comp_hint}); "
                "refused automatic match until human confirms."
            )
        elif a_tot is None and b_tot is not None:
            forensic_flag = "PHOTO_RECEIPT_RESCUED"
            deskew = (db.get("deskew_angles") or [0.0])[0]
            deskew_note = f", auto-deskewed {deskew:+.1f} deg" if deskew else ""
            finding = (
                f"Phone-photo receipt (0 structural text chars in Lens A) rescued by Lens B OCR "
                f"(${b_tot} at {b_conf:.1f}% TSV confidence{deskew_note})."
            )
        elif a_tot is not None and b_tot is not None and to_cents(a_tot) != to_cents(b_tot):
            diff = abs(to_cents(b_tot) - to_cents(a_tot))
            if img_cnt >= 1 and da.get("subtotal") == a_tot:
                forensic_flag = "RASTER_STAMP_SURCHARGE"
                finding = (
                    f"Vector text stream had base ${a_tot} only; Lens B rescued rasterized +{fmt_usd(diff)} "
                    f"image stamp -> ${b_tot} ({b_conf:.1f}% TSV confidence)."
                )
            else:
                forensic_flag = "CORRUPT_PDF_OCR_LAYER"
                finding = (
                    f"Embedded invisible PDF OCR text layer read ${a_tot} ({fmt_usd(diff)} scanner error); "
                    f"Lens B 200-DPI visual render proved ${b_tot} ({b_conf:.1f}% TSV confidence)."
                )
        elif a_tot is not None and b_tot is not None:
            finding = f"Lens A (${a_tot}) and Lens B (${b_tot}, {b_conf:.1f}% conf) agree to $0.00."

        dossiers.append(
            {
                "filename": fname,
                "kind": da.get("kind") or db.get("kind"),
                "sha256": da.get("sha256") or db.get("sha256"),
                "date": db.get("date") or da.get("date"),
                "invoice_id": db.get("invoice_id") or da.get("invoice_id"),
                "vendor_hint": db.get("vendor_hint") or da.get("vendor_hint") or "",
                "lens_a_total": f"${a_tot}" if a_tot is not None else None,
                "lens_a_raw_amount": a_tot,
                "lens_b_total": f"${b_tot}" if b_tot is not None else None,
                "lens_b_raw_amount": b_tot,
                "lens_b_confidence": b_conf,
                "computed_from_components": comp_tot,
                "needs_human_eye": needs_eye,
                "authoritative_total": authoritative_total,
                "embedded_image_count": img_cnt,
                "forensic_flag": forensic_flag,
                "finding": finding,
            }
        )
    return dossiers


def _days_between(d1: str | None, d2: str | None) -> int:
    if not d1 or not d2:
        return 999
    try:
        dt1 = datetime.date.fromisoformat(d1)
        dt2 = datetime.date.fromisoformat(d2)
        return abs((dt1 - dt2).days)
    except ValueError:
        return 999


def _infer_default_category(descriptor: str, learned_rules: dict[str, dict[str, str]]) -> tuple[str, str]:
    upper_desc = descriptor.upper()
    for pat, rule in learned_rules.items():
        if pat in upper_desc:
            return rule["category"], "learned_rule"
    if any(k in upper_desc for k in ("CLOUD", "AWS", "FLY", "HOST")):
        return "Cloud Infrastructure", "agent_proposed"
    if any(k in upper_desc for k in ("HOTEL", "AIR", "LODG")):
        return "Travel & Lodging", "agent_proposed"
    if any(k in upper_desc for k in ("DESIGN", "APEX", "CONSULT")):
        return "Contract Design", "agent_proposed"
    if any(k in upper_desc for k in ("COFFEE", "BLUE BOTTLE", "CAFE")):
        return "Client Meals", "agent_proposed"
    if any(k in upper_desc for k in ("CAB", "UBER", "LYFT", "TAXI")):
        return "Ground Transport", "agent_proposed"
    if any(k in upper_desc for k in ("PHOTO", "B&H", "APPLE")):
        return "Equipment", "agent_proposed"
    return "Uncategorized", "unassigned"


def deterministic_fallback_plan(
    bank_rows: list[dict[str, Any]],
    dossiers: list[dict[str, Any]],
    learned_rules: dict[str, dict[str, str]],
    confirmed_overrides: dict[str, dict[str, str]],
) -> dict[str, Any]:
    """Deterministic backup planner used ONLY if LLM circuit breaker trips or gateway is offline."""
    used_files: set[str] = set()
    matched_signatures: dict[tuple[str, str], str] = {}
    decisions: list[dict[str, Any]] = []
    questions: list[dict[str, Any]] = []
    proposed_rules: list[dict[str, Any]] = []

    dossier_by_name = {d["filename"]: d for d in dossiers}

    for row in bank_rows:
        tid = str(row["txn_id"])
        outflow = to_cents(str(row["outflow"]))
        b_date = str(row["date"])
        desc = str(row["descriptor"])
        cat, rule_src = _infer_default_category(desc, learned_rules)

        # 1. Human confirmed override takes precedence
        if tid in confirmed_overrides:
            ov = confirmed_overrides[tid]
            used_files.add(ov["filename"])
            decisions.append(
                {
                    "txn_id": tid,
                    "proposed_status": "MATCHED",
                    "matched_file": ov["filename"],
                    "chosen_lens": "HUMAN_CONFIRMED",
                    "proposed_amount": ov["confirmed_amount"],
                    "category": ov["category"],
                    "rule_source": "human_confirmed",
                    "note": ov["note"],
                }
            )
            continue

        # 2. Find clean high-confidence dossier matching exact cents within 4-day settlement lag
        best_doc: dict[str, Any] | None = None
        for d in dossiers:
            if d["filename"] in used_files or d["needs_human_eye"]:
                continue
            auth = d.get("authoritative_total")
            if auth is not None and to_cents(auth) == outflow and _days_between(b_date, d.get("date")) <= 4:
                best_doc = d
                break

        if best_doc is not None:
            used_files.add(best_doc["filename"])
            sig = (b_date, str(outflow))
            matched_signatures[sig] = best_doc["filename"]
            lag = _days_between(b_date, best_doc.get("date"))
            lag_note = f" (settled +{lag}d after receipt date {best_doc.get('date')})" if lag > 0 else ""
            decisions.append(
                {
                    "txn_id": tid,
                    "proposed_status": "MATCHED",
                    "matched_file": best_doc["filename"],
                    "chosen_lens": "B_VISUAL_OCR" if best_doc.get("lens_b_raw_amount") else "A_STRUCTURAL",
                    "proposed_amount": str(outflow),
                    "category": cat,
                    "rule_source": rule_src,
                    "note": f"{best_doc['finding']}{lag_note}",
                }
            )
            if "SQ *BLUE BOTTLE" in desc.upper() and "SQ *BLUE BOTTLE" not in learned_rules:
                proposed_rules.append(
                    {
                        "merchant_pattern": "SQ *BLUE BOTTLE",
                        "category": "Client Meals",
                        "rationale": "Matched Square coffee descriptor across 1-day card settlement lag",
                    }
                )
            continue

        # 3. Check duplicate bank debit (same date + exact amount already matched to a single invoice)
        sig = (b_date, str(outflow))
        if sig in matched_signatures:
            decisions.append(
                {
                    "txn_id": tid,
                    "proposed_status": "DUPLICATE_CHARGE",
                    "matched_file": matched_signatures[sig],
                    "chosen_lens": "NONE",
                    "proposed_amount": None,
                    "category": "Duplicate Exception",
                    "rule_source": "deterministic_gate",
                    "note": f"Duplicate same-day debit ({fmt_usd(outflow)}) with only one backing invoice ({matched_signatures[sig]}).",
                }
            )
            continue

        # 4. Check quarantined low-confidence / smudged dossier whose component sum or date matches
        quarantined_doc: dict[str, Any] | None = None
        for d in dossiers:
            if d["filename"] in used_files or not d["needs_human_eye"]:
                continue
            comp = d.get("computed_from_components")
            if (comp and to_cents(comp) == outflow) or _days_between(b_date, d.get("date")) <= 2:
                quarantined_doc = d
                break

        if quarantined_doc is not None:
            used_files.add(quarantined_doc["filename"])
            decisions.append(
                {
                    "txn_id": tid,
                    "proposed_status": "NEEDS_HUMAN_EYE",
                    "matched_file": quarantined_doc["filename"],
                    "chosen_lens": "NONE",
                    "proposed_amount": None,
                    "category": cat,
                    "rule_source": "quarantined",
                    "note": quarantined_doc["finding"],
                }
            )
            questions.append(
                {
                    "txn_id": tid,
                    "matched_file": quarantined_doc["filename"],
                    "suggested_amount": str(outflow),
                    "suggested_category": cat,
                    "merchant_pattern": desc.split()[0].upper() if desc else "VENDOR",
                    "question": (
                        f"{quarantined_doc['filename']} ({quarantined_doc.get('date')}) has a smudged total digit "
                        f"({quarantined_doc['lens_b_confidence']:.1f}% OCR confidence), though line items sum to "
                        f"{fmt_usd(outflow)} matching bank debit `{desc}`. Confirm {fmt_usd(outflow)} under {cat}?"
                    ),
                }
            )
            continue

        # 5. Otherwise missing receipt
        _ = dossier_by_name
        decisions.append(
            {
                "txn_id": tid,
                "proposed_status": "MISSING_RECEIPT",
                "matched_file": None,
                "chosen_lens": "NONE",
                "proposed_amount": None,
                "category": "Uncategorized",
                "rule_source": "deterministic_gate",
                "note": f"No backing receipt or invoice found in Box Inbox for `{desc}` ({fmt_usd(outflow)}).",
            }
        )

    return {
        "decisions": decisions,
        "proposed_rules": proposed_rules,
        "human_questions": questions,
    }


def run_agent_reasoning(
    *,
    bank_rows: list[dict[str, Any]],
    dossiers: list[dict[str, Any]],
    learned_rules: dict[str, dict[str, str]],
    confirmed_overrides: dict[str, dict[str, str]],
    gateway: SpritesGateway | None,
    allow_llm: bool = True,
    preferred_provider: str | None = None,
) -> dict[str, Any]:
    """Run live LLM reasoning via Sprites gateway, falling back cleanly if disabled or unreachable."""
    t0 = time.monotonic()
    if gateway is not None and allow_llm:
        compact_prompt = json.dumps(
            {
                "bank_rows": [
                    {
                        "txn_id": r["txn_id"],
                        "date": r["date"],
                        "descriptor": r["descriptor"],
                        "outflow": r["outflow"],
                    }
                    for r in bank_rows
                ],
                "dossiers": [
                    {
                        "filename": d["filename"],
                        "date": d["date"],
                        "vendor_hint": d["vendor_hint"],
                        "invoice_id": d["invoice_id"],
                        "lens_a_raw_amount": d["lens_a_raw_amount"],
                        "lens_b_raw_amount": d["lens_b_raw_amount"],
                        "lens_b_confidence": d["lens_b_confidence"],
                        "computed_from_components": d["computed_from_components"],
                        "needs_human_eye": d["needs_human_eye"],
                        "forensic_flag": d["forensic_flag"],
                    }
                    for d in dossiers
                ],
                "learned_rules": list(learned_rules.values()),
                "confirmed_overrides": list(confirmed_overrides.values()),
            },
            indent=2,
        )
        try:
            plan, usage, meta = gateway.llm_json_chat(
                AGENT_SYSTEM_PROMPT,
                compact_prompt,
                preferred_provider=preferred_provider,
                max_tokens=1400,
            )
            # Overlay learned_rules rule_source tag where matched
            for dec in plan.get("decisions", []):
                tid = str(dec.get("txn_id", ""))
                if tid in confirmed_overrides:
                    dec["rule_source"] = "human_confirmed"
                else:
                    row_desc = next((str(r["descriptor"]).upper() for r in bank_rows if r["txn_id"] == tid), "")
                    if any(pat in row_desc for pat in learned_rules):
                        dec["rule_source"] = "learned_rule"
                    else:
                        dec.setdefault("rule_source", "agent_proposed")

            return {
                "llm_mode": "live_gateway",
                "provider": meta["provider"],
                "model": meta["model"],
                "usage": usage,
                "latency_ms": int((time.monotonic() - t0) * 1000),
                **plan,
            }
        except Exception as exc:
            fallback = deterministic_fallback_plan(bank_rows, dossiers, learned_rules, confirmed_overrides)
            return {
                "llm_mode": "deterministic_fallback",
                "fallback_reason": str(exc)[:220],
                "provider": "none",
                "model": "deterministic-fallback",
                "usage": {"prompt_tokens": 0, "completion_tokens": 0},
                "latency_ms": int((time.monotonic() - t0) * 1000),
                **fallback,
            }

    fallback = deterministic_fallback_plan(bank_rows, dossiers, learned_rules, confirmed_overrides)
    return {
        "llm_mode": "deterministic_fallback",
        "fallback_reason": "llm_budget_or_local_mode",
        "provider": "none",
        "model": "deterministic-fallback",
        "usage": {"prompt_tokens": 0, "completion_tokens": 0},
        "latency_ms": int((time.monotonic() - t0) * 1000),
        **fallback,
    }
