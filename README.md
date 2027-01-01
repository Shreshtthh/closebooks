# CloseBooks: Zero-Key Dual-Lens Receipt & Book-Closing Agent on Fly.io Sprites 2 + Box

> **Disclaimer:** *Bookkeeping reconciliation and document organization only, not tax, legal, or accounting advice.*

**Live Public Workbench:** https://cb-bridge-camdn.sprites.app  
**Live Cryptographic & Zero-Trust Proof Endpoint:** https://cb-bridge-camdn.sprites.app/api/evidence

---

## The Story: Why Nobody Trusts an AI Agent With Their Real Financial Folders

Every week, every business trip, every monthly credit-card statement, and especially every December year-end close, freelancers, founders, and households dump receipts into a chaotic Box folder (`Monthly-Card-Close/`, `NYC-Client-Trip/`, `Apartment-Move/`, or `YearEnd-2026/`). Inside is always the same messy real-world mix: digital SaaS PDFs, hotel folios scanned with a phone app, crooked coffee-shop receipt photos, a smudged cab receipt from a rainy night, and a bank or card CSV that has to tie out to the exact cent.

Everyone *wants* a personal AI agent that continuously reconciles those folders week after week, yet almost nobody trusts a normal AI agent to touch them. Two very rational fears stop them:

1. **Fear of irreversible damage and credential exposure:** Pointing a standard agent at your real Box account usually means handing a container an OAuth token or API key with read/write/delete scope. One hallucinated tool call or one prompt-injected invoice from a sketchy vendor could overwrite original receipts, delete records, or exfiltrate your cloud credentials.
2. **Fear of silent bad math on messy real-world documents:** Real receipts break single-pass parsers and chatbots in quiet, expensive ways:
   - Phone-scanner apps routinely bake an **invisible, buggy OCR text layer** underneath a crisp page scan (the PDF text stream says `$130.00`, while human eyes and the bank charge both say `$180.00`).
   - Contractors export a `$400.00` vector PDF invoice and slap a **rasterized `+$85.00` PNG rush-fee stamp** onto the bottom (invisible to `pdftotext`).
   - Credit cards settle **1 to 3 days after** a meal under cryptic descriptors like `SQ *BLUE BOTTLE #042`.
   - When a thermal cab receipt's total digit is smudged, a normal LLM **guesses a number anyway** instead of pausing to ask, and floating-point arithmetic silently drifts pennies.

**CloseBooks** was built to solve both problems as an **ongoing, year-round personal bookkeeping agent** on **Fly.io Sprites 2** (`Sprites-Api-Version: 2026-12-01`) and **Sprites Connectors** (**Box** + **DeepSeek / Gemini**):
- **Use it weekly, per-trip, monthly, or at year-end (and it gets smarter every run):** Point it at any Box folder of receipts/invoices and a bank CSV on demand, or let its built-in **Monday 9:00 AM `weekly-close` Sprites Automation** wake up automatically, reconcile the week's new receipt drops, and go right back to sleep. Every merchant categorization rule (`CITY CAB -> Ground Transport`) and human confirmation you approve persists on `cb-bridge`'s durable SQLite disk so future runs auto-classify repeat vendors.
- **Zero keys in any VM & total cluster internet blackout:** All 3 Sprites (`cb-bridge`, `cb-worker-a`, `cb-worker-b`) hold **zero secrets** and enforce `{"rules":[{"domain":"*","action":"deny"}]}` at the Fly host firewall. And Fly's off-Sprite Box Connector **physically blocks `DELETE` at the gateway**, so originals can never be destroyed.
- **Triangulated truth across two hardware-wiped microVMs:** Instead of trusting one parser, two zero-connector worker Sprites get wiped to golden checkpoints in parallel (`sprite.restore`) and inspect every file through two incompatible lenses simultaneously (**Lens A: raw digital PDF/CSV streams** vs. **Lens B: 200-DPI rendered page pixels + per-word OCR confidence**). Disagreements expose hidden scanner bugs and image-only fee stamps automatically, while low-confidence smudges (`<75%`) are quarantined for a 1-click human confirmation.
- **Real LLM agency bounded by deterministic `Decimal` + DuckDB SQL math:** An off-Sprite LLM resolves messy bank descriptors, settlement lags, and reusable merchant rules, while a deterministic **6-invariant Python `Decimal` + DuckDB `DECIMAL(12,2)` gate** forbids floats, blocks unverified amounts, and commits the reconciled 4-tab `.xlsx` workbook back to **Box as rollback-able file versions (`v1 -> v2`)**.

---

## Verify Live in 30 Seconds (Zero Login Required)

Open https://cb-bridge-camdn.sprites.app in any browser (every visitor automatically gets an isolated `cb_sid` session and their own versioned Box output workbook), or verify straight from your terminal:

```bash
# 1. Inspect live zero-trust attestation, SHA-256 dataset manifest, VM wipe boot_ids & Box version lineage:
curl -sS https://cb-bridge-camdn.sprites.app/api/evidence | jq .

# 2. Stream a live 3-Sprite hardware-wiped audit directly in your terminal (NDJSON):
curl -sSN -X POST "https://cb-bridge-camdn.sprites.app/api/run?stream=ndjson" -d '{}'
```

### Three Things to Try in the Live Workbench
1. Click **Run Live 3-Sprite Audit** to watch parallel `sprite.restore` wipes, **Lens A `||` Lens B** forensics, live DeepSeek reasoning, and **Box `v1`** commit stream over SSE in ~12 seconds (`$856.10` receipt-verified + `$34.00` quarantined + `$452.50` documented open exceptions = `$1,342.60`, `$0.00` unexplained variance).
2. Click **Confirm \$34.00 (Ground Transport) & Commit Box v2** on the smudged cab receipt to save your answer and `CITY CAB -> Ground Transport` rule in durable SQLite, re-wipe Stage 2, and update the **exact same Box `file_id` from Version 1 to Version 2** (`$890.10` verified, `0` unreviewed, `$0.00` variance: 100% of bank outflows accounted for). Then click **Download Box .xlsx** to inspect the 4-tab Excel workbook pulled straight from Box.
3. Click **`02_hotel_scanner_app.pdf`** in the Forensics Grid, highlight text inside the PDF viewer, press Copy, and paste it anywhere: your clipboard will literally paste the invisible `$130.00` scanner OCR bug while the page visually shows `$180.00`!

---

## Why CloseBooks Is Built Specifically for Fly.io Sprites 2 + Connectors (Not a Container Port)

Many agent demos treat a Sprite like a generic always-on Docker container with an LLM wrapper. CloseBooks is designed around the exact workload shape and security primitives that **only** Sprites 2 + Connectors make clean:

1. **Persistent Multi-Run Agent Memory + Intermittent High-Stakes Bursts:** Personal expense reconciliation isn't a 24/7 chat loop, nor is it a one-off stateless script. CloseBooks sleeps 99.9% of the week for pennies, wakes instantly whenever you finish a trip, close a monthly card statement, or hit its Monday 9:00 AM `weekly-close` Automation, remembers merchant rules you taught it months ago on its durable SQLite disk, bursts across 3 hardware-isolated Linux microVMs for ~12 seconds (`~$0.0018/run`), and goes right back to sleep.
2. **Passing the "Why Not One Python Script?" Test:**
   - **Forensic necessity:** A naive single-VM script (`run pdftotext, fall back to tesseract only if blank`) *silently corrupts* real books because `02_hotel_scanner_app.pdf` (`$130.00` corrupt OCR stream) and `03_apex_design_invoice.pdf` (`$400.00` vector text missing a `+$85.00` raster stamp) are **not blank**. Only running **Lens A** and **Lens B** side-by-side on every file catches the `$135.00` in hidden discrepancies.
   - **Blast-radius & stage isolation:** Complex C/Perl/Poppler/Tesseract binary parsers (`pdftotext`, `pdftoppm`, `tesseract`, `qpdf`, `exiftool`) are notorious CVE surfaces. Running them inside zero-connector, `deny-all` worker microVMs and **wiping `cb-worker-a` via `sprite.restore` a second time before Stage-2 DuckDB reconciliation** guarantees a hostile PDF in Stage 1 can neither reach Box/internet nor taint Stage-2 ledger math.

### Complete Sprites 2.0 & Connectors Feature Matrix Used in Production

| Sprites 2 / Connectors Primitive | How CloseBooks Uses It Live | Why Simplistic Containers / Serverless Fall Short |
| :--- | :--- | :--- |
| **Off-Sprite Connector Gateway** (`http://sprite.internal/v1/gateway/...`) | `cb-bridge` calls **Box** (native OAuth connector) and **DeepSeek / Gemini** (Custom API connector, hot-swappable with 0 code changes) with **0 keys in `os.environ` or on disk**. | Standard containers hold raw `BOX_ACCESS_TOKEN` and `LLM_API_KEY` in env vars where any RCE or log dump leaks them. |
| **Label-Scoped Access Policies & Endpoint Allowlists** (`PUT /v1/oauth/connections/{id}`) | Both connectors lock `allow_all: false, sprite_labels: ["cb-vault"]`. Box restricts `allowed_endpoints` to `/2.0/folders*`, `/2.0/files*`, `/2.0/users/me`, and `/upload/files/*`; `DELETE` and unlisted paths return `HTTP 403` at the host gateway. | In-app "read-only mode" flags can be bypassed if an agent process is compromised; host-gateway `403` enforcement cannot. |
| **Golden Checkpoints & Copy-on-Write Forking** (`checkpoint create` + `sprites fork`) | `cb-worker-a` pre-bakes `poppler-utils`, `tesseract-ocr`, `qpdf`, `exiftool`, `duckdb`, `pdfplumber`, `Pillow`, and `openpyxl` into golden checkpoint `v1`. `cb-worker-b` is forked from `cb-worker-a@v1` and given its own golden checkpoint `v1` (fitting 100% inside the 3-Sprite Free plan!). | Rebuilding heavy OCR + DuckDB images or spinning cold containers from scratch adds bloat; forked Sprites share pre-baked state and wake in ~1s. |
| **Zero-Token Lifecycle Capability Grants** (`sprite.restore` & `sprite.start`) | `cb-bridge` holds `sprite.restore` and `sprite.start` service grants (`cb-vault -> cb-worker`). It wakes cold workers and restores both in parallel in `~1.5s` before Stage 1, then wipes `cb-worker-a` again before Stage 2 (verified by fresh kernel `boot_id`s). | Orchestrating sandbox resets on traditional clouds requires putting an admin cloud API token inside the orchestrator VM. |
| **Internal Network Service Grants** (`*.sprite.internal` mesh) | `cb-bridge` stages run files on internal read-only `:8081` (`http://boxfs--cb-bridge.sprite.internal`, `cb-worker -> cb-vault`) under a 128-bit nonce, and dispatches tasks to `:8082` (`http://runner--cb-worker-{a,b}.sprite.internal`, `cb-vault -> cb-worker`). Workers block public access (`url_auth: sprite` -> `302`). | Zero VPC/WireGuard boilerplate, zero exposed worker ports, and works cleanly even while direct public internet is blocked. |
| **Total Cluster Host Egress Blackout + Audit Logs** (`network-policy` + `/policy/network/audit`) | **All 3 Sprites** (`cb-bridge`, `cb-worker-a`, `cb-worker-b`) run under `{"rules":[{"domain":"*","action":"deny"}]}`! Direct DNS/IP egress from any VM is blocked by the Fly host and logged as `sprite_egress_decision: deny`. | In-guest `iptables` rules can be altered by root inside a container; Sprites 2 enforces egress outside the guest VM boundary. |
| **Durable Disks vs. Disposable Overlays** | `cb-bridge` keeps durable SQLite WAL (`memory.db`: learned merchant rules, Q&A overrides, isolated visitor sessions, Second-Loop Scorer discrepancy log), while worker writable overlays reset on every `sprite.restore`. | Cleanly separates persistent personal agent learning from untrusted ephemeral file processing. |
| **Async `202` + `2s` SSE Heartbeats, Spend Limits & Automations** | `--idle-timeout 5m` + `<15ms` `202 Accepted` + `2s` SSE heartbeats defeat the `100s` TTFB cliff and `60s` Box `:oauth_unreachable` hourly refresh; monthly `spend-limit` caps (`$2`/`$1`/`$1`) guard billing; `weekly-close` (`0 9 * * MON`, `--after sleep_if_woken`) runs unattended. | Eliminates gateway timeouts during cold wakes or OAuth refreshes while preserving near-zero idle cost. |

---

## Architecture & Zero-Trust Data Flow

```text
                       ┌────────────────────────────────────────────────────────┐
                       │         Fly.io Off-Sprite Connector Gateway            │
                       │    http://sprite.internal/v1/gateway/<provider>/...    │
                       │  * Box OAuth (label=["cb-vault"], DELETE blocked 403)  │
                       │  * DeepSeek / Gemini API (label=["cb-vault"])          │
                       └──────────────────────────▲─────────────────────────────┘
                                                  │ 0 keys in env or disk
┌─────────────────────────────────────────────────┴─────────────────────────────┐
│  Sprite 1: cb-bridge  [label: cb-vault | Egress: DENY-ALL | durable disk]     │
│  * Public :8080 (`http`)  - Async 202 + 2s-heartbeat SSE Workbench & Evidence │
│  * Internal :8081 (`boxfs`) - Nonce-scoped read-only batch staging server     │
│  * SQLite WAL MemoryStore - Learned merchant rules, Q&A overrides, scorer log │
│  * 6-Invariant Decimal Scorer Gate - Rejects float drift & unverified figures │
│  * Automation `weekly-close` - Mon 09:00 PT (`--after sleep_if_woken`)        │
└───────────┬───────────────────────────────▲───────────────────────┬───────────┘
            │ Grants: `runner`,             │ Grant: `boxfs`        │
            │ `sprite.start`,               │ (read-only pull)      │
            │ `sprite.restore`              │                       │
            ▼                               │                       ▼
┌───────────────────────────────────────┐   │   ┌───────────────────────────────────────┐
│  Sprite 2: cb-worker-a [cb-worker]    │───┘   │  Sprite 3: cb-worker-b [cb-worker]    │
│  * 0 Connectors (403 on Box & LLM)    │──────▶│  * Forked from cb-worker-a@v1         │
│  * Egress: {"domain":"*","action":    │       │  * Own golden checkpoint v1           │
│            "deny"} (host firewall)    │       │  * 0 Connectors (403) + DENY-ALL      │
│  * Stage 1: Lens A (`pdftotext`, CSV) │       │  * Stage 1: Lens B (`pdftoppm -r 200`,│
│  * Wipe #2 -> DuckDB `DECIMAL(12,2)`  │       │    Pillow deskew, `tesseract` TSV)    │
│    + 4-tab `.xlsx` + active 403 probe │       └───────────────────────────────────────┘
└───────────────────────────────────────┘
```

### Live Host-Enforced Security Proof (Recorded on Every Run)
- **Bridge secret scan (`GET /api/evidence`):** `zero_secrets_in_bridge_env: true`, `bridge_egress_mode: "deny_all"`.
- **Worker self-probe (executed inside Stage-2 worker):** `granted_connection_count: 0` (`flyctl sprites connectors list` -> `connections=0, restricted=2`), `all_connectors_403: true` against `cb-bridge`'s Box and DeepSeek gateway URLs, and `all_internet_blocked: true` across DNS and raw IP probes, generating host-level audit entries:
  ```json
  {"event":"sprite_egress_decision","authority":"example.com","protocol":"dns","port":53,"decision":"deny","reason":"policy_deny"}
  ```
- **Kernel `boot_id` wipe proof:** `stage1_boot_a` (e.g. `62e663e4...`) != `stage2_boot_a` (e.g. `984cdc86...`).

---

## Dual-Lens Forensic Dataset: All 6 Real-World Bookkeeping Traps Caught

| Seeded Box Inbox File | Lens A (`cb-worker-a`: Stream/CSV) | Lens B (`cb-worker-b`: 200-DPI Visual) | Forensic Catch & Ledger Outcome |
| :--- | :--- | :--- | :--- |
| `bank_statement_dec_2026.csv` | 7 outflows (`$1,342.60` anchor) | N/A (CSV) | Exact cent conservation anchor |
| `01_cloudhost_dec.pdf` | `$142.50` (`INV-9921`) | `$142.50` (`96%` conf) | Matches `TXN-1201`; exposes second `$142.50` debit `TXN-1202` as **`DUPLICATE_CHARGE`** |
| `02_hotel_scanner_app.pdf` | **`$130.00`** *(corrupt invisible mode-3 OCR text layer!)* | **`$180.00`** (`>=90%` conf visual render) | **Catches `$50.00` hidden scanner OCR bug**; reconciles cleanly to `TXN-1203` (`$180.00`) |
| `03_apex_design_invoice.pdf` | **`$400.00`** *(vector base fee only)* | **`$485.00`** *(reads rasterized `+$85.00` rush stamp)* | **Catches `$85.00` image-only surcharge**; reconciles cleanly to `TXN-1204` (`$485.00`) |
| `04_blue_bottle_photo.png` | `0 chars` (raw photo) | **`$48.60`** *(deskews `-3.5 deg` photo, `>=90%` conf)* | Agent pairs Dec 14 receipt to Dec 15 `SQ *BLUE BOTTLE #042` `TXN-1205` (`+1d` settlement lag) |
| `05_smudged_cab_receipt.png` | `0 chars` (raw photo) | **`10.4%` token conf** on smudged total (`$28 + $6`) | Quarantined as **`NEEDS_HUMAN_EYE`** (`TXN-1207`); asks 1 human Q&A -> **Box `v2`** |
| *(No receipt in Box)* | None | None | `TXN-1206` (`B&H PHOTO`, `$310.00`) flagged as **`MISSING_RECEIPT`** |

### Real Agency + 6-Invariant Mechanical Scorer Gate
Where an LLM shines (pairing noisy card descriptors across 1-to-4-day settlement lags, proposing reusable `MERCHANT -> Category` rules, and phrasing a 1-sentence confirmation question for smudged receipts), CloseBooks uses `deepseek-chat` (or hot-swapped `gemini-2.5-flash`). Where an LLM must **never** be trusted on its own (money math), `bridge/scorer_gate.py` enforces 6 hard invariants before any Box commit:
1. **Single-Use Receipt Uniqueness:** One receipt file cannot justify two bank debits (catches duplicate billing).
2. **Penny-Exact Witness Verification:** Every `MATCHED` amount must equal the bank outflow to `$0.00` (`TypeError` raised if a Python `float` ever enters `to_cents()`).
3. **Settlement Date Window:** `|bank_date - receipt_date| <= 4 days`.
4. **OCR Confidence Quarantine Gate:** Any receipt with `needs_human_eye == True` (`<75%` TSV token confidence on the total) is blocked from auto-matching until an explicit human override is saved in SQLite (overruled LLM guesses are logged in SQLite's **Second-Loop Scorer** table).
5. **100% Input SHA-256 Inventory:** Zero dropped, renamed, or mutated Box source files.
6. **Cent-Exact DuckDB `DECIMAL(12,2)` Conservation:** `verified_matched + duplicate_charges + missing_receipts + quarantined == total_bank_outflows` (`$0.00` variance) plus fresh worker wipe & `403` isolation attestation.

---

## Box Partner Integration: Versioned Financial Vault, Not Passive Blob Storage

- **Physical Delete Protection:** Because Fly's Box Connector blocks `DELETE` and sharing-admin endpoints (`HTTP 403`), CloseBooks operates as an append-only, non-destructive bookkeeper over `/CloseBooks-2026/Inbox` and `/CloseBooks-2026/Output/`.
- **In-Place `v1 -> v2` Box File Versioning:** Pass 1 commits `Reconciled_YearEnd_2026_<session>.xlsx` via `POST upload/files/content` (strictly ordering `attributes` before `file`). Confirming the `$34.00` cab receipt updates the **exact same Box `file_id`** via `POST upload/files/{file_id}/content`, surfacing a live `v1 -> v2` SHA-1 / byte-size / UTC diff table and direct `.xlsx` download via the Box gateway.
- **Concurrent Judge Session Isolation:** Each visitor's `cb_sid` cookie writes to an isolated workbook in `/CloseBooks-2026/Output/Judge-Runs/` so two judges testing simultaneously never collide on `v1 -> v2` transitions.
- **Hourly Token-Refresh Resilience:** `bridge/gateway.py` automatically absorbs Box's ~60s `:oauth_unreachable` hourly token-refresh window with jittered backoff and live SSE progress updates.

---

## Sprites 2 Sleep & Penny Economics

| Component | Active Burst per Audit | Cost per Full Audit Run | Idle / Sleeping Cost (29.9 days/mo) |
| :--- | :--- | :--- | :--- |
| `cb-bridge` + `cb-worker-a` + `cb-worker-b` | ~12.7s live run (fits 3-Sprite Free cap) | `~$0.0014` compute | Sleeps automatically (`--idle-timeout 5m`); pennies/mo durable disk |
| Off-Sprite LLM (`deepseek-chat` / `gemini-2.5-flash`) | 1 structured JSON call (~950 tokens) | `~$0.0004` tokens | `$0.00` |
| **Total** | **3 zero-internet VMs + 3 checkpoint wipes** | **`~$0.0018` / audit** | Weekly `weekly-close` Automation (`0 9 * * MON`, `--after sleep_if_woken`) |

---

## Repository Layout & Reproducible Commands

```text
closebooks/
├── bridge/          # cb-bridge (:8080 async SSE server, :8081 boxfs, gateway, agent brain, SQLite, Decimal gate)
├── worker/          # Air-gapped worker (:8082 runner, Lens A stream/CSV, Lens B 200-DPI OCR, DuckDB + 4-tab .xlsx)
├── seed/            # Deterministic 6-file YearEnd-2026 generator (with built-in OCR calibration gate) & Box seeder
├── ops/             # provision.sh, setup_connectors.py, preflight_check.py, deploy.sh, verify_live.py
└── tests/           # 14 unit + integration tests across Phases A-D
```

```bash
# 1. Run the full local test suite (14 tests including 200-DPI OCR calibration & adversarial LLM gate):
.venv/bin/pytest -v

# 2. Preview the Workbench locally in sandbox mode (no cloud keys needed):
CLOSEBOOKS_LOCAL_DEMO=1 .venv/bin/python -m bridge.server

# 3. Lock connectors to cb-vault, provision all 3 Sprites, run 7-point preflight, seed Box & verify live:
DEEPSEEK_API_KEY="sk-..." python3 ops/setup_connectors.py <FLY_ORG_SLUG>
./ops/provision.sh <FLY_ORG_SLUG>
python3 ops/preflight_check.py <FLY_ORG_SLUG>
python3 seed/upload_seed_to_box.py <FLY_ORG_SLUG>
python3 ops/verify_live.py <FLY_ORG_SLUG>
```
