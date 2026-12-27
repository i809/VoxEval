/* Interview room: WebRTC signalling, live transcript polling, report handoff. */
(() => {
  "use strict";

  const sessionId = decodeURIComponent(location.pathname.split("/").filter(Boolean).pop() || "");
  const $ = (id) => document.getElementById(id);
  const els = {
    candidate: $("candidate"),
    role: $("role"),
    session: $("session"),
    timer: $("timer"),
    dot: $("dot"),
    status: $("status"),
    speakingLine: $("speaking-line"),
    progress: $("progress"),
    micLevel: $("mic-level"),
    error: $("error"),
    join: $("join"),
    end: $("end"),
    retry: $("retry"),
    reportLink: $("report-link"),
    audio: $("remote-audio"),
    transcript: $("transcript"),
    transcriptEmpty: $("transcript-empty"),
    turnCount: $("turn-count"),
  };

  const state = {
    pc: null,
    stream: null,
    pcId: null,
    joined: false,
    ending: false,
    lastTurn: 0,
    turnCount: 0,
    questionCount: 0,
    speakingTimer: null,
    turnTimer: null,
    clockTimer: null,
    reportTimer: null,
    startedAt: null,
    audioCtx: null,
    analyser: null,
    meterRaf: null,
    iceTimer: null,
    pendingCandidates: [],
  };

  // ---------------------------------------------------------------- helpers

  function setStatus(text, kind) {
    els.status.textContent = text;
    els.dot.className = "status-dot" + (kind ? ` ${kind}` : "");
  }

  function showError(message) {
    els.error.hidden = false;
    els.error.textContent = message;
  }

  function hideError() {
    els.error.hidden = true;
    els.error.textContent = "";
  }

  function formatDuration(totalSeconds) {
    const seconds = Math.max(0, Math.floor(totalSeconds));
    const mm = String(Math.floor(seconds / 60)).padStart(2, "0");
    const ss = String(seconds % 60).padStart(2, "0");
    return `${mm}:${ss}`;
  }

  function startClock() {
    state.startedAt = Date.now();
    const tick = () => {
      els.timer.textContent = formatDuration((Date.now() - state.startedAt) / 1000);
      state.clockTimer = setTimeout(tick, 500);
    };
    tick();
  }

  // ------------------------------------------------------------ microphone

  function startMeter(stream) {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return;
    state.audioCtx = new Ctx();
    const source = state.audioCtx.createMediaStreamSource(stream);
    state.analyser = state.audioCtx.createAnalyser();
    state.analyser.fftSize = 512;
    source.connect(state.analyser);
    const data = new Uint8Array(state.analyser.fftSize);

    const tick = () => {
      if (!state.analyser) return;
      state.analyser.getByteTimeDomainData(data);
      let sum = 0;
      for (const value of data) {
        const centred = (value - 128) / 128;
        sum += centred * centred;
      }
      const rms = Math.sqrt(sum / data.length);
      els.micLevel.style.width = `${Math.min(100, Math.round(rms * 220))}%`;
      state.meterRaf = requestAnimationFrame(tick);
    };
    tick();
  }

  function stopMeter() {
    if (state.meterRaf) cancelAnimationFrame(state.meterRaf);
    state.meterRaf = null;
    state.analyser = null;
    els.micLevel.style.width = "0%";
    if (state.audioCtx) {
      state.audioCtx.close().catch(() => {});
      state.audioCtx = null;
    }
  }

  // -------------------------------------------------------------- signalling

  function queueCandidate(candidate) {
    state.pendingCandidates.push({
      candidate: candidate.candidate,
      sdp_mid: candidate.sdpMid,
      sdp_mline_index: candidate.sdpMLineIndex,
    });
    if (!state.iceTimer) state.iceTimer = setTimeout(flushCandidates, 250);
  }

  async function flushCandidates() {
    state.iceTimer = null;
    if (!state.pcId || !state.pendingCandidates.length) return;
    const batch = state.pendingCandidates;
    state.pendingCandidates = [];
    try {
      await fetch(`/sessions/${encodeURIComponent(sessionId)}/api/offer`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pc_id: state.pcId, candidates: batch }),
      });
    } catch (_) {
      state.pendingCandidates = batch.concat(state.pendingCandidates);
    }
  }

  function updateProgress(highestIdx) {
    if (!state.questionCount) {
      els.progress.textContent = "";
      return;
    }
    const current = Math.min(Math.max(highestIdx + 1, 1), state.questionCount);
    els.progress.textContent = `Question ${current} of ${state.questionCount}`;
  }

  function markSpeaking(on) {
    if (state.speakingTimer) clearTimeout(state.speakingTimer);
    state.speakingTimer = null;
    els.speakingLine.hidden = !on;
    if (on) {
      state.speakingTimer = setTimeout(() => { els.speakingLine.hidden = true; }, 8000);
    }
  }

  function connectionHint(connectionState) {
    if (connectionState === "disconnected") {
      setStatus("Connection dropped", "warn");
      showError("The connection dropped. Use Retry connection to rejoin this interview.");
      els.retry.hidden = false;
    } else if (connectionState === "failed") {
      setStatus("Connection failed", "warn");
      showError("The call connection failed. Use Retry connection to rejoin this interview.");
      els.retry.hidden = false;
    } else if (connectionState === "closed" && !state.ending) {
      setStatus("Call closed", "");
      els.retry.hidden = false;
    }
  }

  function handleConnectionState(connectionState) {
    if (connectionState === "connected") {
      hideError();
      els.retry.hidden = true;
      setStatus("Connected · the interviewer is listening", "connected");
    } else if (connectionState === "connecting") {
      setStatus("Connecting to the interviewer…", "warn");
    } else {
      connectionHint(connectionState);
    }
  }

  function micErrorMessage(err) {
    if (err && err.name === "NotAllowedError") {
      return "Microphone access was blocked. Allow the microphone in your browser settings, then try again.";
    }
    if (err && (err.name === "NotFoundError" || err.name === "OverconstrainedError")) {
      return "No microphone was found. Connect an audio input device, then try again.";
    }
    if (err && err.name === "NotReadableError") {
      return "The microphone is in use by another application. Close it, then try again.";
    }
    return err && err.message ? err.message : String(err);
  }

  async function joinInterview() {
    hideError();
    els.retry.hidden = true;
    els.join.disabled = true;
    setStatus("Requesting the microphone…", "warn");
    try {
      if (!navigator.mediaDevices || !window.RTCPeerConnection) {
        throw new Error("This browser does not support microphone calls. Use a current Chrome or Firefox.");
      }
      state.stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      startMeter(state.stream);

      const pc = new RTCPeerConnection({
        iceServers: [{ urls: "stun:stun.l.google.com:19302" }],
      });
      state.pc = pc;
      pc.onicecandidate = (event) => {
        if (event.candidate) queueCandidate(event.candidate);
      };
      pc.ontrack = (event) => {
        els.audio.srcObject = event.streams[0] || new MediaStream([event.track]);
      };
      pc.onconnectionstatechange = () => handleConnectionState(pc.connectionState);
      for (const track of state.stream.getTracks()) pc.addTrack(track, state.stream);

      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      setStatus("Connecting to the interviewer…", "warn");

      const response = await fetch(
        `/sessions/${encodeURIComponent(sessionId)}/api/offer`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ sdp: pc.localDescription.sdp, type: pc.localDescription.type }),
        }
      );
      if (!response.ok) {
        const detail = await response.json().catch(() => ({}));
        throw new Error(detail.detail || `The interview could not start (${response.status}).`);
      }
      const answer = await response.json();
      if (!answer || !answer.sdp) throw new Error("The interviewer did not return a connection answer.");
      state.pcId = answer.pc_id;
      await pc.setRemoteDescription({ sdp: answer.sdp, type: answer.type });
      await flushCandidates();

      state.joined = true;
      els.join.hidden = true;
      els.end.hidden = false;
      els.end.disabled = false;
      startClock();
      pollTurns();
      setStatus("Connected · the interviewer is speaking", "connected");
    } catch (err) {
      cleanupCall();
      showError(micErrorMessage(err));
      setStatus("Not connected", "");
      els.join.disabled = false;
      els.join.hidden = false;
      els.end.hidden = true;
      els.retry.hidden = false;
    }
  }

  // --------------------------------------------------------------- transcript

  function appendTurn(turn) {
    if (turn.turn_id <= state.lastTurn) return;
    state.lastTurn = turn.turn_id;
    if (els.transcriptEmpty) els.transcriptEmpty.remove();

    const article = document.createElement("article");
    const speaker = turn.speaker === "fsm_event" ? "fsm" : turn.speaker;
    article.className = `turn ${speaker}`;

    const who = document.createElement("div");
    who.className = "who";
    who.textContent =
      turn.speaker === "candidate"
        ? "candidate"
        : turn.speaker === "bot"
          ? "interviewer"
          : "system";

    const text = document.createElement("div");
    text.className = "text";
    text.textContent = turn.content;

    article.append(who, text);
    els.transcript.append(article);
    els.transcript.scrollTop = els.transcript.scrollHeight;
    state.turnCount += 1;
    els.turnCount.textContent = `${state.turnCount} turn${state.turnCount === 1 ? "" : "s"}`;
    if (typeof turn.question_idx === "number") updateProgress(turn.question_idx);
    if (turn.speaker === "bot") markSpeaking(true);
    if (turn.speaker === "candidate") markSpeaking(false);
  }

  async function pollTurns() {
    if (!state.joined) return;
    try {
      const response = await fetch(
        `/api/sessions/${encodeURIComponent(sessionId)}/turns?after=${state.lastTurn}`
      );
      if (response.ok) {
        for (const turn of await response.json()) appendTurn(turn);
      }
    } catch (_) {
      /* transient network errors: retry on the next tick */
    }
    if (state.joined) state.turnTimer = setTimeout(pollTurns, 1500);
  }

  // ------------------------------------------------------------------- report

  async function pollReport() {
    const deadline = Date.now() + 180000;
    while (Date.now() < deadline) {
      try {
        const response = await fetch(`/api/report/${encodeURIComponent(sessionId)}`);
        if (response.ok) {
          hideError();
          setStatus("Scorecard ready", "connected");
          els.reportLink.href = `/report/${encodeURIComponent(sessionId)}`;
          els.reportLink.hidden = false;
          return;
        }
        const detail = await fetch(
          `/api/sessions/${encodeURIComponent(sessionId)}`
        ).then((r) => r.json()).catch(() => null);
        if (detail && detail.report_unavailable) {
          setStatus("No scorecard for this call", "warn");
          showError(
            "The call ended before any transcript was recorded, so no scorecard was generated. " +
            "Return to Setup to prepare another interview."
          );
          return;
        }
      } catch (_) {
        /* keep polling */
      }
      await new Promise((resolve) => {
        state.reportTimer = setTimeout(resolve, 2000);
      });
    }
    setStatus("Scorecard is still generating · check Sessions in a moment", "warn");
  }

  // --------------------------------------------------------------- lifecycle

  function cleanupCall() {
    state.joined = false;
    if (state.turnTimer) clearTimeout(state.turnTimer);
    if (state.clockTimer) clearTimeout(state.clockTimer);
    if (state.iceTimer) clearTimeout(state.iceTimer);
    if (state.speakingTimer) clearTimeout(state.speakingTimer);
    state.turnTimer = state.clockTimer = state.iceTimer = state.speakingTimer = null;
    markSpeaking(false);
    if (state.pc) {
      state.pc.onicecandidate = null;
      state.pc.ontrack = null;
      state.pc.onconnectionstatechange = null;
      try {
        state.pc.close();
      } catch (_) {}
      state.pc = null;
    }
    if (state.stream) {
      for (const track of state.stream.getTracks()) track.stop();
      state.stream = null;
    }
    stopMeter();
    els.audio.srcObject = null;
  }

  async function endInterview() {
    if (state.ending) return;
    state.ending = true;
    els.end.disabled = true;
    cleanupCall();
    setStatus("Call ended · generating the scorecard…", "warn");
    await pollReport();
  }

  async function loadSession() {
    try {
      const response = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}`);
      if (!response.ok) {
        const detail = await response.json().catch(() => ({}));
        throw new Error(detail.detail || "Session not found.");
      }
      const detail = await response.json();
      els.candidate.textContent = detail.candidate_name;
      els.role.textContent = detail.role_title;
      els.session.textContent = detail.session_id;
      state.questionCount = Number(detail.question_count || 0);
      updateProgress(0);
      document.title = `${detail.candidate_name} · VoxEval interview`;
      if (detail.report_ready) {
        els.reportLink.href = `/report/${encodeURIComponent(sessionId)}`;
        els.reportLink.hidden = false;
        setStatus("Scorecard already generated for this session", "connected");
      } else if (detail.active_call) {
        setStatus("A call is already active for this session", "warn");
      } else {
        setStatus("Ready when you are", "");
      }
    } catch (err) {
      showError(err.message || String(err));
      setStatus("Session unavailable", "");
      els.join.disabled = true;
    }
  }

  els.join.addEventListener("click", joinInterview);
  els.end.addEventListener("click", endInterview);
  els.retry.addEventListener("click", async () => {
    cleanupCall();
    els.join.disabled = false;
    els.join.hidden = false;
    els.end.hidden = true;
    await joinInterview();
  });
  window.addEventListener("pagehide", cleanupCall);
  loadSession();
})();
