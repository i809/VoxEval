import asyncio
from contextlib import asynccontextmanager
import json
import os
import time
import uuid
from aiortc.sdp import candidate_from_sdp
from fastapi import BackgroundTasks, Body, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger
from pipecat.transports.smallwebrtc.connection import IceServer, SmallWebRTCConnection
from pipecat_ai_small_webrtc_prebuilt.frontend import SmallWebRTCPrebuiltUI

from src import db
from src.bot import run_interview_bot
from src.config import settings
from src.db import get_db, get_embedder, init_schema, load_session_plan_json_sync
from src.evaluator import generate_final_report
from src.langfuse_utils import record_score
from src.observability import observability
from src.preflight import compile_interview_plan
from src.schemas import InterviewPlan, PrepareRequest
from src.voice.assets import VoiceAssetsMissing, prepare_voice_assets, resolve_stt_model

db_conn = get_db()
init_schema(db_conn)

active_plans: dict[str, InterviewPlan] = {}
pcs_map: dict[str, SmallWebRTCConnection] = {}
bot_done_events: dict[str, asyncio.Event] = {}
report_started_sessions: set[str] = set()

# The local voice models are sized for one interview at a time.
MAX_CONCURRENT_INTERVIEWS = 1
active_calls: dict[str, str] = {}  # pc_id -> session_id
# Connections replaced by a retry of the same session; their close events must
# not emit call_closed or start grading for the new connection.
superseded_calls: set[str] = set()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Warm up local ONNX embedding model at startup so first search takes <20 ms
    await asyncio.to_thread(get_embedder)
    # Provision and warm the local voice models once, so a call never downloads.
    try:
        await asyncio.to_thread(prepare_voice_assets)
    except Exception as exc:
        logger.error(f"Local voice assets are not ready: {exc}")
    yield
    for pc in list(pcs_map.values()):
        await pc.disconnect()


app = FastAPI(title="VoxEval Full-Duplex Technical Interviewer", lifespan=lifespan)
app.mount(
    "/static",
    StaticFiles(directory=os.path.join(os.path.dirname(__file__), "static")),
    name="static",
)
app.mount("/prebuilt", SmallWebRTCPrebuiltUI)


@app.middleware("http")
async def redirect_zero_dot_zero_host(request, call_next):
    """Browsers treat http://0.0.0.0 as insecure and disable WebRTC there.

    The server binds 0.0.0.0, so people naturally paste that address into the
    browser. Redirect those requests to localhost, which is a secure origin.
    """
    host = request.headers.get("host", "")
    if host.startswith("0.0.0.0"):
        port = host.split(":", 1)[1] if ":" in host else ""
        netloc = f"localhost:{port}" if port else "localhost"
        url = request.url
        target = f"{url.scheme}://{netloc}{url.path}"
        if url.query:
            target += f"?{url.query}"
        return RedirectResponse(url=target, status_code=307)
    return await call_next(request)


@app.get("/")
async def root():
    # Always land on preparation: the 24h session cookie would otherwise send
    # returning users straight to the interviewer with a stale session.
    return RedirectResponse(url="/setup")


@app.post("/api/prepare")
async def prepare_session(
    payload: PrepareRequest | None = Body(default=None),
    candidate_name: str | None = None,
    role_title: str | None = None,
    source_input: str | None = None,
):
    payload = payload or PrepareRequest()
    candidate_name = payload.candidate_name or candidate_name or ""
    role_title = payload.role_title or role_title or ""
    source_input = payload.source_input or source_input or ""
    if not candidate_name or not role_title:
        raise HTTPException(status_code=400, detail="candidate_name and role_title are required")

    session_id = str(uuid.uuid4())[:8]
    started = time.perf_counter()
    try:
        plan = await compile_interview_plan(
            db_conn,
            session_id,
            candidate_name,
            role_title,
            source_input,
            profile=payload.profile,
            seniority=payload.seniority or "",
            company=payload.company or "",
            resume_text=payload.resume_text or "",
            jd_text=payload.jd_text or "",
            focus_topics=payload.focus_topics,
            avoid_topics=payload.avoid_topics,
            persona=payload.persona or "",
        )
    except Exception as exc:
        await observability.emit(
            db_conn,
            session_id,
            "error",
            {"stage": "prepare", "message": str(exc)},
            counter="error.total",
        )
        code = getattr(exc, "code", None)
        if code in (429, 500, 502, 503, 504) or exc.__class__.__name__ in (
            "ServerError",
            "ClientError",
        ):
            raise HTTPException(
                status_code=503,
                detail="The planner is busy right now — please retry in a moment.",
            )
        raise
    duration_ms = (time.perf_counter() - started) * 1000
    active_plans[session_id] = plan
    await observability.emit(
        db_conn,
        session_id,
        "session_prepared",
        {"candidate_name": candidate_name, "role_title": role_title, "questions": len(plan.questions)},
        duration_ms=duration_ms,
        counter="session_prepared.total",
        timing="session_prepared",
    )
    return {
        "session_id": session_id,
        "candidate_name": plan.candidate_name,
        "role_title": plan.role_title,
        "questions": [q.model_dump() for q in plan.questions],
    }


def _resolve_session_plan(session_id: str | None) -> tuple[str, InterviewPlan]:
    if session_id:
        plan = active_plans.get(session_id)
        if plan is not None:
            return session_id, plan
        stored_json = load_session_plan_json_sync(db_conn, session_id)
        if stored_json:
            plan = InterviewPlan.model_validate_json(stored_json)
            active_plans[session_id] = plan
            return session_id, plan
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found.")

    if not active_plans:
        raise HTTPException(
            status_code=400,
            detail="No prepared session found. Call POST /api/prepare first.",
        )

    latest_id = list(active_plans.keys())[-1]
    return latest_id, active_plans[latest_id]


async def _create_webrtc_session(
    request: dict,
    background_tasks: BackgroundTasks,
    session_id_hint: str | None,
):
    """Shared WebRTC offer handler used by both the legacy and prebuilt signaling routes."""
    session_id, plan = _resolve_session_plan(session_id_hint)

    pc_id = request.get("pc_id")
    # A retry from the same session replaces its previous connection before the
    # concurrency check, so a dropped peer's lingering slot cannot block it.
    for old_pc_id, old_session_id in list(active_calls.items()):
        if old_session_id == session_id and old_pc_id != pc_id:
            active_calls.pop(old_pc_id, None)
            pcs_map.pop(old_pc_id, None)
            bot_done_events.pop(old_pc_id, None)
            superseded_calls.add(old_pc_id)

    if pc_id and pc_id in pcs_map:
        webrtc_conn = pcs_map[pc_id]
        await webrtc_conn.renegotiate(
            sdp=request["sdp"],
            type=request["type"],
            restart_pc=request.get("restart_pc", False),
        )
        return webrtc_conn.get_answer()

    if len(active_calls) >= MAX_CONCURRENT_INTERVIEWS:
        raise HTTPException(
            status_code=409,
            detail="Another interview is already in progress; only one can run at a time.",
        )

    webrtc_conn = SmallWebRTCConnection(
        ice_servers=[IceServer(urls="stun:stun.l.google.com:19302")]
    )
    # Reserve synchronously, before the first await, so two offers cannot both
    # pass the concurrency check.
    active_calls[webrtc_conn.pc_id] = session_id
    started = time.perf_counter()
    try:
        await webrtc_conn.initialize(sdp=request["sdp"], type=request["type"])
    except Exception as exc:
        active_calls.pop(webrtc_conn.pc_id, None)
        await observability.emit(
            db_conn,
            session_id,
            "error",
            {"stage": "offer", "message": str(exc)},
            counter="error.total",
        )
        raise
    duration_ms = (time.perf_counter() - started) * 1000
    pcs_map[webrtc_conn.pc_id] = webrtc_conn
    await asyncio.to_thread(db.set_session_status_sync, db_conn, session_id, "in_progress")
    await observability.emit(
        db_conn,
        session_id,
        "call_connected",
        {"pc_id": webrtc_conn.pc_id},
        duration_ms=duration_ms,
        counter="call_connected.total",
        timing="call_connected",
    )

    done_event = asyncio.Event()
    bot_done_events[webrtc_conn.pc_id] = done_event

    async def _run_bot_tracked():
        try:
            await run_interview_bot(webrtc_conn, session_id, plan, db_conn)
        finally:
            active_calls.pop(webrtc_conn.pc_id, None)
            done_event.set()

    @webrtc_conn.event_handler("closed")
    async def on_closed(connection: SmallWebRTCConnection):
        if connection.pc_id in superseded_calls:
            superseded_calls.discard(connection.pc_id)
            return
        active_calls.pop(connection.pc_id, None)
        pcs_map.pop(connection.pc_id, None)
        event = bot_done_events.pop(connection.pc_id, None)
        if event is not None:
            try:
                await asyncio.wait_for(event.wait(), timeout=15.0)
            except asyncio.TimeoutError:
                pass
        await observability.emit(
            db_conn,
            session_id,
            "call_closed",
            {"pc_id": connection.pc_id},
            counter="call_closed.total",
        )
        if session_id not in report_started_sessions:
            report_started_sessions.add(session_id)
            started = time.perf_counter()
            try:
                report = await generate_final_report(db_conn, session_id, plan)
            except Exception as exc:
                await observability.emit(
                    db_conn,
                    session_id,
                    "error",
                    {"stage": "grader", "message": str(exc)},
                    counter="error.total",
                )
                raise
            if report is None:
                await asyncio.to_thread(
                    db.set_session_status_sync, db_conn, session_id, "abandoned"
                )
            if report is not None:
                signals = observability.session_signals(db_conn, session_id)
                signals["overall_score"] = report.overall_score
                signals["hire_recommendation"] = report.hire_recommendation
                signals["evidence_grounded_rate"] = await asyncio.to_thread(
                    _evidence_grounded_rate, session_id, report
                )
                await asyncio.to_thread(db.save_evaluation_sync, db_conn, signals)
                await asyncio.to_thread(
                    record_score, "overall_score", float(report.overall_score), session_id
                )
                await asyncio.to_thread(
                    record_score,
                    "rubric_coverage",
                    float(signals.get("rubric_coverage", 0.0)),
                    session_id,
                )
                await observability.emit(
                    db_conn,
                    session_id,
                    "evaluation_saved",
                    {"overall_score": report.overall_score},
                    duration_ms=(time.perf_counter() - started) * 1000,
                    counter="evaluation_saved.total",
                    timing="evaluation_saved",
                )

    background_tasks.add_task(_run_bot_tracked)
    return webrtc_conn.get_answer()


@app.post("/api/offer")
async def handle_offer(request: dict, background_tasks: BackgroundTasks):
    """Legacy signaling route kept for API compatibility and tests."""
    return await _create_webrtc_session(request, background_tasks, request.get("session_id"))


@app.post("/sessions/{session_id}/api/offer")
async def handle_offer_for_session(
    session_id: str, request: dict, background_tasks: BackgroundTasks
):
    """Offer route used by the prebuilt client after the /start handshake."""
    return await _create_webrtc_session(request, background_tasks, session_id)


async def _add_ice_candidates(request: dict):
    pc_id = request.get("pc_id")
    webrtc_conn = pcs_map.get(pc_id)
    if not webrtc_conn:
        raise HTTPException(status_code=404, detail="PeerConnection not found")

    for raw in request.get("candidates", []):
        candidate_sdp = raw.get("candidate") if isinstance(raw, dict) else None
        if candidate_sdp:
            candidate = candidate_from_sdp(candidate_sdp)
            candidate.sdpMid = raw.get("sdp_mid", raw.get("sdpMid"))
            candidate.sdpMLineIndex = raw.get("sdp_mline_index", raw.get("sdpMLineIndex"))
        else:
            candidate = None
        await webrtc_conn.add_ice_candidate(candidate)
    return {"status": "ok"}


@app.patch("/api/offer")
async def handle_ice_candidates(request: dict):
    """Legacy trickle-ICE route kept for API compatibility and tests."""
    return await _add_ice_candidates(request)


@app.patch("/sessions/{session_id}/api/offer")
async def handle_ice_candidates_for_session(session_id: str, request: dict):
    """Trickle-ICE route used by the prebuilt client after the /start handshake."""
    return await _add_ice_candidates(request)


@app.post("/start")
async def start_bot(body: dict, http_request: Request):
    """Prebuilt-client handshake: reserve a VoxEval session and return its sessionId.

    The prebuilt UI POSTs here with ``{"transport": "webrtc", ...}`` and expects a JSON
    body containing ``sessionId``; it then sends the SDP offer to
    ``/sessions/{sessionId}/api/offer``. A prepared session (cookie from /setup) is
    required — an interview must never start with fabricated candidate details.
    """
    cookie_id = http_request.cookies.get("voxeval_session_id")
    requested_id = body.get("session_id") or body.get("sessionId") or cookie_id
    if not requested_id:
        raise HTTPException(
            status_code=403,
            detail="No interview session prepared. Complete /setup before connecting.",
        )
    try:
        session_id, _ = _resolve_session_plan(requested_id)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(
                status_code=403,
                detail="Prepared session not found. Complete /setup again before connecting.",
            )
        raise
    await observability.emit(
        db_conn,
        session_id,
        "handshake",
        {"transport": body.get("transport", "webrtc")},
        counter="handshake.total",
    )
    return {"sessionId": session_id}


@app.get("/api/report/{session_id}")
async def get_report(session_id: str):
    report_file = os.path.join(settings.reports_dir, f"{session_id}.json")
    try:
        with open(report_file, "r", encoding="utf-8") as f:
            return JSONResponse(content=json.load(f))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Report not ready yet")


@app.get("/api/report/{session_id}/markdown")
async def get_report_markdown(session_id: str):
    report_file = os.path.join(settings.reports_dir, f"{session_id}.md")
    if not os.path.exists(report_file):
        raise HTTPException(status_code=404, detail="Report not ready yet")
    return FileResponse(
        report_file,
        media_type="text/markdown",
        filename=f"voxeval-{session_id}.md",
    )


def _evidence_grounded_rate(session_id: str, report) -> float:
    """Fraction of scorecard evidence quotes verbatim in the candidate's transcript."""
    if not report.question_breakdown:
        return 0.0
    lines = [
        row[0]
        for row in db_conn.execute(
            "SELECT content FROM turns WHERE session_id = ? AND speaker = 'candidate'",
            (session_id,),
        ).fetchall()
    ]
    grounded = sum(
        1
        for item in report.question_breakdown
        if item.evidence_quote
        and (
            item.evidence_quote == "No technical response provided"
            or any(item.evidence_quote in line for line in lines)
        )
    )
    return round(grounded / len(report.question_breakdown), 2)


def _rows_as_dicts(cursor) -> list[dict]:
    columns = [description[0] for description in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


@app.get("/api/health")
async def health():
    """Liveness/readiness probe for the server, database, model, and local voice."""
    try:
        await asyncio.to_thread(lambda: db_conn.execute("SELECT 1").fetchone())
        database = "ok"
    except Exception as exc:
        database = f"error: {exc}"
    try:
        if settings.stt_provider == "tinyasr":
            voice = f"ok: tinyasr/{settings.tinyasr_model}"
        else:
            model_path, _ = await asyncio.to_thread(resolve_stt_model)
            voice = f"ok: {model_path}"
    except VoiceAssetsMissing as exc:
        voice = f"missing: {exc}"
    ready = database == "ok" and voice.startswith("ok") and bool(settings.google_api_key)
    return {
        "status": "ok" if ready else "degraded",
        "database": database,
        "embedding_model_loaded": db._embedder is not None,
        "google_api_key_configured": bool(settings.google_api_key),
        "local_voice": voice,
        "uptime_seconds": observability.snapshot()["uptime_seconds"],
    }


@app.get("/api/metrics")
async def metrics():
    """Prometheus text exposition (in-memory counters reset on restart)."""
    text = await asyncio.to_thread(observability.metrics_text, db_conn)
    return PlainTextResponse(text, media_type="text/plain; version=0.0.4")


@app.get("/api/observability/summary")
async def observability_summary():
    summary = await asyncio.to_thread(observability.system_summary, db_conn)
    return JSONResponse(content=summary)


@app.get("/api/events")
async def list_events(session_id: str | None = None, limit: int = 200):
    events = await asyncio.to_thread(db.load_events_sync, db_conn, session_id, limit)
    return JSONResponse(content=events)


@app.get("/api/sessions")
async def list_sessions():
    def query():
        cursor = db_conn.execute(
            """
            SELECT s.session_id, s.candidate_name, s.role_title, s.status, s.created_at,
                   e.overall_score, e.rubric_coverage, e.degraded
            FROM sessions s
            LEFT JOIN evaluations e ON e.session_id = s.session_id
            ORDER BY s.created_at DESC, s.session_id DESC
            LIMIT 100
            """
        )
        rows = _rows_as_dicts(cursor)
        for row in rows:
            row["report_ready"] = os.path.exists(
                os.path.join(settings.reports_dir, f"{row['session_id']}.json")
            )
        return rows

    return JSONResponse(content=await asyncio.to_thread(query))


@app.get("/api/sessions/{session_id}")
async def session_detail(session_id: str):
    def query():
        row = db_conn.execute(
            """
            SELECT session_id, candidate_name, role_title, status, created_at,
                   interview_plan_json
            FROM sessions WHERE session_id = ?
            """,
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        try:
            question_count = len(InterviewPlan.model_validate_json(row[5]).questions)
        except Exception:
            question_count = 0
        report_ready = os.path.exists(
            os.path.join(settings.reports_dir, f"{session_id}.json")
        )
        turn_count = db_conn.execute(
            "SELECT COUNT(*) FROM turns WHERE session_id = ?", (session_id,)
        ).fetchone()[0]
        call_closed = db_conn.execute(
            "SELECT COUNT(*) FROM events WHERE session_id = ? AND kind = 'call_closed'",
            (session_id,),
        ).fetchone()[0]
        return {
            "session_id": row[0],
            "candidate_name": row[1],
            "role_title": row[2],
            "status": row[3],
            "created_at": row[4],
            "question_count": question_count,
            "report_ready": report_ready,
            "report_unavailable": not report_ready and turn_count == 0 and call_closed > 0,
            "active_call": session_id in active_calls.values(),
        }

    detail = await asyncio.to_thread(query)
    if detail is None:
        raise HTTPException(status_code=404, detail=f"Session '{session_id}' not found.")
    return JSONResponse(content=detail)


@app.get("/api/sessions/{session_id}/turns")
async def session_turns(session_id: str, after: int = 0, limit: int = 500):
    """Incremental transcript for the live interview page."""
    turns = await asyncio.to_thread(
        db.load_turns_sync, db_conn, session_id, after, min(max(limit, 1), 1000)
    )
    return JSONResponse(content=turns)


@app.get("/api/sessions/{session_id}/events")
async def session_events(session_id: str, limit: int = 200):
    events = await asyncio.to_thread(db.load_events_sync, db_conn, session_id, limit)
    return JSONResponse(content=events)


@app.get("/api/evaluation/{session_id}")
async def get_evaluation(session_id: str):
    evaluation = await asyncio.to_thread(db.load_evaluation_sync, db_conn, session_id)
    if evaluation is None:
        raise HTTPException(status_code=404, detail="Evaluation not ready yet")
    return JSONResponse(content=evaluation)


def _extract_pdf_text(data: bytes) -> str:
    """Extract selectable text from a born-digital PDF using PyMuPDF."""
    import fitz  # imported lazily so a missing optional install cannot break startup

    document = fitz.open(stream=data, filetype="pdf")
    try:
        return "\n".join(page.get_text() for page in document).strip()
    finally:
        document.close()


@app.post("/api/upload")
async def upload_resume(file: UploadFile = File(...)):
    """Extract resume text from an uploaded PDF for /setup."""
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF resumes are supported")
    max_bytes = 10 * 1024 * 1024
    if file.size and file.size > max_bytes:
        raise HTTPException(status_code=413, detail="PDF must be smaller than 10 MB")
    data = await file.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise HTTPException(status_code=413, detail="PDF must be smaller than 10 MB")
    try:
        text = await asyncio.to_thread(_extract_pdf_text, data)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Could not read PDF: {exc}")
    if not text:
        raise HTTPException(
            status_code=422,
            detail="No selectable text found — scanned PDFs require OCR first",
        )
    return {"text": text[:20000]}


@app.get("/setup", response_class=HTMLResponse)
async def setup_page():
    """Form to supply candidate role, resume/JD, and repo context before connecting."""
    return FileResponse(
        os.path.join(os.path.dirname(__file__), "static", "setup.html"),
        media_type="text/html",
    )


@app.get("/interview/{session_id}", response_class=HTMLResponse)
async def interview_page(session_id: str):
    """Candidate interview room: WebRTC call, live transcript and report handoff."""
    return FileResponse(
        os.path.join(os.path.dirname(__file__), "static", "interview.html"),
        media_type="text/html",
    )


@app.get("/report/{session_id}", response_class=HTMLResponse)
async def report_page(session_id: str):
    """Evidence-cited scorecard for a finished interview."""
    return FileResponse(
        os.path.join(os.path.dirname(__file__), "static", "report.html"),
        media_type="text/html",
    )


@app.get("/sessions", response_class=HTMLResponse)
async def sessions_page():
    """Read-only ledger of prepared and completed interviews."""
    return FileResponse(
        os.path.join(os.path.dirname(__file__), "static", "sessions.html"),
        media_type="text/html",
    )


@app.get("/observe", response_class=HTMLResponse)
async def observe_dashboard():
    """Dependency-free live dashboard for sessions, events, metrics, and scorecards."""
    return FileResponse(
        os.path.join(os.path.dirname(__file__), "static", "observe.html"),
        media_type="text/html",
    )
