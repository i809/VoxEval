/* Sessions ledger: read-only list of prepared and completed interviews. */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const els = {
    loading: $("loading"),
    error: $("error"),
    tableWrap: $("table-wrap"),
    rows: $("rows"),
    empty: $("empty"),
  };

  function cell(row, text, className) {
    const td = document.createElement("td");
    if (className) td.className = className;
    td.textContent = text;
    row.append(td);
    return td;
  }

  function statusPill(status, degraded) {
    const pill = document.createElement("span");
    const value = degraded ? "degraded" : status || "ready";
    pill.className = "pill";
    if (value === "completed") pill.classList.add("ok");
    else if (value === "in_progress") pill.classList.add("live");
    else if (value === "degraded") pill.classList.add("warn");
    pill.textContent = value;
    return pill;
  }

  function sessionRow(session) {
    const row = document.createElement("tr");

    cell(row, session.session_id, "id");
    cell(row, session.candidate_name || "—");
    cell(row, session.role_title || "—");

    const status = document.createElement("td");
    status.append(statusPill(session.status, session.degraded));
    row.append(status);

    const score =
      session.overall_score === null || session.overall_score === undefined
        ? "—"
        : Number(session.overall_score).toFixed(1);
    cell(row, score, "num");
    cell(row, (session.created_at || "").replace("T", " ").slice(0, 16));

    const actions = document.createElement("td");
    if (session.report_ready) {
      const link = document.createElement("a");
      link.href = `/report/${encodeURIComponent(session.session_id)}`;
      link.textContent = "Scorecard";
      actions.append(link);
    } else {
      const link = document.createElement("a");
      link.href = `/interview/${encodeURIComponent(session.session_id)}`;
      link.textContent = "Interview room";
      actions.append(link);
    }
    row.append(actions);
    return row;
  }

  async function load() {
    try {
      const response = await fetch("/api/sessions");
      if (!response.ok) throw new Error(`Could not load sessions (${response.status}).`);
      const sessions = await response.json();
      els.loading.hidden = true;
      if (!sessions.length) {
        els.empty.hidden = false;
        return;
      }
      els.rows.replaceChildren(...sessions.map(sessionRow));
      els.tableWrap.hidden = false;
    } catch (err) {
      els.loading.hidden = true;
      els.error.hidden = false;
      els.error.textContent = err.message || String(err);
    }
  }

  load();
})();
