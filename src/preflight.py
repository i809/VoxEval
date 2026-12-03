import asyncio
import re
import sqlite3
import httpx
import trafilatura
from google import genai
from loguru import logger
from google.genai.errors import APIError

from src.config import settings
from src.db import embed_texts_sync, save_session_sync, store_indexed_chunks_sync
from src.schemas import CandidateProfile, InterviewPlan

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
2. Keep `core_question` and `followup_probe` natural, spoken English only, and concise (max 2 sentences). Write them the way a warm senior engineer would actually speak — no robotic phrasing.
3. Cite the exact `source_chunk_id` integer from the material above for each question, and list supporting chunk ids in `source_chunk_ids`.
4. Add 1-3 `evidence_signals` (concrete phrases that would indicate a strong answer) and a short `followup_strategy` explaining what a good follow-up should probe.
5. Write `opening_line`: a warm 1-2 sentence greeting that names the candidate, their role, and the topics you'll cover.
6. Populate `profile` with the candidate details given above.
"""

    client = _get_genai_client()
    response = None
    for attempt in range(3):
        try:
            response = await client.aio.models.generate_content(
                model=settings.planner_model,
                contents=prompt,
                config={
                    "response_mime_type": "application/json",
                    "response_schema": InterviewPlan,
                },
            )
            break
        except APIError as exc:
            if exc.code in (500, 502, 503, 504) and attempt < 2:
                delay = 2 ** attempt
                logger.warning(
                    f"Planner model returned {exc.code}; retrying in {delay}s "
                    f"(attempt {attempt + 1}/3)."
                )
                await asyncio.sleep(delay)
                continue
            raise
    plan = InterviewPlan.model_validate_json(response.text)

    # Ensure the structured profile and persona survive even if the planner omitted them.
    plan.profile = profile
    plan.candidate_name = profile.name or candidate_name
    plan.role_title = profile.role_title or role_title
    if not plan.opening_line:
        plan.opening_line = (
            f"Hi {profile.name}, thanks for joining. I'll be focusing on "
            f"{', '.join(q.topic for q in plan.questions)} today. Let's start."
        )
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
