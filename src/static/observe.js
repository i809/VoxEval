/* Operations dashboard: metrics, session event timeline, scorecard details. */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  let selected = null;

  async function getJSON(url) {
    const response = await fetch(url, { cache: "no-store" });
    if (!response.ok) throw new Error(`${url} -> ${response.status}`);
    return response.json();
  }

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function fmtMs(value) {
    return value == null ? "" : `${Number(value).toFixed(0)} ms`;
  }

  async function renderCards() {
    try {
      const [summary, health] = await Promise.all([
        getJSON("/api/observability/summary"),
        getJSON("/api/health"),
      ]);
      const timings = summary.timings || {};
      const items = [
        ["Sessions", summary.sessions_total],
        ["Completed", summary.sessions_completed],
        ["Early exits", summary.early_terminations],
        ["Calls connected", summary.calls_connected],
        ["Barge-ins", summary.barge_ins],
        ["Follow-ups", summary.followups_asked],
        ["ASR failures", summary.asr_failures],
        ["RAG avg", fmtMs((timings["tool_call.search_codebase"] || {}).avg_ms)],
        ["ASR avg", fmtMs((timings["asr_done"] || {}).avg_ms)],
        ["Graph avg", fmtMs((timings["graph_evaluation"] || {}).avg_ms)],
        ["Errors", summary.errors],
        ["Uptime", `${Math.round(summary.uptime_seconds / 60)} min`],
        ["Health", health.status],
      ];
      const cards = $("cards");
      cards.replaceChildren();
      for (const [label, value] of items) {
        const metric = el("div", "metric");
        metric.append(el("div", "label", label), el("div", "value", String(value ?? "—")));
        cards.append(metric);
      }
    } catch (err) {
      console.error(err);
    }
  }

  async function renderSessions() {
    try {
      const rows = await getJSON("/api/sessions");
      const body = $("sessions");
      body.replaceChildren();
      if (!rows.length) {
        const tr = el("tr");
        const td = el("td", "muted", "No sessions yet — prepare one from the setup page.");
        td.colSpan = 4;
        tr.append(td);
        body.append(tr);
        selected = null;
        return;
      }
      if (!selected || !rows.some((row) => row.session_id === selected)) {
        selected = rows[0].session_id;
      }
      for (const row of rows) {
        const tr = el("tr");
        const pick = el("button", "session-pick", row.session_id);
        pick.type = "button";
        pick.setAttribute("aria-pressed", String(row.session_id === selected));
        pick.addEventListener("click", () => {
          selected = row.session_id;
          renderAll();
        });
        const idCell = el("td");
        idCell.append(pick);
        tr.append(idCell, el("td", "", row.candidate_name || "—"));
        const status = el("td");
        const pill = el(
          "span",
          `pill ${row.degraded ? "warn" : row.status === "completed" ? "ok" : ""}`,
          row.degraded ? "degraded" : row.status || "ready"
        );
        status.append(pill);
        tr.append(status);
        tr.append(
          el("td", "num", row.overall_score == null ? "—" : Number(row.overall_score).toFixed(1))
        );
        body.append(tr);
      }
    } catch (err) {
      console.error(err);
    }
  }

  async function renderEvents() {
    if (!selected) return;
    try {
      const events = await getJSON(
        `/api/sessions/${encodeURIComponent(selected)}/events?limit=100`
      );
      $("event-session").textContent = `· ${selected}`;
      const box = $("events");
      box.replaceChildren();
      if (!events.length) {
        box.append(el("p", "muted", "No events yet"));
        return;
      }
      for (const event of events) {
        const line = el("div", "event-row");
        const time = (event.created_at || "").split(" ")[1]?.slice(0, 8) || "";
        line.append(el("time", "", time), el("span", "kind", event.kind));
        const detail = Object.entries(event.payload || {})
          .map(([key, value]) => `${key}=${value}`)
          .join(" ");
        line.append(el("span", "muted", detail));
        if (event.duration_ms != null) line.append(el("span", "ms", fmtMs(event.duration_ms)));
        box.append(line);
      }
    } catch (err) {
      console.error(err);
    }
  }

  async function renderDetail() {
    const box = $("detail");
    if (!selected) {
      box.replaceChildren(el("p", "muted", "Select a session"));
      return;
    }
    try {
      const [evaluation, report] = await Promise.all([
        getJSON(`/api/evaluation/${encodeURIComponent(selected)}`).catch(() => null),
        getJSON(`/api/report/${encodeURIComponent(selected)}`).catch(() => null),
      ]);
      box.replaceChildren();
      if (!report) {
        box.append(el("p", "muted", "Scorecard not ready yet"));
        return;
      }
      box.append(el("p", "lede", report.candidate_name || "—"));
      box.append(
        el(
          "p",
          "small muted",
          `${report.role_title || ""} · overall ${Number(report.overall_score).toFixed(1)} / 5 · ${report.hire_recommendation || ""}`
        )
      );
      if (evaluation) {
        const kv = el("div", "kv");
        for (const [key, label] of [
          ["rubric_coverage", "Coverage"],
          ["questions_advanced", "Questions"],
          ["followups_asked", "Follow-ups"],
          ["barge_ins", "Barge-ins"],
          ["asr_turns", "ASR turns"],
          ["asr_failures", "ASR failures"],
          ["avg_turn_e2e_ms", "Turn latency (ms)"],
          ["evidence_grounded_rate", "Evidence grounded"],
          ["rag_hits", "RAG hits"],
          ["grader_attempts", "Grader attempts"],
          ["grader_fallbacks", "Fallbacks"],
          ["degraded", "Degraded"],
        ]) {
          kv.append(el("div", "k", label), el("div", "", String(evaluation[key] ?? "—")));
        }
        box.append(kv);
      }
      box.append(el("p", "small", report.executive_summary || ""));
      for (const question of report.question_breakdown || []) {
        const item = el("div", "observe-q");
        const header = el("div");
        header.append(
          el("span", "topic", question.topic || ""),
          el("span", "score", `${question.score}/5`)
        );
        item.append(header);
        item.append(el("div", "evidence", `“${question.evidence_quote || ""}”`));
        item.append(el("div", "small muted", `Grounded chunk: ${question.grounded_chunk_id}`));
        if (question.gaps && question.gaps.length) {
          item.append(el("div", "gap", `Gaps: ${question.gaps.join(", ")}`));
        }
        box.append(item);
      }
    } catch (err) {
      console.error(err);
    }
  }

  async function renderAll() {
    await Promise.all([renderCards(), renderSessions(), renderEvents(), renderDetail()]);
  }

  $("refresh").addEventListener("click", renderAll);
  setInterval(() => {
    if ($("auto").checked) renderAll();
  }, 3000);
  renderAll();
})();
