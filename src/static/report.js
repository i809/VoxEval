/* Scorecard page: load the report JSON, render it as an evidence ledger. */
(() => {
  "use strict";

  const sessionId = decodeURIComponent(location.pathname.split("/").filter(Boolean).pop() || "");
  const $ = (id) => document.getElementById(id);
  const els = {
    loading: $("loading"),
    pending: $("pending"),
    error: $("error"),
    report: $("report"),
    overall: $("overall"),
    recommendation: $("recommendation"),
    candidate: $("candidate"),
    meta: $("meta"),
    summary: $("summary"),
    questionCount: $("question-count"),
    questions: $("questions"),
    downloadJson: $("download-json"),
    downloadMd: $("download-md"),
    print: $("print"),
    retry: $("retry"),
  };

  function recommendationClass(value) {
    if (value === "STRONG_YES" || value === "YES") return "ok";
    if (value === "LEAN_NO") return "warn";
    return "live";
  }

  function listBlock(title, items) {
    const wrap = document.createElement("div");
    const heading = document.createElement("h3");
    heading.textContent = title;
    wrap.append(heading);
    if (!items || !items.length) {
      const none = document.createElement("p");
      none.className = "muted small mb-0";
      none.textContent = "None noted";
      wrap.append(none);
      return wrap;
    }
    const list = document.createElement("ul");
    for (const item of items) {
      const li = document.createElement("li");
      li.textContent = item;
      list.append(li);
    }
    wrap.append(list);
    return wrap;
  }

  function questionBlock(question, index) {
    const section = document.createElement("section");
    section.className = "q-score";

    const header = document.createElement("header");
    const heading = document.createElement("h2");
    heading.textContent = `${String(index + 1).padStart(2, "0")} · ${question.topic}`;
    const score = document.createElement("span");
    score.className = "score";
    score.textContent = `${question.score}/5 · ${question.question_id}`;
    header.append(heading, score);

    const quote = document.createElement("blockquote");
    quote.className = "quote";
    quote.textContent = `“${question.evidence_quote}”`;
    const cite = document.createElement("cite");
    cite.textContent = `verbatim candidate evidence · source chunk ${question.grounded_chunk_id}`;
    quote.append(cite);

    const grid = document.createElement("div");
    grid.className = "q-grid";
    grid.append(listBlock("Strengths", question.strengths));
    grid.append(listBlock("Gaps", question.gaps));

    section.append(header, quote, grid);
    return section;
  }

  function render(report) {
    els.loading.hidden = true;
    els.pending.hidden = true;
    els.error.hidden = true;
    els.report.hidden = false;

    els.overall.textContent = Number(report.overall_score || 0).toFixed(1);
    els.recommendation.textContent = report.hire_recommendation || "";
    els.recommendation.className = `rec ${recommendationClass(report.hire_recommendation)}`;
    els.candidate.textContent = report.candidate_name || "Candidate";
    els.meta.textContent = `${report.role_title || "Role"} · session ${report.session_id || sessionId}`;
    els.summary.textContent = report.executive_summary || "";
    document.title = `${report.candidate_name || "Candidate"} · VoxEval scorecard`;

    const questions = report.question_breakdown || [];
    els.questionCount.textContent = `${questions.length} question${questions.length === 1 ? "" : "s"}`;
    els.questions.replaceChildren(...questions.map(questionBlock));

    els.downloadJson.href = `/api/report/${encodeURIComponent(sessionId)}`;
    els.downloadJson.download = `voxeval-${sessionId}.json`;
    els.downloadMd.href = `/api/report/${encodeURIComponent(sessionId)}/markdown`;
    els.downloadMd.download = `voxeval-${sessionId}.md`;
  }

  async function loadReport(deadline) {
    try {
      const response = await fetch(`/api/report/${encodeURIComponent(sessionId)}`);
      if (response.ok) {
        render(await response.json());
        return;
      }
      if (response.status === 404) {
        els.loading.hidden = true;
        els.pending.hidden = false;
        if (Date.now() < deadline) {
          setTimeout(() => loadReport(deadline), 3000);
          return;
        }
        els.pending.hidden = true;
        els.error.hidden = false;
        els.retry.hidden = false;
        els.error.textContent =
          "No scorecard yet. Finish the interview first, or check back from the sessions page.";
        return;
      }
      throw new Error(`Could not load the report (${response.status}).`);
    } catch (err) {
      els.loading.hidden = true;
      els.pending.hidden = true;
      els.error.hidden = false;
      els.retry.hidden = false;
      els.error.textContent = err.message || String(err);
    }
  }

  els.retry.addEventListener("click", () => {
    els.error.hidden = true;
    els.retry.hidden = true;
    els.loading.hidden = false;
    loadReport(Date.now() + 120000);
  });

  els.print.addEventListener("click", () => window.print());
  loadReport(Date.now() + 180000);
})();
