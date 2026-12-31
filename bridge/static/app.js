(() => {
  const STAGE_ORDER = [
    "box_sync",
    "worker_wipe_stage1",
    "dual_lens_parallel",
    "agent_reasoning",
    "mechanical_pre_gate",
    "duckdb_reconcile",
    "box_version_commit",
  ];

  const SEEDED_FILES_PREVIEW = [
    { filename: "bank_statement_dec_2026.csv", hint: "7 December bank outflows ($1,342.60 anchor)" },
    { filename: "01_cloudhost_dec.pdf", hint: "Clean vector PDF ($142.50), exposes duplicate bank debit" },
    { filename: "02_hotel_scanner_app.pdf", hint: "Scanner PDF with invisible $130 OCR bug under $180 scan" },
    { filename: "03_apex_design_invoice.pdf", hint: "Vector $400 base + rasterized +$85 rush stamp ($485.00)" },
    { filename: "04_blue_bottle_photo.png", hint: "Rotated -3.5° thermal photo ($48.60, +1d settlement lag)" },
    { filename: "05_smudged_cab_receipt.png", hint: "Smudged total digit (<75% conf) -> quarantined for Q&A" },
  ];

  let activeSource = null;

  const $ = (id) => document.getElementById(id);

  function fmtUsd(val) {
    const n = Number(val || 0);
    return "$" + n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function boxDeepLink(fileId, isLive) {
    if (!isLive || !fileId || String(fileId).startsWith("local_")) return "";
    return `https://app.box.com/file/${encodeURIComponent(String(fileId))}`;
  }

  function setStageVisual(activeStage, allDone = false) {
    const steps = document.querySelectorAll(".stage-step");
    const activeIdx = STAGE_ORDER.indexOf(activeStage === "worker_wipe_stage2" ? "duckdb_reconcile" : activeStage);
    steps.forEach((el) => {
      const st = el.getAttribute("data-stage");
      const idx = STAGE_ORDER.indexOf(st);
      el.classList.remove("active", "done");
      if (allDone || (activeIdx > idx && activeIdx !== -1)) {
        el.classList.add("done");
      } else if (idx === activeIdx) {
        el.classList.add("active");
      }
    });
  }

  function renderDefaultForensicsCards() {
    const grid = $("forensicsGrid");
    grid.innerHTML = SEEDED_FILES_PREVIEW.map(
      (f) => `
      <div class="f-card" data-preview="${escapeHtml(f.filename)}">
        <div class="f-name">${escapeHtml(f.filename)}</div>
        <div class="f-finding">${escapeHtml(f.hint)}</div>
        <div class="mono-dim">Click to inspect file &rarr;</div>
      </div>`
    ).join("");
    bindPreviewClicks();
  }

  function bindPreviewClicks() {
    document.querySelectorAll(".box-mini-link").forEach((lnk) => {
      lnk.addEventListener("click", (e) => e.stopPropagation());
    });
    document.querySelectorAll("[data-preview]").forEach((card) => {
      card.addEventListener("click", () => openFilePreview(card.getAttribute("data-preview")));
    });
  }

  async function openFilePreview(filename) {
    const modal = $("modalBackdrop");
    const title = $("modalTitle");
    const content = $("modalContent");
    title.textContent = `Box Inbox File Preview: ${filename}`;
    const url = `/api/inbox-preview/${encodeURIComponent(filename)}`;

    if (filename.endsWith(".csv")) {
      const res = await fetch(url);
      const txt = await res.text();
      content.innerHTML = `<pre>${escapeHtml(txt)}</pre>`;
    } else if (filename.endsWith(".png") || filename.endsWith(".jpg")) {
      content.innerHTML = `<img src="${url}" alt="${escapeHtml(filename)}" />`;
    } else if (filename.endsWith(".pdf")) {
      content.innerHTML = `
        <p class="mono-dim" style="margin:0 0 0.6rem">
          Tip: On <code>02_hotel_scanner_app.pdf</code>, try selecting and copying text from the PDF below. Your clipboard will copy the invisible <code>$130.00</code> scanner OCR bug while the page visually shows <code>$180.00</code>!
        </p>
        <iframe src="${url}" height="520"></iframe>`;
    }
    modal.classList.remove("hidden");
  }

  async function openEvidenceModal() {
    const modal = $("modalBackdrop");
    $("modalTitle").textContent = "Live Cryptographic & Zero-Trust Proof (GET /api/evidence)";
    $("modalContent").innerHTML = `<pre>Fetching /api/evidence...</pre>`;
    modal.classList.remove("hidden");
    const res = await fetch("/api/evidence");
    const data = await res.json();
    $("modalContent").innerHTML = `<pre>${escapeHtml(JSON.stringify(data, null, 2))}</pre>`;
  }

  function renderResult(res) {
    if (!res) return;
    const sum = res.reconciliation.summary;
    const rows = res.reconciliation.rows || [];
    const sec = res.reconciliation.security_probe || {};
    const boots = res.stage_boot_ids || {};
    const box = res.box_commit || {};
    const telem = res.agent_telemetry || {};

    // Top pills & hero badges
    $("costBadge").textContent = `~$${telem.estimated_total_run_usd || "0.0018"} / run`;
    $("pillBoxVer").textContent = `Box Output: v${box.current_version || 1}`;
    $("pillBoots").textContent = `VM Wipes: ${(boots.stage1_boot_a || "").slice(0, 6)} -> ${(boots.stage2_boot_a || "").slice(0, 6)}`;
    $("btnDownloadXlsx").classList.remove("disabled");

    // KPIs
    $("kpiTotalOutflows").textContent = fmtUsd(sum.total_bank_outflows);
    $("kpiMatchedUsd").textContent = fmtUsd(sum.verified_matched_usd);
    $("kpiMatchedCount").textContent = `${sum.verified_matched_count} of ${rows.length} rows verified to $0.00`;
    $("kpiExceptionsUsd").textContent = fmtUsd(sum.open_exceptions_usd);
    $("kpiExceptionsSub").textContent = `${sum.duplicate_charge_count} duplicate ($${sum.duplicate_charge_usd}) + ${sum.missing_receipt_count} missing ($${sum.missing_receipt_usd})`;

    if (sum.zero_unreviewed_items) {
      $("kpiQuarantinedUsd").textContent = "$0.00";
      $("kpiVarianceSub").textContent = "0 unreviewed · $0.00 variance (100% accounted for)";
      $("kpiVarianceCard").classList.add("kpi-good");
    } else {
      $("kpiQuarantinedUsd").textContent = fmtUsd(sum.needs_human_eye_usd);
      $("kpiVarianceSub").textContent = `${sum.needs_human_eye_count} awaiting human Q&A · $0.00 unexplained drift`;
      $("kpiVarianceCard").classList.remove("kpi-good");
    }
    $("headlineBanner").textContent = sum.headline;

    // Agent Q&A Panel
    const qs = res.human_questions || [];
    $("qaCountBadge").textContent = qs.length ? `${qs.length} Action Needed` : "0 Pending (All Reviewed)";
    if (qs.length === 0) {
      $("questionsContainer").innerHTML = `
        <div class="box-safety-note" style="margin:0;border-color:rgba(34,197,94,0.4);background:rgba(34,197,94,0.1)">
          All low-confidence items reviewed and persisted to SQLite! 100% of bank outflows accounted for ($0.00 variance).
        </div>`;
    } else {
      $("questionsContainer").innerHTML = qs
        .map(
          (q) => `
        <div class="qa-card">
          <div class="qa-question">${escapeHtml(q.question)}</div>
          <div class="qa-actions">
            <button class="btn-confirm" data-confirm-txn="${escapeHtml(q.txn_id)}"
              data-file="${escapeHtml(q.matched_file)}"
              data-amt="${escapeHtml(q.suggested_amount)}"
              data-cat="${escapeHtml(q.suggested_category)}"
              data-pat="${escapeHtml(q.merchant_pattern)}">
              Confirm $${escapeHtml(q.suggested_amount)} (${escapeHtml(q.suggested_category)}) &amp; Commit Box v${(box.current_version || 1) + 1}
            </button>
            <button class="btn btn-ghost" type="button" data-preview="${escapeHtml(q.matched_file)}">
              Inspect Receipt Image
            </button>
          </div>
        </div>`
        )
        .join("");
    }

    // Learned + Proposed Rules
    $("llmProviderBadge").textContent = `Model: ${telem.provider || "fallback"}/${telem.model || "n/a"} (${telem.mode || "local"})`;
    const learned = res.learned_rules || [];
    const proposed = (res.proposed_rules || []).filter(
      (pr) => !learned.some((lr) => lr.merchant_pattern === pr.merchant_pattern)
    );
    const chips = [
      ...learned.map((r) => `<span class="chip">${escapeHtml(r.merchant_pattern)} &rarr; ${escapeHtml(r.category)} (saved)</span>`),
      ...proposed.map(
        (p) =>
          `<button type="button" class="chip-propose" data-save-pat="${escapeHtml(p.merchant_pattern)}" data-save-cat="${escapeHtml(p.category)}">+ Save rule: ${escapeHtml(p.merchant_pattern)} &rarr; ${escapeHtml(p.category)}</button>`
      ),
    ];
    $("rulesContainer").innerHTML = chips.length ? chips.join("") : `<span class="chip-muted">No rules saved yet</span>`;

    // Box Version Lineage Diff Card
    const vhist = box.version_history || [];
    const isLiveBox = box.mode === "live_box_gateway";
    const inboxMeta = box.inbox_files || {};
    $("boxModeBadge").textContent = isLiveBox ? "Box LIVE (Zero-Token Gateway)" : "Local Sandbox Mode";
    const commentLine =
      box.comment_annotation && box.comment_annotation.supported
        ? `<div class="mono-dim" style="margin-bottom:0.45rem;color:#86efac">Non-destructive Box Comment posted on <code>02_hotel_scanner_app.pdf</code> (id=${escapeHtml(box.comment_annotation.comment_id)}).</div>`
        : "";
    const xlsxDeep = box.xlsx_box_url || boxDeepLink(box.xlsx_file_id, isLiveBox);
    const provDeep = box.prov_box_url || boxDeepLink(box.prov_file_id, isLiveBox);
    const boxDeepLinksRow = xlsxDeep
      ? `<div class="box-links-row">
           <a class="box-ext-link" href="${escapeHtml(xlsxDeep)}" target="_blank" rel="noopener" title="Opens in connected Box owner vault; public visitors can click Download Box .xlsx above without a Box login">Owner Box Workbook &nearr;</a>
           ${provDeep ? `<a class="box-ext-link" href="${escapeHtml(provDeep)}" target="_blank" rel="noopener" title="Opens Provenance JSON in connected Box owner vault">Owner Box Provenance &nearr;</a>` : ""}
         </div>`
      : "";
    $("boxVersionContainer").innerHTML = `
      ${commentLine}
      <div class="mono-dim">Target File: <code>${escapeHtml(box.xlsx_filename)}</code> (Box ID: <code>${escapeHtml(box.xlsx_file_id)}</code>)</div>
      ${boxDeepLinksRow}
      <table class="ver-table">
        <thead><tr><th>Ver</th><th>SHA-1 Fingerprint</th><th>Size</th><th>Timestamp (UTC)</th></tr></thead>
        <tbody>
          ${vhist
            .map(
              (v) => `
            <tr>
              <td><strong>v${escapeHtml(v.version_number)}</strong></td>
              <td><code>${escapeHtml((v.sha1 || "").slice(0, 14))}...</code></td>
              <td class="num">${escapeHtml(v.size)} B</td>
              <td><code>${escapeHtml(v.modified_at)}</code></td>
            </tr>`
            )
            .join("")}
        </tbody>
      </table>`;

    // Forensics Cards (CSV + 5 Docs)
    const dossiers = res.dossiers || [];
    const csvBoxUrl = boxDeepLink(inboxMeta["bank_statement_dec_2026.csv"]?.id, isLiveBox);
    const csvCard = `
      <div class="f-card" data-preview="bank_statement_dec_2026.csv">
        <div class="f-hdr-row">
          <div class="f-name">bank_statement_dec_2026.csv</div>
          ${csvBoxUrl ? `<a class="box-mini-link" href="${escapeHtml(csvBoxUrl)}" target="_blank" rel="noopener">Box &nearr;</a>` : ""}
        </div>
        <div class="f-lenses"><span>CSV Anchor</span><span>${fmtUsd(sum.total_bank_outflows)}</span></div>
        <div class="f-finding">7 bank statement rows parsed with exact Python Decimal cents.</div>
      </div>`;
    $("forensicsGrid").innerHTML =
      csvCard +
      dossiers
        .map((d) => {
          const cls =
            d.forensic_flag === "SMUDGED_LOW_CONFIDENCE"
              ? "f-card quarantined"
              : d.forensic_flag === "CORRUPT_PDF_OCR_LAYER" || d.forensic_flag === "RASTER_STAMP_SURCHARGE"
              ? "f-card discrepancy"
              : "f-card";
          const fBoxUrl = boxDeepLink(inboxMeta[d.filename]?.id, isLiveBox);
          return `
          <div class="${cls}" data-preview="${escapeHtml(d.filename)}">
            <div class="f-hdr-row">
              <div class="f-name">${escapeHtml(d.filename)}</div>
              ${fBoxUrl ? `<a class="box-mini-link" href="${escapeHtml(fBoxUrl)}" target="_blank" rel="noopener">Box &nearr;</a>` : ""}
            </div>
            <div class="f-lenses">
              <span>A: ${escapeHtml(d.lens_a_total || "0 chars")}</span>
              <span>B: ${escapeHtml(d.lens_b_total || "quarantined")} (${Number(d.lens_b_confidence).toFixed(0)}%)</span>
            </div>
            <div class="f-finding">${escapeHtml(d.finding)}</div>
          </div>`;
        })
        .join("");

    // Bank Ledger Table
    $("ledgerTbody").innerHTML = rows
      .map((r) => {
        const rowBoxUrl = r.matched_file ? boxDeepLink(inboxMeta[r.matched_file]?.id, isLiveBox) : "";
        const fileCell = r.matched_file
          ? `<a href="#" class="file-link" data-preview="${escapeHtml(r.matched_file)}"><code>${escapeHtml(r.matched_file)}</code></a>${
              rowBoxUrl ? ` <a class="box-mini-link" href="${escapeHtml(rowBoxUrl)}" target="_blank" rel="noopener" title="Opens in connected Box owner vault">Box &nearr;</a>` : ""
            }`
          : "None";
        return `
      <tr>
        <td><code>${escapeHtml(r.txn_id)}</code></td>
        <td><code>${escapeHtml(r.date)}</code></td>
        <td><strong>${escapeHtml(r.descriptor)}</strong></td>
        <td class="num">${fmtUsd(r.outflow)}</td>
        <td><span class="st-badge st-${escapeHtml(r.status)}">${escapeHtml(r.status)}</span></td>
        <td>${fileCell}</td>
        <td class="num">${r.verified_amount ? fmtUsd(r.verified_amount) : "N/A"}</td>
        <td>${escapeHtml(r.category)} <span class="mono-dim">(${escapeHtml(r.rule_source)})</span></td>
        <td>${escapeHtml(r.note)}</td>
      </tr>`;
      })
      .join("");

    // Attestation Grid
    $("gateVerdictBadge").textContent = res.mechanical_gate?.passed ? "6/6 Invariants Passed" : "Gate Halted";
    $("attBoot1A").textContent = boots.stage1_boot_a || "Pending";
    $("attBoot1B").textContent = boots.stage1_boot_b || "Pending";
    $("attBoot2A").textContent = boots.stage2_boot_a || "Pending";
    $("attConnCount").textContent = `${sec.granted_connection_count ?? 0} connectors granted`;
    $("att403").textContent = sec.all_connectors_403 ? "HTTP 403 Forbidden Verified" : "Local / Unprobed";
    $("attInternet").textContent = sec.all_internet_blocked ? "100% Blocked by Host Firewall" : "Local Dev Network";

    bindInteractiveButtons();
  }

  function bindInteractiveButtons() {
    bindPreviewClicks();
    document.querySelectorAll(".file-link").forEach((a) => {
      a.addEventListener("click", (e) => {
        e.preventDefault();
        openFilePreview(a.getAttribute("data-preview"));
      });
    });
    document.querySelectorAll("[data-confirm-txn]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        btn.disabled = true;
        btn.textContent = "Re-wiping Stage 2 & Committing Box v2...";
        const resp = await fetch("/api/answer", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            txn_id: btn.getAttribute("data-confirm-txn"),
            matched_file: btn.getAttribute("data-file"),
            confirmed_amount: btn.getAttribute("data-amt"),
            category: btn.getAttribute("data-cat"),
            merchant_pattern: btn.getAttribute("data-pat"),
            save_merchant_rule: true,
          }),
        });
        const data = await resp.json();
        if (data.run_id) {
          attachRunStream(data.run_id);
        }
      });
    });
    document.querySelectorAll("[data-save-pat]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const pat = btn.getAttribute("data-save-pat");
        const cat = btn.getAttribute("data-save-cat");
        await fetch("/api/rule", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ merchant_pattern: pat, category: cat }),
        });
        btn.outerHTML = `<span class="chip">${escapeHtml(pat)} &rarr; ${escapeHtml(cat)} (saved)</span>`;
      });
    });
  }

  function attachRunStream(runId) {
    if (activeSource) {
      activeSource.close();
      activeSource = null;
    }
    const btn = $("btnRunAudit");
    btn.disabled = true;
    $("btnRunLabel").textContent = "Auditing Across 3 Sprites...";
    const tag = $("pipelineStatusTag");
    tag.textContent = "RUNNING";
    tag.className = "live-tag running";

    const t0 = performance.now();
    const timerInt = setInterval(() => {
      $("pipelineTimer").textContent = `${((performance.now() - t0) / 1000).toFixed(1)}s`;
    }, 150);

    const es = new EventSource(`/api/run/${encodeURIComponent(runId)}/stream`);
    activeSource = es;

    es.onmessage = async (msg) => {
      const ev = JSON.parse(msg.data);
      if (ev.message) {
        $("liveLogBar").textContent = `[${ev.stage}] ${ev.message}`;
      }
      if (ev.stage && ev.stage !== "eof") {
        setStageVisual(ev.stage, ev.stage === "completed");
      }
      if (ev.stage === "eof") {
        es.close();
        activeSource = null;
        clearInterval(timerInt);
        btn.disabled = false;
        $("btnRunLabel").textContent = "Run Live 3-Sprite Audit";
        const jobRes = await fetch(`/api/run/${encodeURIComponent(runId)}`);
        const job = await jobRes.json();
        if (job.status === "completed" && job.result) {
          tag.textContent = `VERIFIED (${job.result.elapsed_s}s)`;
          tag.className = "live-tag done";
          setStageVisual("completed", true);
          renderResult(job.result);
        } else {
          tag.textContent = "FAILED";
          tag.className = "live-tag";
          $("liveLogBar").textContent = `Error: ${job.error || "Unknown failure"}`;
        }
      }
    };

    es.onerror = () => {
      es.close();
      activeSource = null;
      clearInterval(timerInt);
      btn.disabled = false;
      $("btnRunLabel").textContent = "Run Live 3-Sprite Audit";
    };
  }

  async function init() {
    renderDefaultForensicsCards();

    $("btnRunAudit").addEventListener("click", async () => {
      const resp = await fetch("/api/run", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      const data = await resp.json();
      if (data.run_id) {
        attachRunStream(data.run_id);
      }
    });

    $("btnResetSession").addEventListener("click", async () => {
      const resp = await fetch("/api/reset-session", { method: "POST", body: "{}" });
      const data = await resp.json();
      $("sessionBadge").textContent = data.short_session;
      window.location.reload();
    });

    $("btnEvidence").addEventListener("click", openEvidenceModal);
    $("modalClose").addEventListener("click", () => $("modalBackdrop").classList.add("hidden"));
    $("modalBackdrop").addEventListener("click", (e) => {
      if (e.target === $("modalBackdrop")) $("modalBackdrop").classList.add("hidden");
    });

    const stResp = await fetch("/api/state");
    const st = await stResp.json();
    $("sessionBadge").textContent = st.short_session;
    if (st.latest_job && st.latest_job.status === "completed" && st.latest_job.result) {
      setStageVisual("completed", true);
      $("pipelineStatusTag").textContent = `VERIFIED (${st.latest_job.result.elapsed_s}s)`;
      $("pipelineStatusTag").className = "live-tag done";
      renderResult(st.latest_job.result);
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
