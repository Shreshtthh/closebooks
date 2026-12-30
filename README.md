# CloseBooks — Zero-Key Dual-Lens Year-End Book Closing on Fly.io Sprites 2 + Box

> **Disclaimer:** *Bookkeeping reconciliation & document organization only — not tax, legal, or accounting advice.*

**CloseBooks** is a zero-credential personal bookkeeping agent built on **Fly.io Sprites 2** (`Sprites-Api-Version: 2026-12-01`) and **Sprites Connectors** (**Box** + **DeepSeek / Gemini**) for **Fly.io Hack-mas 2026**.

Point CloseBooks at a messy `YearEnd-2026` Box folder of PDF invoices, crooked phone-photo receipts, and a December bank statement CSV: it wipes two internet-blocked Linux worker microVMs to golden checkpoints in parallel (`sprite.restore`), cross-examines every document through two incompatible extraction lenses (**Lens A: raw PDF/CSV streams** vs. **Lens B: 200-DPI rendered page pixels + per-token OCR**), uses an off-Sprite LLM only for semantic settlement-lag matching and 1-question human review, enforces cent-level conservation through a deterministic **6-invariant Python `Decimal` + DuckDB `DECIMAL(12,2)` gate**, and commits a rollback-able 4-tab `.xlsx` workbook back to **Box as non-destructive file versions (`v1 → v2`)**.

---

## Verify Live in 30 Seconds (For Judges)

**Live Public Workbench:** https://cb-bridge-camdn.sprites.app

```bash
# 1. Inspect live zero-trust attestation, SHA-256 dataset manifest, VM wipe boot_ids & Box version lineage:
curl -sS https://cb-bridge-camdn.sprites.app/api/evidence | jq .

# 2. Stream a live 3-Sprite hardware-wiped audit directly in your terminal (NDJSON):
curl -sSN -X POST "https://cb-bridge-camdn.sprites.app/api/run?stream=ndjson" -d '{}'
```

Or open https://cb-bridge-camdn.sprites.app in any browser (zero login required; each visitor gets an isolated `cb_sid` session and their own versioned Box output workbook):
1. Click **Run Live 3-Sprite Audit** to watch parallel `sprite.restore` wipes, **Lens A ∥ Lens B** forensics, and **Box `v1`** commit stream over SSE (`$856.10` verified + `$34.00` quarantined + `$452.50` documented exceptions = `$1,342.60`, `$0.00` unexplained variance).
2. Click **Confirm \$34.00 (Ground Transport) & Commit Box v2** on the smudged cab receipt to persist your rule in durable SQLite, re-wipe Stage 2, and bump the **exact same Box `file_id` from Version 1 → Version 2** (`$890.10` verified, `0` unreviewed, `$0.00` variance — 100% of bank outflows accounted for).
3. Click **`02_hotel_scanner_app.pdf`** in the Forensics Grid and try selecting & copying text inside the PDF viewer: your clipboard copies the invisible `$130.00` scanner OCR bug while the visual scan proves `$180.00`.

---

## Architecture & Threat Model (Why Sprites 2 + Connectors Are Load-Bearing)

```text
                       ┌────────────────────────────────────────────────────────┐
                       │         Fly.io Off-Sprite Connector Gateway            │
                       │    http://sprite.internal/v1/gateway/<provider>/...    │
                       │  • Box OAuth (label=["cb-vault"], DELETE blocked 403)  │
                       │  • DeepSeek / Gemini API (label=["cb-vault"])          │
                       └──────────────────────────▲─────────────────────────────┘
                                                  │ 0 keys in env / disk
┌─────────────────────────────────────────────────┴─────────────────────────────┐
│  Sprite 1: cb-bridge  [label: cb-vault | durable disk | --idle-timeout 5m]    │
│  • Public :8080 (`http`)  — Async 202 + 2s-heartbeat SSE Workbench & Evidence │
│  • Internal :8081 (`boxfs`) — Nonce-scoped read-only batch staging server     │
│  • SQLite WAL MemoryStore — Learned merchant rules, Q&A overrides, scorer log │
│  • 6-Invariant Decimal Scorer Gate — Rejects float drift & unverified figures │
│  • Automation `weekly-close` — Mon 09:00 PT (`--after sleep_if_woken`)        │
└───────────┬───────────────────────────────▲───────────────────────┬───────────┘
            │ Service Grant: `runner`       │ Service Grant:        │
            │ + `sprite.restore` wipe       │ `boxfs` (read-only)   │
            ▼                               │                       ▼
┌───────────────────────────────────────┐   │   ┌───────────────────────────────────────┐
│  Sprite 2: cb-worker-a [cb-worker]    │───┘   │  Sprite 3: cb-worker-b [cb-worker]    │
│  • 0 Connectors (403 on Box & LLM)    │──────▶│  • Forked from cb-worker-a@ckpt_a     │
│  • Egress: {"domain":"*","action":    │       │  • Own golden checkpoint ckpt_b       │
│            "deny"} (host firewall)    │       │  • 0 Connectors (403) + DENY-ALL      │
│  • Pass 1: Lens A (`pdftotext`, CSV)  │       │  • Pass 1: Lens B (`pdftoppm -r 200`, │
│  • Wipe #2 -> DuckDB `DECIMAL(12,2)`  │       │    Pillow deskew, `tesseract` TSV)    │
│    + 4-tab `.xlsx` + active 403 probe │       └───────────────────────────────────────┘
└───────────────────────────────────────┘
```

### Security Invariants Enforced & Proved on Every Run
1. **Zero Credentials in Any MicroVM:** Neither `cb-bridge` nor the workers hold `BOX_*`, `DEEPSEEK_*`, `GEMINI_*`, or `FLY_*` tokens in `os.environ` or on disk. All third-party calls traverse `http://sprite.internal/v1/gateway/...`, and `GET /api/evidence` runs a live env scan on every request.
2. **Total Cluster Internet Blackout (`deny-all` on All 3 Sprites):** *All three* Sprites (`cb-bridge`, `cb-worker-a`, and `cb-worker-b`) enforce `{"rules":[{"domain":"*","action":"deny"}]}` at the Fly host firewall (`bridge_egress_mode: "deny_all"`). External APIs are reachable **only** via `cb-bridge`'s `cb-vault` Connector gateway; `cb-worker-a` and `cb-worker-b` (`label: cb-worker`) have **0 granted connectors** (`connections=0, restricted=2`, `HTTP 403` verified live against `cb-bridge`'s Box & LLM gateway paths) and log host-enforced blocks on any direct internet probe:
   ```json
   {"event":"sprite_egress_decision","authority":"example.com","protocol":"dns","port":53,"decision":"deny","reason":"policy_deny"}
   ```
3. **Cryptographic Byte-Clean MicroVM Wipes (`sprite.restore`):** Before Stage 1 (`Lens A ∥ Lens B`) and again before Stage 2 (`DuckDB` reconciliation), `cb-bridge` restores workers to their golden checkpoints. Every run records three kernel `/proc/sys/kernel/random/boot_id` values (`stage1_boot_a != stage2_boot_a`), proving Stage-2 ledger math never inherits dirty filesystem state from Stage-1 PDF/image parsers.
4. **Deterministic `Decimal` Gate Outside the LLM:** Python `float` is forbidden across all accounting paths (`to_cents()` raises `TypeError` on `float`). The 6-invariant Mechanical Scorer Gate rejects any LLM proposal whose amount isn't backed by high-confidence (`>= 85%`) extraction or an explicit human override, and verifies `matched + duplicate + missing + quarantined == total_bank_outflows` to `$0.00`.

---

## Why Dual MicroVM Lenses Beat Any Single-Script Fallback

A naive script that runs `pdftotext` and only falls back to OCR when a page is empty **silently corrupts real-world financial folders** whenever a PDF *already contains* a broken text stream or a rasterized fee stamp. CloseBooks runs **Lens A** and **Lens B** simultaneously on every file:

| Seeded Box Inbox File | Lens A (`cb-worker-a`: Stream/CSV) | Lens B (`cb-worker-b`: 200-DPI Visual) | Forensic Catch & Ledger Outcome |
| :--- | :--- | :--- | :--- |
| `bank_statement_dec_2026.csv` | 7 outflows (`$1,342.60` anchor) | — | Exact cent conservation anchor |
| `01_cloudhost_dec.pdf` | `$142.50` (`INV-9921`) | `$142.50` (`96%` conf) | Matches `TXN-1201`; exposes `TXN-1202` (`$142.50`) as **`DUPLICATE_CHARGE`** |
| `02_hotel_scanner_app.pdf` | **`$130.00`** *(corrupt mode-3 invisible OCR text layer!)* | **`$180.00`** (`>=90%` conf visual render) | **Catches `$50.00` hidden scanner OCR bug**; reconciles cleanly to `TXN-1203` (`$180.00`) |
| `03_apex_design_invoice.pdf` | **`$400.00`** *(vector base fee only)* | **`$485.00`** *(reads rasterized `+$85.00` rush stamp)* | **Catches `$85.00` image-only surcharge**; reconciles cleanly to `TXN-1204` (`$485.00`) |
| `04_blue_bottle_photo.png` | `0 chars` (raw photo) | **`$48.60`** *(deskews `-3.5°` thermal photo, `>=90%` conf)* | Agent matches Dec 14 receipt to Dec 15 card settlement `TXN-1205` (`+1d` lag) |
| `05_smudged_cab_receipt.png` | `0 chars` (raw photo) | **`10.4%` token conf** on smudged total (`$28 + $6`) | Quarantined as **`NEEDS_HUMAN_EYE`** (`TXN-1207`); asks 1 human Q&A -> **Box `v2`** |
| *(No receipt in Box)* | — | — | `TXN-1206` (`B&H PHOTO`, `$310.00`) flagged as **`MISSING_RECEIPT`** |

---

## Box Partner Integration Highlights

CloseBooks treats **Box** as a versioned financial system of record rather than passive blob storage:
- **Physical Delete Protection at the Gateway:** The Sprites Box Connector blocks `DELETE` and sharing-admin calls (`HTTP 403`) at the host gateway. Original files in `/CloseBooks-2026/Inbox` can never be deleted or overwritten.
- **Live `v1 → v2` Box Version Lineage:** Initial audit uploads `Reconciled_YearEnd_2026_<session>.xlsx` via `POST upload/files/content` (strictly ordering `attributes` before `file`). Confirming the quarantined `$34.00` cab receipt uploads `v2` in place on the exact same Box `file_id` via `POST upload/files/{file_id}/content`, rendering a live SHA-1 / byte-size / timestamp `v1 → v2` diff card with clickable `https://app.box.com/file/<id>` deep links on every workbook, provenance report, and inbox source document.
- **Least-Privilege Endpoint Allowlist:** `ops/setup_connectors.py` locks the Box connector strictly to `label: ["cb-vault"]` and explicit paths (`/2.0/folders`, `/2.0/folders/*`, `/2.0/files`, `/2.0/files/*`, `/2.0/users/me`, `/upload/files/*`)—unlisted routes return `HTTP 403 {"error":"endpoint is not in allowed list"}` at the Fly host gateway.
- **Hourly Token-Refresh Resilience:** `bridge/gateway.py` gracefully handles Box's ~60s `:oauth_unreachable` asynchronous OAuth refresh window with jittered backoff and live SSE status updates while `POST /api/run` returns `202 Accepted` in `<15ms`.

---

## Sprites 2 Sleep & Penny Economics

| Component | Active Runtime per Audit | Cost per Full Audit Run | Idle / Sleeping Cost (29.9 days/mo) |
| :--- | :--- | :--- | :--- |
| `cb-bridge` + `cb-worker-a` + `cb-worker-b` | ~8–14s burst (fits 3-Sprite Free cap) | `~$0.0014` compute | Sleeps automatically (`--idle-timeout 5m`); durable storage pennies/mo |
| Off-Sprite LLM (`deepseek-chat` / `gemini-2.5-flash`) | 1 structured JSON call (~950 tokens) | `~$0.0004` tokens | `$0.00` |
| **Total** | **3 hardware-isolated VMs + 3 checkpoint wipes** | **`~$0.0018` / audit** | Weekly `weekly-close` Automation (`0 9 * * MON`, `--after sleep_if_woken`) |

---

## Repository Layout & Local / Live Commands

```text
closebooks/
├── bridge/          # cb-bridge (:8080 async SSE server, :8081 boxfs, gateway, agent brain, SQLite, Decimal gate)
├── worker/          # Air-gapped worker (:8082 runner, Lens A stream/CSV, Lens B 200-DPI OCR, DuckDB + 4-tab .xlsx)
├── seed/            # Deterministic 6-file YearEnd-2026 generator (with built-in OCR calibration gate) & Box seeder
├── ops/             # provision.sh, setup_connectors.py, preflight_check.py, deploy.sh, verify_live.py
└── tests/           # 14 unit + integration tests across Phases A–D
```

```bash
# 1. Run the full local test suite (14 tests including 200-DPI OCR calibration & adversarial LLM gate):
.venv/bin/pytest -v

# 2. Preview the Workbench locally in sandbox mode (no cloud keys needed):
CLOSEBOOKS_LOCAL_DEMO=1 .venv/bin/python -m bridge.server

# 3. Provision all 3 Sprites, lock connectors to cb-vault, run preflight, seed Box & verify live:
DEEPSEEK_API_KEY=sk-... python3 ops/setup_connectors.py <FLY_ORG_SLUG>
./ops/provision.sh <FLY_ORG_SLUG>
python3 ops/preflight_check.py <FLY_ORG_SLUG>
python3 seed/upload_seed_to_box.py <FLY_ORG_SLUG>
python3 ops/verify_live.py <FLY_ORG_SLUG>
```
