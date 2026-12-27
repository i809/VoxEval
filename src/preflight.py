import asyncio
import json
import re
import sqlite3
import time
import httpx
import trafilatura
from google import genai
from loguru import logger
from google.genai.errors import APIError

from src.config import settings
from src.db import embed_texts_sync, save_session_sync, store_indexed_chunks_sync
from src.schemas import CandidateProfile, InterviewPlan, InterviewQuestion

ALLOWED_EXTS = (".py", ".ts", ".tsx", ".js", ".go", ".rs", ".java", ".cpp", ".md", ".sql")


def _get_genai_client() -> genai.Client:
    if not settings.google_api_key:
        raise ValueError("GOOGLE_API_KEY is not configured in the environment or .env")
    return genai.Client(api_key=settings.google_api_key)


def _chunk_text(
    text: str, source_file: str, chunk_size: int = 850, overlap: int = 120
) -> list[tuple[str, str]]:
    """Split text into overlapping character chunks tagged with the source path."""
    cleaned = re.sub(r"\n{3,}", "\n\n", text.strip())
    if not cleaned:
        return []
    chunks = []
    start = 0
    step = max(1, chunk_size - overlap)
    while start < len(cleaned):
        end = start + chunk_size
        snippet = cleaned[start:end]
        chunks.append((source_file, f"[{source_file}]\n{snippet}"))
        if end >= len(cleaned):
            break
        start += step
    return chunks


async def _fetch_github_repo(repo_url: str) -> list[tuple[str, str]]:
    """Fetch README and key source files from a public GitHub repository."""
    match = re.match(r"https?://github\.com/([^/]+)/([^/#?]+)", repo_url.strip())
    if not match:
        return []
    owner, repo = match.group(1), match.group(2).removesuffix(".git")
    documents: list[tuple[str, str]] = []

    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        tree_data = None
        branch_used = "main"
        for branch in ("main", "master"):
            resp = await client.get(
                f"https://api.github.com/repos/{owner}/{repo}/git/trees/{branch}?recursive=1",
                headers={"Accept": "application/vnd.github+json"},
            )
            if resp.status_code == 200:
                tree_data = resp.json()
                branch_used = branch
                break

        if not tree_data or "tree" not in tree_data:
            return documents

        paths = [
            item["path"]
            for item in tree_data["tree"]
            if item.get("type") == "blob"
            and item["path"].lower().endswith(ALLOWED_EXTS)
            and not any(
                skip in item["path"].lower()
                for skip in ("node_modules/", "dist/", "venv/", ".lock")
            )
        ]
        paths.sort(key=lambda p: (0 if "readme" in p.lower() else 1, len(p)))
        selected = paths[:9]

        async def fetch_file(path: str):
            raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch_used}/{path}"
            r = await client.get(raw_url)
            if r.status_code == 200 and r.text.strip():
                documents.append((path, r.text[:12000]))

        await asyncio.gather(*(fetch_file(p) for p in selected))
    return documents


async def _extract_sources(source_input: str) -> list[tuple[str, str]]:
    """Ingest a GitHub URL, arbitrary web URL, or raw text resume/JD."""
    stripped = source_input.strip()
    if stripped.startswith(("https://github.com/", "http://github.com/")):
        repo_docs = await _fetch_github_repo(stripped)
        if repo_docs:
            return repo_docs

    if stripped.startswith(("http://", "https://")):
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
            resp = await client.get(stripped)
            resp.raise_for_status()
            extracted = trafilatura.extract(resp.text) or resp.text[:15000]
            return [(stripped, extracted)]

    return [("candidate_input.md", stripped)]


_STOPWORDS = {
    "the", "and", "with", "for", "that", "this", "from", "into", "your", "you",
    "are", "was", "were", "has", "have", "had", "not", "but", "all", "can",
    "its", "it", "in", "on", "of", "to", "a", "an", "we", "they", "them",
    "their", "our", "using", "used", "use", "when", "which", "while", "also",
    "experience", "skills", "education", "summary", "resume", "email", "phone",
    "linkedin", "github", "present", "engineer", "built", "building", "designed",
    "designing", "implemented", "implementing", "developed", "developing", "created",
    "creating", "engineered", "architected", "scaled", "deployed", "deploying",
    "managed", "leading", "led", "improved", "reduced", "migrated", "integrated",
    "automated", "worked", "working", "handled", "handling", "verified", "tested",
    "testing", "analyzed", "trained", "training", "optimized", "optimizing",
    "company", "base", "product", "products", "team", "teams", "systems", "system",
}
_QUESTION_FRAMES = (
    "How did you approach the {focus} part of your recent work?",
    "What was the hardest trade-off you ran into with {focus}?",
    "How did you verify that your {focus} approach worked reliably?",
    "What would you do differently with {focus} today?",
)
_TAG_RE = re.compile(r"\[[^\]\s]+\.[A-Za-z0-9]{1,6}\]\s*")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_URL_RE = re.compile(
    r"(?:https?://|www\.)\S+|\b(?:linkedin|github|gitlab)\.com/\S+", re.I
)
_PHONE_RE = re.compile(r"\+?\d[\d\s().-]{7,}\d")
_ACTION_RE = re.compile(
    r"\b(built|designed|implemented|developed|created|engineered|led|migrated|"
    r"optimized|improved|reduced|deployed|integrated|architected|used|handled|"
    r"managed|worked|verified|tested|analyzed|trained|scaled|automated)\b",
    re.I,
)


def _phone_repl(match: re.Match) -> str:
    # Only strip phone-like runs (10+ digits), not years or date ranges.
    return " " if sum(ch.isdigit() for ch in match.group(0)) >= 10 else match.group(0)


def _sanitize(text: str) -> str:
    """Remove source tags, contact PII, and URLs from chunk text."""
    cleaned = _TAG_RE.sub(" ", str(text))
    cleaned = _EMAIL_RE.sub(" ", cleaned)
    cleaned = _URL_RE.sub(" ", cleaned)
    cleaned = _PHONE_RE.sub(_phone_repl, cleaned)
    return " ".join(cleaned.split()).strip(" -–—*•,;|")


def _clip(text: str, limit: int = 110) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return cut + "..." if cut else text[:limit]


def _best_excerpt(content: str) -> tuple[str, float]:
    """Pick the most substantive sanitized sentence from a chunk."""
    text = _sanitize(content)
    if not text:
        return "", -1.0
    best, best_score = "", -1.0
    for raw in re.split(r"(?<=[.!?])\s+|\n+", text):
        candidate = raw.strip(" -–—*•,;|")
        words = re.findall(r"[A-Za-z][A-Za-z0-9+#.-]*", candidate)
        if len(candidate) < 25 or len(words) < 5:
            continue
        score = min(len(candidate), 160) / 50.0
        if _ACTION_RE.search(candidate):
            score += 2.0
        if score > best_score:
            best, best_score = candidate, score
    return _clip(best), best_score


def _concepts(text: str, extra_stop: set[str] | None = None) -> list[str]:
    counts: dict[str, int] = {}
    skip = _STOPWORDS | (extra_stop or set())
    for token in re.findall(r"[A-Za-z][A-Za-z0-9+#-]{2,}", text):
        word = token.lower()
        if word in skip or len(word) < 4:
            continue
        counts[word] = counts.get(word, 0) + 1
    ranked = sorted(counts, key=lambda w: (-counts[w], w))
    return ranked[:3] or ["the work described"]


def _fallback_plan(conn: sqlite3.Connection, session_id: str, profile: CandidateProfile) -> InterviewPlan:
    """Deterministic local rubric from indexed chunks (planner unavailable)."""
    rows = conn.execute(
        "SELECT chunk_id, source_file, content FROM chunks WHERE session_id = ? ORDER BY chunk_id",
        (session_id,),
    ).fetchall()
    if not rows:
        rows = [(0, "fallback.txt", f"Candidate {profile.name} interviewing for {profile.role_title}.")]

    name_stop = {w.lower() for w in re.findall(r"[A-Za-z]{2,}", profile.name or "")}
    scored: list[tuple[float, int, tuple, str]] = []
    fallback_rows: list[int] = []
    for idx, row in enumerate(rows):
        excerpt, score = _best_excerpt(row[2])
        if excerpt:
            scored.append((score, idx, row, excerpt))
        else:
            fallback_rows.append(idx)
    scored.sort(key=lambda item: (-item[0], item[1]))
    strong = [(row, excerpt) for score, _, row, excerpt in scored if score >= 2.0]
    if len(strong) >= 3:
        chosen = strong[:4]
    else:
        chosen = [(row, excerpt) for _, _, row, excerpt in scored[:4]]
    if len(chosen) < 3:
        for idx in fallback_rows:
            if len(chosen) >= 3:
                break
            row = rows[idx]
            chosen.append((row, _clip(_sanitize(row[2]))))

    questions: list[InterviewQuestion] = []
    used_topics: set[str] = set()

    def build(n: int, row, excerpt: str) -> InterviewQuestion:
        chunk_id, src_file, content = row
        clean_excerpt = excerpt or _clip(_sanitize(content))
        concepts = _concepts(clean_excerpt or _sanitize(content), extra_stop=name_stop)
        focus = " and ".join(c for c in concepts if c != "the work described") or "your recent work"
        source_topic = (
            re.sub(r"[_-]+", " ", re.sub(r"^\[|\]$", "", str(src_file).rsplit(".", 1)[0])).strip().title()
            or "Your experience"
        )[:40]
        topic = " ".join(concepts[:2]).title() if concepts != ["the work described"] else source_topic
        if topic in used_topics and len(concepts) > 2:
            topic = concepts[2].title()
        if topic in used_topics:
            topic = f"{topic} {n + 1}"
        used_topics.add(topic)
        slug = re.sub(r"[^a-z0-9]+", "_", topic.lower()).strip("_") or "topic"
        return InterviewQuestion(
            question_id=f"q{n + 1}_{slug}",
            topic=topic[:40],
            core_question=_QUESTION_FRAMES[n % len(_QUESTION_FRAMES)].format(focus=focus),
            expected_concepts=concepts,
            followup_probe="How did you verify that approach worked in practice?",
            source_chunk_id=int(chunk_id),
            evidence_signals=[],
            followup_strategy=f"Probe for: {', '.join(concepts)}",
            source_chunk_ids=[int(chunk_id)],
        )

    for n, (row, excerpt) in enumerate(chosen):
        questions.append(build(n, row, excerpt))
    k = len(questions)
    while len(questions) < 3:
        row, excerpt = chosen[k % len(chosen)] if chosen else (rows[k % len(rows)], "")
        questions.append(build(k, row, excerpt))
        k += 1

    name = profile.name.strip() or "there"
    return InterviewPlan(
        candidate_name=profile.name,
        role_title=profile.role_title,
        context_summary="Local fallback plan (planner unavailable).",
        questions=questions,
        profile=profile,
        opening_line=f"Hi {name}, thanks for joining. Let's get started.",
    )


async def _groq_planner(prompt: str) -> InterviewPlan:
    """Structured planner via Groq JSON mode, validated against InterviewPlan."""
    schema = json.dumps(InterviewPlan.model_json_schema())
    full_prompt = (
        f"{prompt}\n"
        "Return ONLY one valid JSON object matching this JSON schema (no prose, no markdown):\n"
        f"{schema}"
    )
    async with httpx.AsyncClient(timeout=45.0) as client:
        resp = await client.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": f"Bearer {settings.groq_api_key}"},
            json={
                "model": settings.groq_model,
                "messages": [{"role": "user", "content": full_prompt}],
                "temperature": 0.2,
                "max_tokens": 4096,
                "response_format": {"type": "json_object"},
            },
        )
        resp.raise_for_status()
        raw = str(resp.json()["choices"][0]["message"]["content"] or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I).strip()
    return InterviewPlan.model_validate_json(raw)


async def compile_interview_plan(
    conn: sqlite3.Connection,
    session_id: str,
    candidate_name: str,
    role_title: str,
    source_input: str,
    *,
    profile: CandidateProfile | None = None,
    seniority: str = "",
    company: str = "",
    resume_text: str = "",
    jd_text: str = "",
    focus_topics: list[str] | None = None,
    avoid_topics: list[str] | None = None,
    persona: str = "",
) -> InterviewPlan:
    """Ingest candidate artifacts, index local embeddings, and compile a 4-question rubric."""
    profile = profile or CandidateProfile()
    profile.name = profile.name or candidate_name
    profile.role_title = profile.role_title or role_title
    profile.seniority = profile.seniority or seniority
    profile.company = profile.company or company
    profile.resume_text = profile.resume_text or resume_text
    profile.jd_text = profile.jd_text or jd_text
    profile.focus_topics = profile.focus_topics or (focus_topics or [])
    profile.avoid_topics = profile.avoid_topics or (avoid_topics or [])
    if persona:
        profile.persona = persona

    docs = await _extract_sources(source_input) if source_input.strip() else []
    if profile.resume_text:
        docs.append(("resume.txt", profile.resume_text))
    if profile.jd_text:
        docs.append(("job_description.txt", profile.jd_text))
    all_chunks: list[tuple[str, str]] = []
    for src_file, content in docs:
        all_chunks.extend(_chunk_text(content, src_file))

    if not all_chunks:
        all_chunks = [
            ("fallback.txt", f"Candidate {profile.name} interviewing for {profile.role_title}.")
        ]

    vectors = await asyncio.to_thread(embed_texts_sync, [c[1] for c in all_chunks])
    indexed_blocks = await asyncio.to_thread(
        store_indexed_chunks_sync, conn, session_id, all_chunks, vectors
    )

    corpus = "\n\n---\n\n".join(indexed_blocks[:35])
    focus = ", ".join(profile.focus_topics) or "infer from the source material"
    avoid = ", ".join(profile.avoid_topics) or "nothing"
    prompt = f"""You are a senior staff engineer designing a structured 4-question spoken technical interview.
Candidate: {profile.name} ({profile.seniority} level) at {profile.company or 'their current company'}
Target Role: {profile.role_title}
Interviewer persona: {profile.persona}
Focus topics requested: {focus}
Do NOT ask about: {avoid}

SOURCE MATERIAL (with chunk_ids):
{corpus}

INSTRUCTIONS:
1. Create exactly 4 high-signal technical questions grounded directly in the candidate's own architecture, code decisions, resume, or the role requirements. Never invent topics outside the focus list. Each question must be a REAL-WORLD scenario from their experience ("how did you handle X in your system", "how would you apply that to production"), not abstract trivia. Set `question_intent` to the practical skill being tested.
2. Keep `core_question` and `followup_probe` natural, spoken English only, and concise (max 2 sentences). Write them the way a warm senior engineer would actually speak — contractions, no robotic phrasing. `core_question` must contain exactly ONE question, focused on a single topic, at most 30 words: no compound asks ("how did you implement X and handle Y?"), no preamble clauses before the question (no "You mentioned achieving…; what…?"). Expand every acronym on first use ("SSRF (server-side request forgery)"), and never paste code identifiers or raw config keys into spoken text.
3. Cite the exact `source_chunk_id` integer from the material above for each question, and list supporting chunk ids in `source_chunk_ids`.
4. Add 1-3 `evidence_signals` (concrete phrases that would indicate a strong answer) and a short `followup_strategy` explaining what a good follow-up should probe. For each question, `expected_concepts` must be 2-4 concrete, concise items that are each directly needed to answer that exact `core_question` (no concept that the question never asks about); include valid alternative mechanisms when several answers are correct. `followup_probe` targets exactly one of those concepts. Never write impossible or absolute claims ("zero latency", "no audio ever leaves the process") unless the source material proves them.
5. Write `opening_line`: ONE short warm sentence (max 15 words) that greets the candidate by name and gets out of the way. No "dive into", no topic list, no "today we are going to".
6. Populate `profile` with the candidate details given above.
"""

    response = None
    chosen_model: str | None = None
    models: list[str] = []
    for model in (settings.planner_model, settings.grader_fallback_model):
        if model and model not in models:
            models.append(model)
    last_exc: Exception | None = None
    client = None
    try:
        client = _get_genai_client()
    except Exception as exc:
        last_exc = exc
        logger.warning(f"Gemini planner unavailable ({exc})")
    if client is not None:
        for model in models:
            for attempt in range(2):
                try:
                    response = await client.aio.models.generate_content(
                        model=model,
                        contents=prompt,
                        config={
                            "response_mime_type": "application/json",
                            "response_schema": InterviewPlan,
                        },
                    )
                    chosen_model = model
                    break
                except APIError as exc:
                    last_exc = exc
                    if exc.code in (500, 502, 503, 504) and attempt < 1:
                        delay = 2 ** attempt
                        logger.warning(
                            f"Planner model {model} returned {exc.code}; retrying in {delay}s."
                        )
                        await asyncio.sleep(delay)
                        continue
                    break
            if response is not None:
                break

    plan: InterviewPlan | None = None
    if response is not None:
        try:
            plan = InterviewPlan.model_validate_json(response.text)
        except Exception as exc:
            last_exc = exc
            logger.warning(f"Planner model {chosen_model} returned invalid plan JSON ({exc})")
    if plan is None and settings.groq_api_key:
        groq_label = f"groq:{settings.groq_model}"
        models.append(groq_label)
        started = time.perf_counter()
        try:
            plan = await asyncio.wait_for(_groq_planner(prompt), timeout=45.0)
            chosen_model = groq_label
            logger.info(
                f"planner groq_ms={(time.perf_counter() - started) * 1000:.0f}"
            )
        except Exception as exc:
            last_exc = exc
            logger.warning(f"Groq planner failed ({exc}); using local fallback plan")

    if plan is None or chosen_model != settings.planner_model:
        from src.observability import observability

        await observability.emit(
            conn,
            session_id,
            "planner_fallback",
            {"chosen_model": chosen_model, "models": models},
            counter="planner_fallback.total",
        )

    if plan is None:
        logger.warning(f"All planner models unavailable ({last_exc}); building local fallback plan")
        plan = _fallback_plan(conn, session_id, profile)
    elif chosen_model != settings.planner_model:
        logger.warning(f"Planner fallback model used: {chosen_model}")

    # Ensure the structured profile and persona survive even if the planner omitted them.
    plan.profile = profile
    plan.candidate_name = profile.name or candidate_name
    plan.role_title = profile.role_title or role_title
    if not plan.opening_line:
        topics = list(dict.fromkeys(q.topic for q in plan.questions if q.topic))
        if topics:
            plan.opening_line = (
                f"Hi {profile.name}, thanks for joining. I'll be focusing on "
                f"{', '.join(topics)} today. Let's start."
            )
        else:
            plan.opening_line = f"Hi {profile.name}, thanks for joining. Let's get started."
    for question in plan.questions:
        if not question.source_chunk_ids:
            question.source_chunk_ids = [question.source_chunk_id]
        if not question.followup_strategy:
            question.followup_strategy = f"Probe for: {', '.join(question.expected_concepts)}"

    await asyncio.to_thread(
        save_session_sync,
        conn,
        session_id,
        plan.candidate_name,
        plan.role_title,
        source_input[:250],
        plan.model_dump_json(),
    )
    return plan
