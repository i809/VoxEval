/* Preparation form and rubric review before starting a call. */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const split = (value) => value.split(",").map((part) => part.trim()).filter(Boolean);
  let prepared = null;

  function showReview(data) {
    prepared = data;
    $("intro").hidden = true;
    $("form").hidden = true;
    $("review").hidden = false;
    const questions = data.questions || [];
    $("review-summary").textContent =
      `${data.candidate_name} · ${data.role_title}. ` +
      "Read the questions below before the candidate joins; the interviewer asks them in this order.";
    $("review-count").textContent =
      `${questions.length} question${questions.length === 1 ? "" : "s"}`;

    const list = $("rubric-list");
    list.replaceChildren();
    for (const question of questions) {
      const item = document.createElement("li");
      item.className = "rubric-item";

      const heading = document.createElement("h3");
      heading.textContent = question.core_question;
      item.append(heading);

      const topic = document.createElement("p");
      topic.className = "small muted mb-0";
      topic.textContent = question.topic || "";
      item.append(topic);

      const concepts = question.expected_concepts || [];
      if (concepts.length) {
        const label = document.createElement("p");
        label.className = "eyebrow mt-1 mb-0";
        label.textContent = "Expected concepts";
        const terms = document.createElement("ul");
        terms.className = "concept-list";
        for (const concept of concepts) {
          const li = document.createElement("li");
          li.textContent = concept;
          terms.append(li);
        }
        item.append(label, terms);
      }
      list.append(item);
    }
    $("start-interview").focus();
  }

  $("form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = $("submit");
    const status = $("status");
    const error = $("error");
    const data = new FormData(event.target);

    if (!data.get("candidate_name") || !data.get("role_title")) {
      error.hidden = false;
      error.textContent = "Candidate name and role title are required.";
      return;
    }

    button.disabled = true;
    error.hidden = true;
    status.textContent = "Compiling the rubric and indexing context…";
    try {
      let resumeText = data.get("resume_text") || "";
      const pdf = $("resume_pdf").files[0];
      if (pdf) {
        status.textContent = "Extracting text from the resume PDF…";
        const form = new FormData();
        form.append("file", pdf);
        const upload = await fetch("/api/upload", { method: "POST", body: form });
        if (!upload.ok) throw new Error((await upload.json()).detail || "PDF upload failed");
        resumeText = (await upload.json()).text;
      }

      const payload = {
        candidate_name: data.get("candidate_name"),
        role_title: data.get("role_title"),
        seniority: data.get("seniority"),
        company: data.get("company"),
        persona: data.get("persona"),
        focus_topics: split(data.get("focus_topics") || ""),
        avoid_topics: split(data.get("avoid_topics") || ""),
        resume_text: resumeText,
        jd_text: data.get("jd_text"),
        source_input: data.get("source_input"),
      };
      const response = await fetch("/api/prepare", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!response.ok) throw new Error((await response.json()).detail || response.status);
      const result = await response.json();
      document.cookie = `voxeval_session_id=${encodeURIComponent(result.session_id)}; path=/; max-age=86400`;
      status.textContent = "";
      showReview(result);
    } catch (err) {
      error.hidden = false;
      error.textContent = err.message;
      status.textContent = "";
      button.disabled = false;
    }
  });

  $("start-interview").addEventListener("click", () => {
    if (!prepared || !prepared.session_id) return;
    $("review-status").textContent = "Opening the interview room…";
    location.href = `/interview/${encodeURIComponent(prepared.session_id)}`;
  });

  $("prepare-another").addEventListener("click", () => {
    prepared = null;
    $("review").hidden = true;
    $("intro").hidden = false;
    $("form").hidden = false;
    $("submit").disabled = false;
    $("review-status").textContent = "";
    $("candidate_name").focus();
  });
})();
