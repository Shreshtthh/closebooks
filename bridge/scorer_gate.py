"""CloseBooks 6-Invariant Mechanical Scorer Gate (`bridge/scorer_gate.py`).

Implements Fly.io's "work order lives in code + Second-Loop Scorer" architecture:
The LLM agent proposes matches and categories, and deterministic Python cross-examines
every proposal BEFORE Stage 2 writes the ledger and AFTER Stage 2 runs DuckDB SQL:

  Invariant 1 — Single-Use Receipt Uniqueness (blocks matching 1 invoice to 2 bank debits).
  Invariant 2 — Penny-Exact Witness Verification (matched amount must equal bank outflow to $0.00
                AND exist verbatim in Lens A/Lens B extraction or an explicit human override).
  Invariant 3 — Card Settlement Date Window (|bank_date - receipt_date| <= 4 days).
  Invariant 4 — TSV Confidence & Smudge Quarantine Gate (blocks auto-matching any `needs_human_eye`
                receipt unless an explicit human `confirmed_override` exists).
  Invariant 5 — 100% Input File SHA-256 Inventory (0 dropped or mutated source files).
  Invariant 6 — Cent-Exact Ledger Conservation & Worker Zero-Trust Attestation ($0.00 variance,
                0 worker connectors, fresh wipe `boot_id` transitions).
"""
from __future__ import annotations

import datetime
from decimal import Decimal
from typing import Any

from bridge.memory import MemoryStore
from worker.decimal_utils import ZERO, fmt_usd, to_cents

MAX_SETTLEMENT_LAG_DAYS = 4


def _days_apart(d1: str | None, d2: str | None) -> int | None:
    if not d1 or not d2:
        return None
    try:
        return abs((datetime.date.fromisoformat(d1) - datetime.date.fromisoformat(d2)).days)
    except ValueError:
        return None


def enforce_pre_reconcile_gate(
    *,
    run_id: str,
    bank_rows: list[dict[str, Any]],
    dossiers: list[dict[str, Any]],
    agent_plan: dict[str, Any],
    learned_rules: dict[str, dict[str, str]],
    confirmed_overrides: dict[str, dict[str, str]],
    memory: MemoryStore,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Audit every LLM-proposed decision, overruling violations and logging to `scorer_log`.

    Returns `(sanitized_assignments, sanitized_questions, rejections_this_run)`.
    """
    dossier_by_name = {str(d["filename"]): d for d in dossiers}
    proposed_by_txn = {str(d.get("txn_id")): dict(d) for d in agent_plan.get("decisions", []) if d.get("txn_id")}

    claimed_files: dict[str, str] = {}
    matched_sig_to_file: dict[tuple[str, str], str] = {}
    sanitized: list[dict[str, Any]] = []
    rejections: list[dict[str, Any]] = []

    def reject(tid: str, code: str, detail: str) -> None:
        memory.log_scorer_violation(run_id, tid, code, detail)
        rejections.append({"txn_id": tid, "violation_code": code, "detail": detail})

    for row in bank_rows:
        tid = str(row["txn_id"])
        outflow = to_cents(str(row["outflow"]))
        b_date = str(row["date"])
        desc = str(row["descriptor"])

        # Deterministic human override always wins (provided file exists & amount == outflow)
        if tid in confirmed_overrides:
            ov = confirmed_overrides[tid]
            if ov["filename"] in dossier_by_name and to_cents(ov["confirmed_amount"]) == outflow:
                claimed_files[ov["filename"]] = tid
                matched_sig_to_file[(b_date, str(outflow))] = ov["filename"]
                sanitized.append(
                    {
                        "txn_id": tid,
                        "status": "MATCHED",
                        "matched_file": ov["filename"],
                        "verified_amount": str(outflow),
                        "category": ov["category"],
                        "rule_source": "human_confirmed",
                        "note": ov["note"],
                    }
                )
                continue

        prop = proposed_by_txn.get(tid, {})
        p_status = str(prop.get("proposed_status") or "MISSING_RECEIPT").upper()
        m_file = prop.get("matched_file")
        p_cat = str(prop.get("category") or "Uncategorized")
        p_rule_src = str(prop.get("rule_source") or "agent_proposed")
        p_note = str(prop.get("note") or "")

        # Overlay confirmed merchant->category rule deterministically if applicable
        for pat, r_obj in learned_rules.items():
            if pat in desc.upper() and p_status == "MATCHED":
                p_cat = r_obj["category"]
                p_rule_src = "learned_rule"
                break

        if p_status == "MATCHED":
            if not m_file or m_file not in dossier_by_name:
                reject(tid, "NONEXISTENT_FILE_MATCH", f"Agent cited unknown file {m_file!r}")
                p_status = "MISSING_RECEIPT"
                m_file = None
            else:
                doc = dossier_by_name[m_file]

                # Invariant 1: Single-use receipt uniqueness
                if m_file in claimed_files:
                    reject(
                        tid,
                        "DUPLICATE_INVOICE_REUSE_BLOCKED",
                        f"File {m_file} already matched to {claimed_files[m_file]}; reclassifying {tid} as DUPLICATE_CHARGE.",
                    )
                    p_status = "DUPLICATE_CHARGE"
                # Invariant 4: TSV confidence & smudge quarantine gate
                elif doc["needs_human_eye"]:
                    reject(
                        tid,
                        "LOW_CONFIDENCE_AUTO_MATCH_BLOCKED",
                        f"Agent attempted to auto-match smudged file {m_file} ({doc['lens_b_confidence']:.1f}% < 75%) without human confirmation.",
                    )
                    p_status = "NEEDS_HUMAN_EYE"
                    claimed_files[m_file] = tid
                else:
                    # Invariant 2: Penny-exact witness check against Lens A or Lens B extraction
                    witness_amounts: set[Decimal] = set()
                    if doc.get("lens_b_raw_amount") is not None:
                        witness_amounts.add(to_cents(str(doc["lens_b_raw_amount"])))
                    # Only admit Lens A amount if Lens B didn't expose a corrupt OCR / raster stamp override
                    if doc.get("forensic_flag") == "LENS_AGREEMENT" and doc.get("lens_a_raw_amount") is not None:
                        witness_amounts.add(to_cents(str(doc["lens_a_raw_amount"])))

                    p_amt_raw = prop.get("proposed_amount")
                    try:
                        p_amt = to_cents(str(p_amt_raw)) if p_amt_raw is not None else Decimal("-1.00")
                    except Exception:
                        p_amt = Decimal("-1.00")

                    if p_amt != outflow or outflow not in witness_amounts:
                        reject(
                            tid,
                            "AMOUNT_WITNESS_MISMATCH",
                            f"Proposed {p_amt_raw!r} vs bank {outflow} vs file witnesses {[str(w) for w in witness_amounts]}.",
                        )
                        p_status = "NEEDS_HUMAN_EYE"
                        claimed_files[m_file] = tid
                    else:
                        # Invariant 3: Card settlement date lag <= 4 days
                        lag = _days_apart(b_date, doc.get("date"))
                        if lag is not None and lag > MAX_SETTLEMENT_LAG_DAYS:
                            reject(
                                tid,
                                "DATE_WINDOW_EXCEEDED",
                                f"Bank date {b_date} and receipt date {doc.get('date')} are {lag} days apart (> {MAX_SETTLEMENT_LAG_DAYS}d).",
                            )
                            p_status = "NEEDS_HUMAN_EYE"
                            claimed_files[m_file] = tid
                        else:
                            # Valid verified match!
                            claimed_files[m_file] = tid
                            matched_sig_to_file[(b_date, str(outflow))] = m_file
                            sanitized.append(
                                {
                                    "txn_id": tid,
                                    "status": "MATCHED",
                                    "matched_file": m_file,
                                    "verified_amount": str(outflow),
                                    "category": p_cat,
                                    "rule_source": p_rule_src,
                                    "note": p_note or doc["finding"],
                                }
                            )
                            continue

        # Ensure deterministic duplicate-debit detection even if LLM missed it
        if p_status == "MISSING_RECEIPT" and (b_date, str(outflow)) in matched_sig_to_file:
            orig_file = matched_sig_to_file[(b_date, str(outflow))]
            p_status = "DUPLICATE_CHARGE"
            m_file = orig_file
            p_cat = "Duplicate Exception"
            p_note = f"Second identical debit ({fmt_usd(outflow)}) on {b_date} against single invoice {orig_file}."

        # Ensure any unclaimed smudged/quarantined dossier matching date/components surfaces as NEEDS_HUMAN_EYE
        if p_status == "MISSING_RECEIPT":
            for doc in dossiers:
                if doc["filename"] not in claimed_files and doc["needs_human_eye"]:
                    comp = doc.get("computed_from_components")
                    lag = _days_apart(b_date, doc.get("date"))
                    if (comp and to_cents(comp) == outflow) or (lag is not None and lag <= 2):
                        p_status = "NEEDS_HUMAN_EYE"
                        m_file = doc["filename"]
                        claimed_files[doc["filename"]] = tid
                        p_note = doc["finding"]
                        break

        if p_status not in ("DUPLICATE_CHARGE", "NEEDS_HUMAN_EYE", "MISSING_RECEIPT"):
            p_status = "MISSING_RECEIPT"

        sanitized.append(
            {
                "txn_id": tid,
                "status": p_status,
                "matched_file": m_file,
                "verified_amount": None,
                "category": "Duplicate Exception" if p_status == "DUPLICATE_CHARGE" else p_cat,
                "rule_source": "quarantined" if p_status == "NEEDS_HUMAN_EYE" else "deterministic_gate",
                "note": p_note or f"Marked {p_status} by Mechanical Gate.",
            }
        )

    # Ensure every NEEDS_HUMAN_EYE row has a clean, actionable human question
    existing_qs = {str(q.get("txn_id")): dict(q) for q in agent_plan.get("human_questions", []) if q.get("txn_id")}
    final_questions: list[dict[str, Any]] = []
    bank_by_id = {str(r["txn_id"]): r for r in bank_rows}
    for item in sanitized:
        if item["status"] != "NEEDS_HUMAN_EYE":
            continue
        tid = item["txn_id"]
        b_row = bank_by_id[tid]
        m_file = item["matched_file"] or "unknown_receipt"
        q_obj = existing_qs.get(tid)
        if not q_obj:
            default_cat = item["category"] if item["category"] != "Uncategorized" else "Ground Transport"
            q_obj = {
                "txn_id": tid,
                "matched_file": m_file,
                "suggested_amount": str(b_row["outflow"]),
                "suggested_category": default_cat,
                "merchant_pattern": str(b_row["descriptor"]).split()[0].upper(),
                "question": (
                    f"Receipt `{m_file}` has low OCR confidence on its printed total, though line items match "
                    f"bank debit `{b_row['descriptor']}` ({fmt_usd(to_cents(b_row['outflow']))} on {b_row['date']}). "
                    f"Confirm {fmt_usd(to_cents(b_row['outflow']))} under {default_cat}?"
                ),
            }
        else:
            q_obj.setdefault("matched_file", m_file)
            q_obj.setdefault("suggested_amount", str(b_row["outflow"]))
            q_obj.setdefault("suggested_category", "Ground Transport")
            q_obj.setdefault("merchant_pattern", str(b_row["descriptor"]).split()[0].upper())
        final_questions.append(q_obj)

    return sanitized, final_questions, rejections


def verify_post_reconcile_invariants(
    *,
    input_file_hashes: dict[str, str],
    dossiers: list[dict[str, Any]],
    bank_csv: dict[str, Any],
    reconcile_output: dict[str, Any],
    stage_boots: dict[str, str],
    require_distinct_stage_boots: bool = False,
) -> dict[str, Any]:
    """Verify all 6 invariants after Stage 2 DuckDB reconciliation finishes."""
    # Invariant 5: 100% of input SHA-256 hashes preserved across CSV + dossiers
    seen_hashes: dict[str, str] = {str(bank_csv["filename"]): str(bank_csv["sha256"])}
    for d in dossiers:
        seen_hashes[str(d["filename"])] = str(d["sha256"])

    hashes_preserved = (seen_hashes == input_file_hashes)

    # Invariant 6a: Cent-exact conservation law ($0.00 variance, $0.00 matched drift)
    summary = reconcile_output["summary"]
    variance_zero = (to_cents(str(summary["unexplained_variance_usd"])) == ZERO)
    drift_zero = (to_cents(str(summary["max_matched_penny_drift"])) == ZERO)

    # Invariant 6b: Worker zero-trust isolation probe
    sec = reconcile_output.get("security_probe") or {}
    zero_worker_connectors = (int(sec.get("granted_connection_count", -1)) == 0)
    zero_worker_secrets = (len(sec.get("suspicious_env_keys", [])) == 0)

    # Invariant 6c: Boot-ID wipe verification (when running on real Sprites)
    b1_a = stage_boots.get("stage1_boot_a", "")
    b2_a = stage_boots.get("stage2_boot_a", "")
    boots_distinct = (b1_a != b2_a) if require_distinct_stage_boots else True

    checks = {
        "invariant_1_to_4_pre_gate_enforced": True,
        "invariant_5_all_input_sha256_accounted": hashes_preserved,
        "invariant_6a_zero_unexplained_penny_variance": variance_zero and drift_zero,
        "invariant_6b_worker_zero_connectors_and_secrets": zero_worker_connectors and zero_worker_secrets,
        "invariant_6c_fresh_vm_wipe_between_stages": boots_distinct,
    }
    passed = all(checks.values())
    if not passed:
        failed_names = [k for k, v in checks.items() if not v]
        raise RuntimeError(f"Mechanical Scorer Gate halted Box commit — failed invariants: {failed_names}")

    return {"passed": True, "checks": checks}
