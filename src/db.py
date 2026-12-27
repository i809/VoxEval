import asyncio
import json
import os
import re
import sqlite3
import struct
import threading
import sqlite_vec
from fastembed import TextEmbedding

from src.config import settings

_embedder: TextEmbedding | None = None
_embedder_lock = threading.Lock()
_db_lock = threading.Lock()


def get_embedder() -> TextEmbedding:
    """Lazily load and cache the local ONNX embedding model."""
    global _embedder
    if _embedder is None:
        with _embedder_lock:
            if _embedder is None:
                _embedder = TextEmbedding(model_name=settings.local_embedding_model)
    return _embedder


def serialize_f32(vec: list[float]) -> bytes:
    """Serialize a 384-dimensional float vector into little-endian bytes for sqlite-vec."""
    if len(vec) != 384:
        raise ValueError(f"Expected 384-dim vector, got {len(vec)}")
    return struct.pack(f"{len(vec)}f", *vec)


def embed_texts_sync(texts: list[str]) -> list[list[float]]:
    """Compute local ONNX embeddings synchronously (intended for threadpool execution)."""
    model = get_embedder()
    return [emb.tolist() for emb in model.embed(texts)]


def get_db(db_path: str | None = None) -> sqlite3.Connection:
    """Open a WAL-mode SQLite connection with the sqlite-vec extension loaded."""
    target_path = db_path or settings.db_path
    if target_path != ":memory:":
        os.makedirs(os.path.dirname(target_path) or ".", exist_ok=True)
    conn = sqlite3.connect(target_path, check_same_thread=False)
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """Create tables, FTS5 sync triggers, and sqlite-vec virtual tables if absent."""
    with _db_lock:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                candidate_name TEXT NOT NULL,
                role_title TEXT NOT NULL,
                source_uri TEXT NOT NULL,
                interview_plan_json TEXT NOT NULL,
                status TEXT DEFAULT 'ready',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS chunks (
                chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                source_file TEXT NOT NULL,
                content TEXT NOT NULL,
                FOREIGN KEY (session_id) REFERENCES sessions(session_id)
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
                content,
                source_file,
                content='chunks',
                content_rowid='chunk_id',
                tokenize='porter unicode61'
            );

            CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
                INSERT INTO chunks_fts(rowid, content, source_file)
                VALUES (new.chunk_id, new.content, new.source_file);
            END;

            CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
                INSERT INTO chunks_fts(chunks_fts, rowid, content, source_file)
                VALUES ('delete', old.chunk_id, old.content, old.source_file);
            END;

            CREATE VIRTUAL TABLE IF NOT EXISTS chunks_vec USING vec0(
                chunk_id INTEGER PRIMARY KEY,
                session_id TEXT PARTITION KEY,
                embedding float[384] distance_metric=cosine
            );

            CREATE TABLE IF NOT EXISTS turns (
                turn_id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                question_idx INTEGER NOT NULL,
                speaker TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT,
                kind TEXT NOT NULL,
                payload TEXT NOT NULL DEFAULT '{}',
                duration_ms REAL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id, event_id);
            CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind, event_id);

            CREATE TABLE IF NOT EXISTS evaluations (
                session_id TEXT PRIMARY KEY,
                rubric_coverage REAL NOT NULL DEFAULT 0.0,
                questions_advanced INTEGER NOT NULL DEFAULT 0,
                tool_calls INTEGER NOT NULL DEFAULT 0,
                rag_hits INTEGER NOT NULL DEFAULT 0,
                rag_avg_ms REAL NOT NULL DEFAULT 0.0,
                asr_turns INTEGER NOT NULL DEFAULT 0,
                asr_avg_ms REAL NOT NULL DEFAULT 0.0,
                grader_attempts INTEGER NOT NULL DEFAULT 0,
                grader_fallbacks INTEGER NOT NULL DEFAULT 0,
                degraded INTEGER NOT NULL DEFAULT 0,
                overall_score REAL,
                hire_recommendation TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        # Additive migration for installations created before the quality signals existed.
        for column, declaration in (
            ("followups_asked", "INTEGER NOT NULL DEFAULT 0"),
            ("barge_ins", "INTEGER NOT NULL DEFAULT 0"),
            ("asr_failures", "INTEGER NOT NULL DEFAULT 0"),
            ("avg_turn_e2e_ms", "REAL NOT NULL DEFAULT 0.0"),
            ("evidence_grounded_rate", "REAL NOT NULL DEFAULT 0.0"),
        ):
            try:
                conn.execute(f"ALTER TABLE evaluations ADD COLUMN {column} {declaration}")
            except sqlite3.OperationalError:
                pass
        conn.commit()


def record_turn_sync(
    conn: sqlite3.Connection,
    session_id: str,
    question_idx: int,
    speaker: str,
    content: str,
) -> None:
    """Thread-safe insert for a transcript turn or FSM event."""
    with _db_lock:
        conn.execute(
            "INSERT INTO turns (session_id, question_idx, speaker, content) VALUES (?, ?, ?, ?)",
            (session_id, question_idx, speaker, content),
        )
        conn.commit()


def set_session_status_sync(conn: sqlite3.Connection, session_id: str, status: str) -> None:
    """Update the lifecycle status of a prepared session."""
    with _db_lock:
        conn.execute(
            "UPDATE sessions SET status = ? WHERE session_id = ?", (status, session_id)
        )
        conn.commit()


def load_turns_sync(
    conn: sqlite3.Connection, session_id: str, after: int = 0, limit: int = 500
) -> list[dict]:
    """Transcript turns for a session after a turn_id cursor (live UI polling)."""
    with _db_lock:
        rows = conn.execute(
            """
            SELECT turn_id, question_idx, speaker, content, created_at
            FROM turns
            WHERE session_id = ? AND turn_id > ?
            ORDER BY turn_id ASC
            LIMIT ?
            """,
            (session_id, after, limit),
        ).fetchall()
    return [
        {
            "turn_id": row[0],
            "question_idx": row[1],
            "speaker": row[2],
            "content": row[3],
            "created_at": row[4],
        }
        for row in rows
    ]


def store_indexed_chunks_sync(
    conn: sqlite3.Connection,
    session_id: str,
    chunks: list[tuple[str, str]],
    vectors: list[list[float]],
) -> list[str]:
    """Insert chunk text and 384-d vectors in one transaction and return formatted blocks."""
    indexed_blocks: list[str] = []
    with _db_lock:
        for (src_file, chunk_text), vec in zip(chunks, vectors):
            cur = conn.execute(
                "INSERT INTO chunks (session_id, source_file, content) VALUES (?, ?, ?)",
                (session_id, src_file, chunk_text),
            )
            cid = cur.lastrowid
            conn.execute(
                "INSERT INTO chunks_vec (chunk_id, session_id, embedding) VALUES (?, ?, ?)",
                (cid, session_id, serialize_f32(vec)),
            )
            indexed_blocks.append(f"[chunk_id={cid}] {chunk_text}")
        conn.commit()
    return indexed_blocks


def save_session_sync(
    conn: sqlite3.Connection,
    session_id: str,
    candidate_name: str,
    role_title: str,
    source_uri: str,
    interview_plan_json: str,
) -> None:
    """Persist a compiled interview plan to SQLite."""
    with _db_lock:
        conn.execute(
            """
            INSERT INTO sessions (session_id, candidate_name, role_title, source_uri, interview_plan_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (session_id, candidate_name, role_title, source_uri, interview_plan_json),
        )
        conn.commit()


def load_session_plan_json_sync(conn: sqlite3.Connection, session_id: str) -> str | None:
    """Fetch stored interview plan JSON for a session ID if it exists."""
    with _db_lock:
        row = conn.execute(
            "SELECT interview_plan_json FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    return row[0] if row else None


def hybrid_search_sync(
    conn: sqlite3.Connection,
    session_id: str,
    query_text: str,
    top_k: int = 3,
    rrf_k: int = 60,
) -> list[dict]:
    """Run dense sqlite-vec cosine search + FTS5 BM25 search fused via RRF."""
    query_vec = embed_texts_sync([query_text])[0]
    safe_tokens = [f'"{tok}"' for tok in re.findall(r"[a-zA-Z0-9_]+", query_text)]

    with _db_lock:
        vec_rows = conn.execute(
            """
            SELECT chunk_id, distance
            FROM chunks_vec
            WHERE session_id = ? AND embedding MATCH ? AND k = 12
            """,
            (session_id, serialize_f32(query_vec)),
        ).fetchall()

        fts_rows = []
        if safe_tokens:
            fts_query = " OR ".join(safe_tokens)
            fts_rows = conn.execute(
                """
                SELECT c.chunk_id, bm25(chunks_fts) AS score
                FROM chunks_fts f
                JOIN chunks c ON c.chunk_id = f.rowid
                WHERE chunks_fts MATCH ? AND c.session_id = ?
                ORDER BY score LIMIT 12
                """,
                (fts_query, session_id),
            ).fetchall()

        rrf_scores: dict[int, float] = {}
        for rank, (cid, _) in enumerate(vec_rows, start=1):
            rrf_scores[cid] = rrf_scores.get(cid, 0.0) + 1.0 / (rrf_k + rank)
        for rank, (cid, _) in enumerate(fts_rows, start=1):
            rrf_scores[cid] = rrf_scores.get(cid, 0.0) + 1.0 / (rrf_k + rank)

        ranked_ids = sorted(rrf_scores, key=rrf_scores.get, reverse=True)[:top_k]
        results = []
        for cid in ranked_ids:
            row = conn.execute(
                "SELECT chunk_id, source_file, content FROM chunks WHERE chunk_id = ?",
                (cid,),
            ).fetchone()
            if row:
                results.append({"chunk_id": row[0], "source_file": row[1], "content": row[2]})
    return results


async def hybrid_search(
    conn: sqlite3.Connection,
    session_id: str,
    query_text: str,
    top_k: int = 3,
) -> list[dict]:
    """Async non-blocking wrapper around `hybrid_search_sync`."""
    return await asyncio.to_thread(hybrid_search_sync, conn, session_id, query_text, top_k)


def record_event_sync(
    conn: sqlite3.Connection,
    session_id: str | None,
    kind: str,
    payload: dict | None = None,
    duration_ms: float | None = None,
) -> None:
    """Append an observability event to the durable timeline."""
    with _db_lock:
        conn.execute(
            "INSERT INTO events (session_id, kind, payload, duration_ms) VALUES (?, ?, ?, ?)",
            (
                session_id,
                kind,
                json.dumps(payload or {}, default=str),
                duration_ms,
            ),
        )
        conn.commit()


def load_events_sync(
    conn: sqlite3.Connection, session_id: str | None = None, limit: int = 200
) -> list[dict]:
    """Read the newest events, optionally scoped to one session."""
    with _db_lock:
        if session_id:
            rows = conn.execute(
                """
                SELECT event_id, session_id, kind, payload, duration_ms, created_at
                FROM events WHERE session_id = ? ORDER BY event_id DESC LIMIT ?
                """,
                (session_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT event_id, session_id, kind, payload, duration_ms, created_at
                FROM events ORDER BY event_id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
    return [
        {
            "event_id": row[0],
            "session_id": row[1],
            "kind": row[2],
            "payload": json.loads(row[3]) if row[3] else {},
            "duration_ms": row[4],
            "created_at": row[5],
        }
        for row in rows
    ]


def save_evaluation_sync(conn: sqlite3.Connection, evaluation: dict) -> None:
    """Upsert the per-session evaluation signals."""
    columns = [
        "session_id",
        "rubric_coverage",
        "questions_advanced",
        "tool_calls",
        "rag_hits",
        "rag_avg_ms",
        "asr_turns",
        "asr_avg_ms",
        "grader_attempts",
        "grader_fallbacks",
        "degraded",
        "overall_score",
        "hire_recommendation",
        "followups_asked",
        "barge_ins",
        "asr_failures",
        "avg_turn_e2e_ms",
        "evidence_grounded_rate",
    ]
    with _db_lock:
        conn.execute(
            f"INSERT OR REPLACE INTO evaluations ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)})",
            tuple(evaluation.get(col) for col in columns),
        )
        conn.commit()


def load_evaluation_sync(conn: sqlite3.Connection, session_id: str) -> dict | None:
    """Fetch the per-session evaluation signals."""
    with _db_lock:
        cursor = conn.execute(
            "SELECT * FROM evaluations WHERE session_id = ?", (session_id,)
        )
        row = cursor.fetchone()
        columns = [description[0] for description in cursor.description]
    return dict(zip(columns, row)) if row else None
