(() => {
  const $ = (id) => document.getElementById(id);
  const form = $("upload-form"), input = $("file-input"), dropzone = $("dropzone");
  const chip = $("file-chip"), chipName = $("file-name"), chipSize = $("file-size");
  const btn = $("generate-btn"), btnLabel = btn.querySelector(".btn-label");
  const stepsEl = $("steps"), alertBox = $("alert");
  const progressContainer = $("progress-container"), progressBar = $("progress-bar");
  const progressLabel = $("progress-label"), progressPct = $("progress-pct");
  const emptyEl = $("empty"), reportEl = $("report"), segmentsReviewEl = $("segments-review");
  const historyPanel = $("history-panel"), historyList = $("history-list");
  const cancelBtn = $("cancel-btn");
  const clearReportBtn = $("clear-report-btn"), rClearBtn = $("r-clear-btn");
  const clearHistoryBtn = $("clear-history-btn");
  const batchBarEl = $("r-batch-bar"), batchTabsEl = $("r-batch-tabs"), batchCountEl = $("r-batch-count");
  const dlAllPdfsBtn = $("dl-all-pdfs");

  const ALLOWED = [".mp4", ".mov", ".webm", ".mkv", ".avi"];
  const HISTORY_KEY = "video_insights_history_v1";
  const HISTORY_MAX = 12;
  const UNAVAILABLE_VALUES = new Set([
    "", "not specified", "not mentioned", "not mentioned in the video",
    "not mentioned in the video.", "not stated", "unknown", "n/a", "none",
  ]);
  const isAvailableDetail = (v) => !UNAVAILABLE_VALUES.has(String(v ?? "").trim().toLowerCase());

  let selectedFile = null, timer = null, current = null;
  let currentGenerationAbortCtrl = null;
  let activeXhr = null;
  let activeS3Context = null;
  let activeSessionId = null;
  let pendingSegments = [];
  let batchReports = [];
  let activeBatchIndex = 0;

  // Theme toggle (initial theme is set by the inline script in index.html)
  const themeBtn = $("theme-toggle");
  function syncThemeBtn() {
    const dark = document.documentElement.dataset.theme === "dark";
    themeBtn.setAttribute("aria-label", dark ? "Switch to light mode" : "Switch to dark mode");
    themeBtn.title = themeBtn.getAttribute("aria-label");
  }
  themeBtn.addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem("vi_theme", next); } catch { /* ignore */ }
    syncThemeBtn();
  });
  syncThemeBtn();

  $("today").textContent = new Date().toLocaleDateString(undefined, {
    weekday: "long", day: "numeric", month: "long", year: "numeric",
  });

  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmtSize = (b) => (b > 1e6 ? (b / 1e6).toFixed(1) + " MB" : Math.max(1, Math.round(b / 1e3)) + " KB");
  const slug = (s) => String(s || "report").replace(/[^\w\-]+/g, "_").replace(/^_+|_+$/g, "").slice(0, 40) || "report";
  const fmtDateTime = (iso) => {
    if (!iso) return "";
    const d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    return d.toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" }) +
      " at " + d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
  };

  function showAlert(type, msg) {
    alertBox.className = `alert ${type}`;
    alertBox.textContent = msg;
    alertBox.hidden = false;
  }

  const isReviewOpen = () => Boolean(activeSessionId) || Boolean(segmentsReviewEl && !segmentsReviewEl.hidden);

  function syncUploadLock(loading = Boolean(currentGenerationAbortCtrl)) {
    const reviewOpen = isReviewOpen();
    const locked = loading || reviewOpen;
    btn.disabled = locked || !selectedFile;
    btn.classList.toggle("loading", loading);
    btnLabel.textContent = loading
      ? "Generating..."
      : (reviewOpen ? "Complete or cancel review" : "Generate report");
    input.disabled = locked;
    dropzone.classList.toggle("disabled", locked);
  }

  // File selection
  function setFile(file) {
    if (currentGenerationAbortCtrl || isReviewOpen()) return;
    alertBox.hidden = true;
    if (!file) return;
    const ext = file.name.slice(file.name.lastIndexOf(".")).toLowerCase();
    if (!ALLOWED.includes(ext) && !file.type.startsWith("video/")) {
      selectedFile = null; chip.hidden = true;
      syncUploadLock(false);
      showAlert("error", `Unsupported file type. Please choose one of: ${ALLOWED.join(", ")}`);
      return;
    }
    selectedFile = file;
    chipName.textContent = file.name;
    chipSize.textContent = fmtSize(file.size);
    chip.hidden = false;
    syncUploadLock(false);
  }
  input.addEventListener("change", () => setFile(input.files[0]));
  ["dragenter", "dragover"].forEach((ev) => dropzone.addEventListener(ev, (e) => {
    e.preventDefault();
    if (!currentGenerationAbortCtrl && !isReviewOpen()) dropzone.classList.add("drag");
  }));
  ["dragleave", "drop"].forEach((ev) => dropzone.addEventListener(ev, (e) => {
    e.preventDefault(); dropzone.classList.remove("drag"); }));
  dropzone.addEventListener("drop", (e) => {
    if (!currentGenerationAbortCtrl && !isReviewOpen()) setFile(e.dataTransfer.files[0]);
  });

  // Progress steps & bar
  function setProgress(pct, label) {
    const val = Math.min(100, Math.max(0, Math.round(pct)));
    progressBar.style.width = `${val}%`;
    progressPct.textContent = `${val}%`;
    if (label) progressLabel.textContent = label;
  }

  function setStep(n) {
    stepsEl.querySelectorAll("li").forEach((li) => {
      const i = Number(li.dataset.step);
      li.className = i < n ? "done" : i === n ? "active" : "";
    });
  }

  function setLoading(on) {
    syncUploadLock(on);
    stepsEl.hidden = !on;
    progressContainer.hidden = !on;
    if (cancelBtn) cancelBtn.hidden = !on;
    clearInterval(timer);
    if (on) {
      setProgress(0, "Starting upload...");
      setStep(0);
    }
  }

  function cancelGeneration() {
    if (currentGenerationAbortCtrl) {
      currentGenerationAbortCtrl.abort();
    }
    if (activeXhr) {
      try { activeXhr.abort(); } catch (_) {}
      activeXhr = null;
    }
    if (activeS3Context) {
      fetch("/s3/abort-upload", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(activeS3Context),
      }).catch(() => {});
      activeS3Context = null;
    }
    clearInterval(timer);
    setLoading(false);
    setProgress(0, "Cancelled");
    showAlert("info", "Document generation was cancelled.");
  }
  if (cancelBtn) cancelBtn.addEventListener("click", cancelGeneration);

  function discardActiveSession() {
    if (!activeSessionId) return;
    const sid = activeSessionId;
    activeSessionId = null;
    pendingSegments = [];
    fetch("/discard-session", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_id: sid }),
    }).catch(() => {});
  }

  function clearCurrentReport() {
    discardActiveSession();
    current = null;
    batchReports = [];
    activeBatchIndex = 0;
    if (batchBarEl) batchBarEl.hidden = true;
    if (segmentsReviewEl) segmentsReviewEl.hidden = true;
    reportEl.hidden = true;
    emptyEl.hidden = false;

    // Only reset upload/progress controls when no generation is actively running
    if (!currentGenerationAbortCtrl) {
      selectedFile = null;
      input.value = "";
      chip.hidden = true;
      dropzone.hidden = false;
      syncUploadLock(false);

      stepsEl.hidden = true;
      progressContainer.hidden = true;
      alertBox.hidden = true;
      if (cancelBtn) cancelBtn.hidden = true;
    }

    // Reset email box
    resetEmailBox();

    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  if (clearReportBtn) clearReportBtn.addEventListener("click", clearCurrentReport);
  if (rClearBtn) rClearBtn.addEventListener("click", clearCurrentReport);

  // Downloads
  function saveBlob(name, blob) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = name;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1500);
  }
  function pdfBlob(b64) {
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return new Blob([bytes], { type: "application/pdf" });
  }
  function downloadPdf(r) {
    saveBlob(`Report_${slug(r.company)}_${r.generated_at.slice(0, 10)}.pdf`, pdfBlob(r.pdf_base64));
  }
  function downloadTranscript(r) {
    const header = [
      `Company: ${r.company}`,
      `Source video: ${r.source_file}`,
      `Date and time: ${fmtDateTime(fmtDateTime ? r.generated_at : "")}`,
      "",
      "TRANSCRIPT",
      "----------",
      "",
    ].join("\r\n");
    const body = String(r.transcript || "").replace(/\r?\n/g, "\r\n");
    // BOM so Notepad opens Hindi and other non-Latin text correctly
    saveBlob(`Transcript_${slug(r.company)}_${r.generated_at.slice(0, 10)}.txt`,
      new Blob(["\ufeff", header, body, "\r\n"], { type: "text/plain;charset=utf-8" }));
  }
  $("dl-pdf").addEventListener("click", () => current && downloadPdf(current));
  $("dl-txt").addEventListener("click", () => current && downloadTranscript(current));
  if (dlAllPdfsBtn) {
    dlAllPdfsBtn.addEventListener("click", () => {
      batchReports.filter((r) => r && r.pdf_base64).forEach((rep, idx) => {
        setTimeout(() => downloadPdf(rep), idx * 250);
      });
    });
  }

  function renderBatchBar(slotMeta = null) {
    if (!batchBarEl || !batchTabsEl || !batchCountEl) return;
    const total = slotMeta ? slotMeta.length : batchReports.length;
    if (total <= 1) {
      batchBarEl.hidden = true;
      batchTabsEl.innerHTML = "";
      return;
    }
    batchBarEl.hidden = false;
    const readyCount = batchReports.filter((r) => r && r.pdf_base64).length;
    batchCountEl.textContent = readyCount === total
      ? `${total} independent company reports generated`
      : `${readyCount} of ${total} reports ready`;

    batchTabsEl.innerHTML = Array.from({ length: total }, (_, idx) => {
      const rep = batchReports[idx];
      const meta = slotMeta ? slotMeta[idx] : null;
      const seg = (rep && rep.segment) || meta || {};
      const label = (rep && rep.company) || seg.company_name || `Presentation ${idx + 1}`;
      const ts = seg.start_time ? `${seg.start_time}${seg.end_time ? "–" + seg.end_time : ""}` : "";
      const active = idx === activeBatchIndex;
      const isPending = !rep && !(meta && meta.error);
      const isErr = Boolean(!rep && meta && meta.error);
      return `
        <button class="batch-tab ${isPending ? "pending" : ""} ${isErr ? "failed" : ""}" role="tab" type="button" data-idx="${idx}" aria-selected="${active ? "true" : "false"}" ${!rep ? "disabled" : ""}>
          <span>${idx + 1}. ${esc(label)}</span>
          ${isPending ? `<span class="tab-ts">Generating…</span>` : isErr ? `<span class="tab-ts">Failed</span>` : (ts ? `<span class="tab-ts">${esc(ts)}</span>` : "")}
        </button>
      `;
    }).join("");
  }

  if (batchTabsEl) {
    batchTabsEl.addEventListener("click", (e) => {
      const tab = e.target.closest("button.batch-tab[data-idx]");
      if (!tab || tab.disabled) return;
      const idx = Number(tab.dataset.idx);
      if (!isNaN(idx) && batchReports[idx]) {
        activeBatchIndex = idx;
        renderBatchBar(window.__ehaBatchMeta || null);
        renderReport(batchReports[idx]);
      }
    });
  }

  // Render a report
  function renderReport(r) {
    current = r;
    const a = r.analysis || r;
    const ci = a.company_info || r.company_info || {};

    emptyEl.hidden = true;
    if (segmentsReviewEl) segmentsReviewEl.hidden = true;
    reportEl.hidden = false;

    const rawCompany = ci.company_name || r.company || a.company_name || "";
    const companyName = isAvailableDetail(rawCompany) ? rawCompany : "Employee Happiness Awards Report";
    const awardCategory = ci.award_category || r.category || a.award_category || a.company_category || "";
    const edition = ci.awards_edition || "Employee Happiness Awards UAE 2026";
    const industry = ci.industry || "";
    const headcount = ci.employee_headcount || "";
    const established = ci.year_of_establishment || "";
    const presenter = ci.presenter_name_and_designation || "";

    $("r-company").textContent = companyName;
    $("r-sub").textContent = isAvailableDetail(awardCategory) ? awardCategory : edition;

    const multiNoticeEl = $("r-multi-notice");
    const multiDetected = (r.multiple_presentations_detected || a.multiple_presentations_detected || "").trim();
    if (multiNoticeEl) {
      if (multiDetected) {
        multiNoticeEl.hidden = false;
        multiNoticeEl.innerHTML = `<strong>Multiple presentations detected:</strong> ${esc(multiDetected)} (Report covers only <strong>${esc(companyName)}</strong> — not shown in the downloaded PDF.)`;
      } else {
        multiNoticeEl.hidden = true;
        multiNoticeEl.textContent = "";
      }
    }

    const createdStr = fmtDateTime(r.generated_at || new Date().toISOString());
    const createdEl = $("r-created");
    if (createdEl) {
      createdEl.innerHTML = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 16 14"></polyline></svg><span>Created: ${esc(createdStr)}</span>`;
    }

    // Company details block (unnumbered; omit unavailable optional fields)
    const candidateTiles = [
      ["Company Name", rawCompany],
      ["Award Category", awardCategory],
      ["Awards Edition", edition],
      ["Industry", industry],
      ["Employee Headcount", headcount],
      ["Year of Establishment", established],
      ["Presenter Name & Designation", presenter],
    ];
    const tiles = candidateTiles.filter(([, v]) => isAvailableDetail(v));
    $("r-tiles").innerHTML = tiles.map(([k, v]) =>
      `<div class="tile"><div class="k">${esc(k)}</div><div class="v">${esc(v)}</div></div>`).join("");

    resetEmailBox();

    // 1. Executive Overview
    const execWrap = $("r-executive-overview-wrap");
    const execTextEl = $("r-executive-overview");
    const overview = a.executive_overview || a.summary || r.summary || "";
    if (execWrap && execTextEl) {
      execWrap.hidden = !overview;
      execTextEl.textContent = overview;
    }

    // 2. Employee Initiatives & Practices (Pillars)
    const pillarsWrap = $("r-pillars-wrap");
    const pillarsEl = $("r-pillars");
    const pillars = a.pillars_analysis || r.pillars_analysis || [];
    if (pillarsWrap && pillarsEl) {
      if (pillars.length > 0) {
        pillarsWrap.hidden = false;
        pillarsEl.innerHTML = pillars.map(p => `
          <div class="pillar-card">
            <div class="pillar-card-header">
              <span class="pillar-title">${esc(p.pillar_name)}</span>
            </div>
            <div class="pillar-body">${esc(p.initiatives_and_practices)}</div>
          </div>
        `).join("");
      } else {
        pillarsWrap.hidden = true;
      }
    }

    // 3. Key Findings & Impact
    const impactWrap = $("r-impact-wrap");
    const impact = a.key_findings_and_impact || r.key_findings_and_impact || {};
    const outcomes = impact.measurable_outcomes || [];
    const survey = impact.survey_and_qualitative_feedback || "";
    const progress = impact.progress_against_objectives || "";

    if (impactWrap) {
      const hasImpact = outcomes.length > 0 || survey || progress;
      impactWrap.hidden = !hasImpact;

      const tableWrap = $("r-outcomes-table-wrap");
      if (tableWrap) {
        if (outcomes.length > 0) {
          tableWrap.hidden = false;
          tableWrap.innerHTML = `
            <table class="eha-table">
              <thead>
                <tr>
                  <th>Metric / KPI</th>
                  <th>Baseline / Comparison</th>
                  <th>Reported Result</th>
                  <th>Context</th>
                </tr>
              </thead>
              <tbody>
                ${outcomes.map(o => `
                  <tr>
                    <td class="metric-name">${esc(o.metric_name)}</td>
                    <td>${esc(o.baseline_or_previous || "Not stated")}</td>
                    <td class="achieved-val">${esc(o.achieved_result)}</td>
                    <td>${esc(o.context_and_significance || "")}</td>
                  </tr>
                `).join("")}
              </tbody>
            </table>
          `;
        } else {
          tableWrap.hidden = true;
          tableWrap.innerHTML = "";
        }
      }

      const surveyWrap = $("r-survey-wrap");
      const surveyText = $("r-survey-text");
      if (surveyWrap && surveyText) {
        surveyWrap.hidden = !survey;
        surveyText.textContent = survey;
      }

      const progWrap = $("r-progress-wrap");
      const progText = $("r-progress-text");
      if (progWrap && progText) {
        progWrap.hidden = !progress;
        progText.textContent = progress;
      }
    }

    // 4. Feedback & Next Steps
    const fbWrap = $("r-feedback-wrap");
    const fb = a.feedback_and_next_steps || r.feedback_and_next_steps || {};
    const obsList = fb.key_observations || [];
    const oppList = fb.areas_of_opportunity || [];
    const stepsList = fb.suggested_next_steps || [];

    if (fbWrap) {
      fbWrap.hidden = !(obsList.length || oppList.length || stepsList.length);
      [["r-obs", obsList], ["r-opp", oppList], ["r-steps", stepsList]].forEach(([id, list]) => {
        const wrap = $(id + "-wrap");
        const el = $(id + "-list");
        if (wrap && el) {
          wrap.hidden = list.length === 0;
          el.innerHTML = list.map(x => `<li>${esc(x)}</li>`).join("");
        }
      });
    }

    // 5. Conclusion
    const concWrap = $("r-conclusion-wrap");
    const concEl = $("r-conclusion");
    const conclusion = a.conclusion || r.conclusion || "";
    if (concWrap && concEl) {
      concWrap.hidden = !conclusion;
      concEl.textContent = conclusion;
    }

    // Legacy QA fallback (if viewing an old report from history that lacks pillars)
    const legacyWrap = $("r-legacy-qa-wrap");
    const legacyEl = $("r-qa");
    if (legacyWrap && legacyEl) {
      if (pillars.length === 0 && r.qa && r.qa.length > 0) {
        legacyWrap.hidden = false;
        legacyEl.innerHTML = r.qa.map((q, i) => `
          <div class="qa-card">
            <div class="qa-label q">Finding ${i + 1}</div>
            <div class="qa-q">${esc(q.question)}</div>
            <div class="qa-label a">Analysis</div>
            <div class="qa-a">${esc(q.answer)}</div>
            ${q.reasoning ? `<div class="qa-e">${esc(q.reasoning)}</div>` : ""}
          </div>
        `).join("");
      } else {
        legacyWrap.hidden = true;
        legacyEl.innerHTML = "";
      }
    }
  }

  // History (browser only)
  function loadHistory() {
    try { return JSON.parse(localStorage.getItem(HISTORY_KEY) || "[]"); } catch { return []; }
  }
  function saveHistory(entry) {
    let list = [entry, ...loadHistory().filter((h) => h.report_id !== entry.report_id)].slice(0, HISTORY_MAX);
    while (list.length) {
      try { localStorage.setItem(HISTORY_KEY, JSON.stringify(list)); break; }
      catch { list = list.slice(0, -1); } // storage full: drop the oldest
    }
    renderHistory();
  }
  function deleteHistoryItem(id) {
    const list = loadHistory().filter((x) => x.report_id !== id);
    try {
      localStorage.setItem(HISTORY_KEY, JSON.stringify(list));
    } catch { /* ignore */ }
    renderHistory();
    if (current && current.report_id === id) {
      clearCurrentReport();
    }
  }

  function renderHistory() {
    const list = loadHistory();
    historyPanel.hidden = list.length === 0;
    $("nav-history").hidden = list.length === 0;
    historyList.innerHTML = list.map((h) => `
      <li data-id="${esc(h.report_id)}">
        <div class="h-main">
          <div class="h-title">${esc(h.company)}</div>
          <div class="h-meta">${esc(h.category || "EHA Report")}${h.generated_at ? `  |  ${esc(fmtDateTime(h.generated_at))}` : ""}</div>
        </div>
        <div class="h-actions">
          <button class="btn btn-secondary btn-sm" data-act="view" type="button">View</button>
          <button class="btn btn-secondary btn-sm" data-act="pdf" type="button">PDF</button>
          <button class="btn btn-secondary btn-sm" data-act="txt" type="button">Transcript</button>
          <button class="btn btn-danger btn-sm" data-act="del" type="button" title="Delete from history" aria-label="Delete">Delete</button>
        </div>
      </li>`).join("");
  }
  historyList.addEventListener("click", (e) => {
    const b = e.target.closest("button[data-act]");
    if (!b) return;
    const id = b.closest("li").dataset.id;
    if (b.dataset.act === "del") {
      deleteHistoryItem(id);
      return;
    }
    const h = loadHistory().find((x) => x.report_id === id);
    if (!h) return;
    if (b.dataset.act === "view") {
      batchReports = [];
      activeBatchIndex = 0;
      renderBatchBar();
      renderReport(h);
      window.scrollTo({ top: 0, behavior: "smooth" });
    }
    if (b.dataset.act === "pdf") downloadPdf(h);
    if (b.dataset.act === "txt") downloadTranscript(h);
  });
  if (clearHistoryBtn) {
    clearHistoryBtn.addEventListener("click", () => {
      try { localStorage.removeItem(HISTORY_KEY); } catch {}
      renderHistory();
    });
  }

  // Email section
  const EMAIL_KEY = "video_insights_last_email_v1";
  const EMAIL_RE = /^[A-Za-z0-9._%+\-]+@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?)*\.[A-Za-z]{2,}$/;
  const emailInput = $("email-input"), emailBtn = $("email-send"), emailGroup = $("email-group");
  const emailHint = $("email-hint"), emailStatus = $("email-status");
  const HINT_DEFAULT = "Sent from rk26.ftw@gmail.com";
  let emailSending = false;

  const validEmail = (v) => v.length <= 254 && !v.includes("..") && EMAIL_RE.test(v);

  function refreshEmailUi() {
    const v = emailInput.value.trim();
    const ok = validEmail(v);
    const showInvalid = v.length > 0 && !ok;
    emailGroup.classList.toggle("invalid", showInvalid);
    emailHint.classList.toggle("error", showInvalid);
    emailHint.textContent = showInvalid ? "Please enter a valid email address." : HINT_DEFAULT;
    emailBtn.disabled = !ok || emailSending || !current;
  }
  function setEmailStatus(type, msg) {
    emailStatus.className = `email-status ${type}`;
    emailStatus.textContent = msg;
    emailStatus.hidden = false;
  }
  function resetEmailBox() {
    emailStatus.hidden = true;
    emailSending = false;
    emailBtn.classList.remove("loading");
    emailInput.disabled = false;
    try { emailInput.value = localStorage.getItem(EMAIL_KEY) || ""; } catch { emailInput.value = ""; }
    refreshEmailUi();
  }
  async function sendEmail() {
    const to = emailInput.value.trim();
    if (!current || emailSending || !validEmail(to)) return;
    emailSending = true;
    emailStatus.hidden = true;
    emailBtn.classList.add("loading");
    emailInput.disabled = true;
    refreshEmailUi();
    try {
      const res = await fetch("/send-report", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          email: to,
          report_id: current.report_id,
          company: current.company,
          source_file: current.source_file || "",
          pdf_base64: current.pdf_base64,
        }),
      });
      let body = {};
      try { body = await res.json(); } catch { /* non-JSON response */ }
      if (!res.ok || body.status !== "success") {
        throw new Error(body.detail || `Could not send the email (HTTP ${res.status}).`);
      }
      try { localStorage.setItem(EMAIL_KEY, to); } catch { /* ignore */ }
      setEmailStatus("ok", `Report sent to ${body.recipient || to}. If you do not see it, check the spam folder.`);
    } catch (err) {
      const msg = err instanceof TypeError ? "Could not reach the server. Please make sure it is running." : err.message;
      setEmailStatus("err", msg);
    } finally {
      emailSending = false;
      emailBtn.classList.remove("loading");
      emailInput.disabled = false;
      refreshEmailUi();
    }
  }
  emailInput.addEventListener("input", () => { emailStatus.hidden = true; refreshEmailUi(); });
  emailInput.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); sendEmail(); } });
  emailBtn.addEventListener("click", sendEmail);

  // S3 Multipart Upload helpers
  const PART_SIZE = 10 * 1024 * 1024; // 10MB per part

  async function checkAppConfig() {
    try {
      const res = await fetch("/app-config");
      if (res.ok) return await res.json();
    } catch { /* ignore */ }
    return { s3_enabled: false };
  }

  async function parseResponsePayload(res, fallbackText) {
    let data = {};
    try {
      data = await res.json();
    } catch (_) {
      const text = await res.text().catch(() => "");
      data = { detail: text || `HTTP ${res.status} ${res.statusText || fallbackText}` };
    }
    return data;
  }

  function getErrorMessage(res, data, defaultMsg) {
    if (typeof data.detail === "string" && data.detail.trim()) return data.detail;
    if (Array.isArray(data.detail)) {
      return data.detail.map(d => (typeof d === "object" ? d.msg || JSON.stringify(d) : String(d))).join("; ");
    }
    if (data.error && typeof data.error.message === "string") return data.error.message;
    if (typeof data.message === "string" && data.message.trim()) return data.message;
    if (typeof data.error === "string" && data.error.trim()) return data.error;
    return `${defaultMsg} (HTTP ${res.status})`;
  }

  function uploadPartWithProgress(url, chunk, onProgress, signal) {
    return new Promise((resolve, reject) => {
      if (signal?.aborted) return reject(new DOMException("Upload aborted", "AbortError"));
      const xhr = new XMLHttpRequest();
      activeXhr = xhr;

      const onAbort = () => { try { xhr.abort(); } catch {} };
      if (signal) signal.addEventListener("abort", onAbort, { once: true });
      const cleanup = () => {
        if (activeXhr === xhr) activeXhr = null;
        if (signal) signal.removeEventListener("abort", onAbort);
      };

      xhr.open("PUT", url);
      xhr.upload.addEventListener("progress", (ev) => {
        if (ev.lengthComputable) onProgress(ev.loaded);
      });
      xhr.addEventListener("load", () => {
        cleanup();
        if (xhr.status >= 200 && xhr.status < 300) {
          const rawEtag = xhr.getResponseHeader("ETag") || xhr.getResponseHeader("etag") || "";
          const etag = rawEtag.trim().replace(/^"|"$/g, "");
          if (!etag) {
            reject(new Error("Missing ETag header from S3. Please verify S3 CORS includes ExposeHeaders: ['ETag']."));
          } else {
            resolve(etag);
          }
        } else {
          reject(new Error(`S3 upload error for part (HTTP ${xhr.status}).`));
        }
      });
      xhr.addEventListener("error", () => {
        cleanup();
        reject(new Error("Network error during S3 chunk upload."));
      });
      xhr.addEventListener("abort", () => {
        cleanup();
        reject(new DOMException("Upload aborted.", "AbortError"));
      });
      xhr.send(chunk);
    });
  }

  async function uploadToS3AndAnalyze(file, signal, focusHint = "") {
    if (signal?.aborted) throw new DOMException("Aborted", "AbortError");

    // 1. Initiate upload
    const initRes = await fetch("/s3/initiate-upload", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ filename: file.name, content_type: file.type || "video/mp4" }),
      signal,
    });
    const initData = await parseResponsePayload(initRes, "Initiate failed");
    if (!initRes.ok || initData.status !== "success") {
      throw new Error(getErrorMessage(initRes, initData, "Failed to initiate cloud storage upload."));
    }
    const { key, upload_id } = initData;
    activeS3Context = { key, upload_id };

    try {
      // 2. Upload chunks in parallel/sequence
      const totalSize = file.size;
      const numParts = Math.max(1, Math.ceil(totalSize / PART_SIZE));
      const parts = [];
      const partLoaded = new Array(numParts).fill(0);

      const updateOverallProgress = () => {
        const totalUploaded = partLoaded.reduce((a, b) => a + b, 0);
        const uploadPct = Math.min(42, (totalUploaded / totalSize) * 42);
        setProgress(uploadPct, `Uploading directly to cloud storage (${fmtSize(totalUploaded)} / ${fmtSize(totalSize)})...`);
      };

      for (let i = 1; i <= numParts; i++) {
        if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
        const start = (i - 1) * PART_SIZE;
        const end = Math.min(start + PART_SIZE, totalSize);
        const chunk = file.slice(start, end);

        // Sign part URL
        const signRes = await fetch("/s3/sign-part", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ key, upload_id, part_number: i }),
          signal,
        });
        const signData = await parseResponsePayload(signRes, "Sign part failed");
        if (!signRes.ok || signData.status !== "success") {
          throw new Error(getErrorMessage(signRes, signData, `Failed to sign upload part ${i}.`));
        }

        // Upload chunk
        const etag = await uploadPartWithProgress(signData.url, chunk, (loaded) => {
          partLoaded[i - 1] = loaded;
          updateOverallProgress();
        }, signal);
        partLoaded[i - 1] = chunk.size;
        updateOverallProgress();
        parts.push({ PartNumber: i, ETag: etag });
      }

      // 3. Complete multipart upload
      if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
      setProgress(44, "Finalizing cloud storage transfer...");
      const compRes = await fetch("/s3/complete-upload", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key, upload_id, parts }),
        signal,
      });
      const compData = await parseResponsePayload(compRes, "Complete failed");
      if (!compRes.ok || (compData.status !== "success" && compData.status !== "completed")) {
        throw new Error(getErrorMessage(compRes, compData, "Failed to finalize cloud storage upload."));
      }

      // 4. Trigger Analysis
      setStep(1);
      setProgress(45, "Reviewing spoken discussion and presentation slides...");
      let currentPct = 45;
      timer = setInterval(() => {
        if (currentPct < 75) {
          currentPct += 1.5;
          setProgress(currentPct, "Reviewing presentation content...");
        } else if (currentPct < 92) {
          currentPct += 0.5;
          setStep(2);
          setProgress(currentPct, "Creating your report and PDF...");
        }
      }, 1000);

      const analyzeRes = await fetch("/analyze-s3-video", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key, original_filename: file.name, focus_hint: focusHint || "" }),
        signal,
      });
      clearInterval(timer);
      const analyzeData = await parseResponsePayload(analyzeRes, "Analysis failed");
      if (!analyzeRes.ok || analyzeData.status !== "success") {
        throw new Error(getErrorMessage(analyzeRes, analyzeData, "Analysis failed."));
      }

      setProgress(100, "Done!");
      setStep(3);
      activeS3Context = null;
      return analyzeData;
    } catch (err) {
      if (activeS3Context) {
        fetch("/s3/abort-upload", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(activeS3Context),
        }).catch(() => {});
        activeS3Context = null;
      }
      throw err;
    }
  }

  function uploadFallbackLocal(file, signal, focusHint = "") {
    if (signal?.aborted) return Promise.reject(new DOMException("Upload aborted.", "AbortError"));
    const data = new FormData();
    data.append("file", file);
    if (focusHint) data.append("focus_hint", focusHint);

    const xhr = new XMLHttpRequest();
    activeXhr = xhr;

    const onAbort = () => { try { xhr.abort(); } catch {} };
    if (signal) signal.addEventListener("abort", onAbort, { once: true });
    const cleanup = () => {
      if (activeXhr === xhr) activeXhr = null;
      if (signal) signal.removeEventListener("abort", onAbort);
    };

    return new Promise((resolve, reject) => {
      xhr.upload.addEventListener("progress", (ev) => {
        if (ev.lengthComputable) {
          const uploadPct = (ev.loaded / ev.total) * 40;
          setProgress(uploadPct, `Uploading video (${fmtSize(ev.loaded)} / ${fmtSize(ev.total)})...`);
          if (uploadPct >= 38) setStep(1);
        }
      });

      xhr.upload.addEventListener("load", () => {
        setStep(1);
        setProgress(40, "Upload complete. Reviewing presentation...");
        let currentPct = 40;
        timer = setInterval(() => {
          if (currentPct < 75) {
            currentPct += 1.5;
            setProgress(currentPct, "Reviewing presentation content...");
          } else if (currentPct < 92) {
            currentPct += 0.5;
            setStep(2);
            setProgress(currentPct, "Creating your report and PDF...");
          }
        }, 1000);
      });

      xhr.addEventListener("load", () => {
        cleanup();
        clearInterval(timer);
        try {
          const body = JSON.parse(xhr.responseText || "{}");
          if (xhr.status >= 200 && xhr.status < 300 && body.status === "success") {
            setProgress(100, "Done!");
            setStep(3);
            resolve(body);
          } else {
            reject(new Error(body.detail || `Server error (HTTP ${xhr.status}).`));
          }
        } catch {
          reject(new Error(`Server error (HTTP ${xhr.status}).`));
        }
      });

      xhr.addEventListener("error", () => {
        cleanup();
        clearInterval(timer);
        reject(new Error("Could not reach the server. Please make sure it is running."));
      });

      xhr.addEventListener("abort", () => {
        cleanup();
        clearInterval(timer);
        reject(new DOMException("Upload aborted.", "AbortError"));
      });

      xhr.open("POST", "/generate-report");
      xhr.send(data);
    });
  }

  // Phase 2: Client-side 360p video compression
  async function compressVideoTo360p(file, onProgress, signal) {
    if (typeof MediaRecorder === "undefined" || !file || file.size < 15 * 1024 * 1024) {
      return file;
    }
    const candidates = [
      "video/webm;codecs=vp8,opus",
      "video/webm;codecs=vp9,opus",
      "video/webm",
      "video/mp4",
    ];
    let mimeType = "";
    for (const c of candidates) {
      if (MediaRecorder.isTypeSupported(c)) {
        mimeType = c;
        break;
      }
    }
    if (!mimeType) return file;

    return new Promise((resolve) => {
      let aborted = false;
      let animId = null;
      const video = document.createElement("video");
      video.preload = "metadata";
      video.src = URL.createObjectURL(file);
      video.muted = true;
      video.playsInline = true;

      function cleanup() {
        aborted = true;
        if (animId) cancelAnimationFrame(animId);
        try { video.pause(); } catch {}
        try { URL.revokeObjectURL(video.src); } catch {}
      }

      if (signal) {
        signal.addEventListener("abort", () => {
          cleanup();
          resolve(file);
        });
      }

      video.onloadedmetadata = async () => {
        if (aborted) return;
        if (video.videoHeight <= 360) {
          cleanup();
          resolve(file);
          return;
        }

        const targetHeight = 360;
        const targetWidth = Math.round((video.videoWidth / video.videoHeight) * 360) & ~1;
        const canvas = document.createElement("canvas");
        canvas.width = targetWidth;
        canvas.height = targetHeight;
        const ctx = canvas.getContext("2d");

        const canvasStream = canvas.captureStream ? canvas.captureStream(8) : null;
        if (!canvasStream) {
          cleanup();
          resolve(file);
          return;
        }

        try {
          const recorder = new MediaRecorder(canvasStream, {
            mimeType,
            videoBitsPerSecond: 350000,
          });
          const chunks = [];
          recorder.ondataavailable = (e) => {
            if (e.data && e.data.size > 0) chunks.push(e.data);
          };
          recorder.onstop = () => {
            cleanup();
            if (aborted) {
              resolve(file);
              return;
            }
            const blob = new Blob(chunks, { type: mimeType });
            if (blob.size > 0 && blob.size < file.size) {
              const ext = mimeType.includes("mp4") ? ".mp4" : ".webm";
              const newName = file.name.replace(/\.[^.]+$/, "") + "_360p" + ext;
              resolve(new File([blob], newName, { type: mimeType }));
            } else {
              resolve(file);
            }
          };

          recorder.start(500);
          video.playbackRate = 4.0;
          await video.play();

          const draw = () => {
            if (aborted || video.paused || video.ended) return;
            ctx.drawImage(video, 0, 0, targetWidth, targetHeight);
            if (onProgress && video.duration && !aborted) {
              const pct = (video.currentTime / video.duration) * 100;
              onProgress(pct);
            }
            if (!aborted) animId = requestAnimationFrame(draw);
          };
          animId = requestAnimationFrame(draw);

          video.onended = () => {
            try { recorder.stop(); } catch {}
          };
          video.onerror = () => { cleanup(); resolve(file); };
        } catch {
          cleanup();
          resolve(file);
        }
      };
      video.onerror = () => { cleanup(); resolve(file); };
    });
  }

  // Multi-presentation detection & batch execution
  const segListEl = $("seg-list"), segHeadingEl = $("seg-heading"), segSubEl = $("seg-sub");
  const segDurationEl = $("seg-duration"), segNotesEl = $("seg-notes");
  const segAddBtn = $("seg-add-btn"), segConfirmBtn = $("seg-confirm-btn"), segCancelBtn = $("seg-cancel-btn");
  const segConfirmLabel = $("seg-confirm-label"), categoryDatalist = $("eha-category-list");

  function syncConfirmButton() {
    if (!segConfirmBtn || !segConfirmLabel) return;
    const selectedCount = pendingSegments.filter((s) => s.include !== false).length;
    segConfirmBtn.disabled = selectedCount === 0;
    segConfirmLabel.textContent = selectedCount === 1
      ? "Generate 1 selected report"
      : `Generate ${selectedCount} selected reports`;
  }

  function renderSegmentCards() {
    if (!segListEl) return;
    segListEl.innerHTML = pendingSegments.map((s, idx) => {
      const confPct = Math.round((Number(s.confidence ?? 0.9) || 0.9) * 100);
      const isLow = confPct < 80 || !s.end_time;
      return `
        <div class="seg-card ${s.include === false ? "excluded" : ""}" data-seg-idx="${idx}">
          <div class="seg-card-top">
            <label class="seg-check-label">
              <input type="checkbox" data-field="include" ${s.include !== false ? "checked" : ""} />
              <span>Presentation ${idx + 1}</span>
            </label>
            <div class="seg-badges">
              ${isLow ? `<span class="seg-pill low">Verify bounds</span>` : ""}
              ${s.includes_qa ? `<span class="seg-pill">Includes Q&amp;A</span>` : ""}
            </div>
          </div>
          <div class="seg-grid">
            <div class="seg-field">
              <label>Company Name</label>
              <input type="text" data-field="company_name" value="${esc(s.company_name || "")}" placeholder="e.g. Adirondack Studios Middle East" />
            </div>
            <div class="seg-field">
              <label>Presenter &amp; Designation</label>
              <input type="text" data-field="presenter_name_and_designation" value="${esc(isAvailableDetail(s.presenter_name_and_designation) ? s.presenter_name_and_designation : "")}" placeholder="e.g. Michael Hirst, Regional Director" />
            </div>
            <div class="seg-time-row seg-field-wide">
              <div class="seg-field">
                <label>Start (MM:SS)</label>
                <input type="text" class="mono" data-field="start_time" value="${esc(s.start_time || "00:00")}" placeholder="00:00" />
              </div>
              <div class="seg-field">
                <label>End (MM:SS)</label>
                <input type="text" class="mono" data-field="end_time" value="${esc(s.end_time || "")}" placeholder="30:22" />
              </div>
            </div>
          </div>
          ${s.notes ? `<div class="seg-card-note">${esc(s.notes)}</div>` : ""}
        </div>
      `;
    }).join("");
    syncConfirmButton();
  }

  if (segListEl) {
    segListEl.addEventListener("input", (e) => {
      const card = e.target.closest(".seg-card[data-seg-idx]");
      if (!card) return;
      const idx = Number(card.dataset.segIdx);
      const seg = pendingSegments[idx];
      if (!seg) return;
      const field = e.target.dataset.field;
      if (!field) return;
      if (field === "include") {
        seg.include = e.target.checked;
        card.classList.toggle("excluded", !seg.include);
        syncConfirmButton();
      } else {
        seg[field] = e.target.value;
        seg.user_edited = true;
      }
    });
  }

  if (segAddBtn) {
    segAddBtn.addEventListener("click", () => {
      const lastEnd = pendingSegments.length ? (pendingSegments[pendingSegments.length - 1].end_time || "00:00") : "00:00";
      pendingSegments.push({
        include: true,
        company_name: "",
        award_category: "",
        presenter_name_and_designation: "",
        start_time: lastEnd,
        end_time: "",
        includes_qa: true,
        confidence: 1.0,
        user_edited: true,
        notes: "Manually added segment",
      });
      renderSegmentCards();
    });
  }

  if (segCancelBtn) {
    segCancelBtn.addEventListener("click", () => {
      clearCurrentReport();
    });
  }

  function showSegmentsReview(detectData) {
    activeSessionId = detectData.session_id;
    const rawList = Array.isArray(detectData.presentations) ? detectData.presentations : [];
    pendingSegments = rawList.length > 0
      ? rawList.map((p) => ({ ...p, include: true, user_edited: false }))
      : [{
          include: true,
          company_name: "",
          award_category: "",
          presenter_name_and_designation: "",
          start_time: "00:00",
          end_time: detectData.total_duration || "",
          includes_qa: true,
          confidence: 0.5,
          user_edited: true,
          notes: "Could not auto-confirm presentation boundaries; please enter details below.",
        }];

    if (categoryDatalist && Array.isArray(detectData.categories)) {
      categoryDatalist.innerHTML = detectData.categories.map((c) => `<option value="${esc(c)}"></option>`).join("");
    }

    if (segHeadingEl) {
      segHeadingEl.textContent = rawList.length > 1
        ? `${rawList.length} presentations detected`
        : "Verify presentation details";
    }
    if (segSubEl) {
      segSubEl.textContent = rawList.length > 1
        ? `Uncut recording (${detectData.source_file || "video"}) contains multiple organisations. Review boundaries below to generate separate reports.`
        : "Confidence was below automatic threshold. Confirm company details and start/end times before generating the report.";
    }
    if (segDurationEl) {
      if (detectData.total_duration) {
        segDurationEl.hidden = false;
        segDurationEl.textContent = `Duration ${detectData.total_duration}`;
      } else {
        segDurationEl.hidden = true;
      }
    }
    if (segNotesEl) {
      if (detectData.notes) {
        segNotesEl.hidden = false;
        segNotesEl.textContent = detectData.notes;
      } else {
        segNotesEl.hidden = true;
      }
    }

    emptyEl.hidden = true;
    reportEl.hidden = true;
    if (segmentsReviewEl) segmentsReviewEl.hidden = false;
    renderSegmentCards();
    syncUploadLock(false);
  }

  function uploadAndDetectLocal(file, signal) {
    if (signal?.aborted) return Promise.reject(new DOMException("Upload aborted.", "AbortError"));
    const data = new FormData();
    data.append("file", file);

    const xhr = new XMLHttpRequest();
    activeXhr = xhr;
    const onAbort = () => { try { xhr.abort(); } catch {} };
    if (signal) signal.addEventListener("abort", onAbort, { once: true });
    const cleanup = () => {
      if (activeXhr === xhr) activeXhr = null;
      if (signal) signal.removeEventListener("abort", onAbort);
    };

    return new Promise((resolve, reject) => {
      xhr.upload.addEventListener("progress", (ev) => {
        if (ev.lengthComputable) {
          const uploadPct = (ev.loaded / ev.total) * 28;
          setProgress(uploadPct, `Uploading video (${fmtSize(ev.loaded)} / ${fmtSize(ev.total)})...`);
        }
      });
      xhr.upload.addEventListener("load", () => {
        setStep(1);
        setProgress(30, "Scanning recording for company presentations...");
        let currentPct = 30;
        timer = setInterval(() => {
          if (currentPct < 48) {
            currentPct += 1.2;
            setProgress(currentPct, "Detecting presentation boundaries and Q&A windows...");
          }
        }, 1000);
      });
      xhr.addEventListener("load", () => {
        cleanup();
        clearInterval(timer);
        try {
          const body = JSON.parse(xhr.responseText || "{}");
          if (xhr.status >= 200 && xhr.status < 300 && body.status === "success") {
            resolve(body);
          } else {
            reject(new Error(body.detail || `Server error (HTTP ${xhr.status}).`));
          }
        } catch {
          reject(new Error(`Server error (HTTP ${xhr.status}).`));
        }
      });
      xhr.addEventListener("error", () => {
        cleanup();
        clearInterval(timer);
        reject(new Error("Could not reach the server. Please make sure it is running."));
      });
      xhr.addEventListener("abort", () => {
        cleanup();
        clearInterval(timer);
        reject(new DOMException("Upload aborted.", "AbortError"));
      });
      xhr.open("POST", "/detect-presentations");
      xhr.send(data);
    });
  }

  async function executeBatchGeneration(sessionId, segments, signal) {
    const selected = segments.filter((s) => s.include !== false);
    if (!selected.length) throw new Error("Select at least one presentation.");

    const cfg = await checkAppConfig();
    const maxWorkers = Math.max(1, Math.min(Number(cfg?.batch_max_workers || 3), selected.length));
    const total = selected.length;

    batchReports = new Array(total).fill(null);
    const slotMeta = selected.map((s) => ({
      company_name: String(s.company_name || "").trim(),
      start_time: String(s.start_time || "00:00").trim(),
      end_time: String(s.end_time || "").trim(),
      error: null,
    }));
    window.__ehaBatchMeta = slotMeta;
    activeBatchIndex = 0;

    let completed = 0;
    let firstShown = false;
    const inFlightNames = new Set();

    const refreshProgress = () => {
      const pct = 50 + (completed / total) * 48;
      const activeList = Array.from(inFlightNames).slice(0, 3).join(", ");
      const label = completed >= total
        ? "Done!"
        : activeList
          ? `${completed} of ${total} reports ready — Generating ${activeList}...`
          : `Generating ${total} independent reports...`;
      setStep(completed > 0 ? 2 : 1);
      setProgress(pct, label);
    };

    refreshProgress();

    let nextIdx = 0;
    const runWorker = async () => {
      while (nextIdx < total) {
        if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
        const idx = nextIdx++;
        const s = selected[idx];
        const cname = slotMeta[idx].company_name || `Presentation ${idx + 1}`;
        inFlightNames.add(cname);
        refreshProgress();

        try {
          const res = await fetch("/generate-segment-report", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              session_id: sessionId,
              index: idx + 1,
              total,
              segment: {
                include: true,
                company_name: cname,
                presenter_name_and_designation: String(s.presenter_name_and_designation || "").trim(),
                award_category: String(s.award_category || "").trim(),
                start_time: slotMeta[idx].start_time,
                end_time: slotMeta[idx].end_time,
                user_edited: Boolean(s.user_edited),
              },
            }),
            signal,
          });
          const body = await parseResponsePayload(res, `Failed to generate ${cname}`);
          if (!res.ok || body.status !== "success") {
            throw new Error(getErrorMessage(res, body, `Failed to generate ${cname}.`));
          }

          batchReports[idx] = body;
          saveHistory(body);
          if (!firstShown) {
            firstShown = true;
            activeBatchIndex = idx;
            renderReport(body);
          }
          renderBatchBar(slotMeta);
        } catch (err) {
          if (err.name === "AbortError" || signal?.aborted) throw err;
          slotMeta[idx].error = err.message || "Failed";
          renderBatchBar(slotMeta);
        } finally {
          inFlightNames.delete(cname);
          completed += 1;
          refreshProgress();
        }
      }
    };

    try {
      await Promise.all(Array.from({ length: maxWorkers }, () => runWorker()));
    } finally {
      activeSessionId = null;
      pendingSegments = [];
      fetch("/discard-session", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: sessionId }),
      }).catch(() => {});
    }

    const validReports = batchReports.filter(Boolean);
    if (!validReports.length) {
      const firstErr = slotMeta.find((m) => m.error)?.error || "Batch report generation failed.";
      throw new Error(firstErr);
    }
    const failedNames = slotMeta.filter((m) => m.error).map((m) => m.company_name);
    if (failedNames.length) {
      showAlert("info", `Generated ${validReports.length} of ${total} reports. Failed: ${failedNames.join(", ")}.`);
    }

    batchReports = validReports;
    window.__ehaBatchMeta = null;
    if (!firstShown) {
      activeBatchIndex = 0;
      renderReport(batchReports[0]);
    } else {
      activeBatchIndex = Math.max(0, batchReports.indexOf(current));
    }
    renderBatchBar();
    setProgress(100, "Done!");
    setStep(3);
  }

  if (segConfirmBtn) {
    segConfirmBtn.addEventListener("click", async () => {
      if (!activeSessionId) return;
      alertBox.hidden = true;
      segConfirmBtn.classList.add("loading");
      segConfirmBtn.disabled = true;
      setLoading(true);

      currentGenerationAbortCtrl = new AbortController();
      try {
        await executeBatchGeneration(activeSessionId, pendingSegments, currentGenerationAbortCtrl.signal);
      } catch (err) {
        if (err.name === "AbortError" || String(err.message).toLowerCase().includes("abort")) {
          showAlert("info", "Document generation was cancelled.");
        } else {
          showAlert("error", err.message || "An error occurred during batch generation.");
        }
      } finally {
        segConfirmBtn.classList.remove("loading");
        currentGenerationAbortCtrl = null;
        clearInterval(timer);
        setLoading(false);
        syncConfirmButton();
      }
    });
  }

  // Submit
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!selectedFile || currentGenerationAbortCtrl || isReviewOpen()) return;
    discardActiveSession();
    alertBox.hidden = true;
    setLoading(true);

    currentGenerationAbortCtrl = new AbortController();
    const { signal } = currentGenerationAbortCtrl;

    try {
      const fileToUpload = selectedFile;
      if (signal.aborted) throw new DOMException("Aborted", "AbortError");

      const focusInput = $("focus-input");
      const focusHint = focusInput ? focusInput.value.trim() : "";
      const multiDetectToggle = $("multi-detect-toggle");
      const useMultiDetect = Boolean(multiDetectToggle && multiDetectToggle.checked && !focusHint);

      const cfg = await checkAppConfig();
      if (useMultiDetect && !(cfg && cfg.s3_enabled)) {
        const detectBody = await uploadAndDetectLocal(fileToUpload, signal);
        if (!detectBody.needs_manual_review && Array.isArray(detectBody.presentations) && detectBody.presentations.length === 1) {
          await executeBatchGeneration(
            detectBody.session_id,
            [{ ...detectBody.presentations[0], include: true, user_edited: false }],
            signal,
          );
        } else {
          showSegmentsReview(detectBody);
        }
      } else {
        let body;
        if (cfg && cfg.s3_enabled) {
          body = await uploadToS3AndAnalyze(fileToUpload, signal, focusHint);
        } else {
          body = await uploadFallbackLocal(fileToUpload, signal, focusHint);
        }
        batchReports = [];
        activeBatchIndex = 0;
        renderBatchBar();
        renderReport(body);
        saveHistory(body);
      }
    } catch (err) {
      if (err.name === "AbortError" || String(err.message).toLowerCase().includes("abort")) {
        showAlert("info", "Document generation was cancelled.");
      } else {
        showAlert("error", err.message || "An error occurred.");
      }
    } finally {
      currentGenerationAbortCtrl = null;
      activeXhr = null;
      clearInterval(timer);
      setLoading(false);
    }
  });

  renderHistory();
})();
