"""Offline end-to-end check of the local retrieval stack.

Verifies that the real ONNX embedding model, FTS5 sync triggers, and sqlite-vec
384-dimensional cosine search all work together. No external API keys required.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.db import (  # noqa: E402
    embed_texts_sync,
    get_db,
    hybrid_search_sync,
    init_schema,
    serialize_f32,
)


def main() -> None:
    conn = get_db(":memory:")
    init_schema(conn)

    session_id = "verify_session"
    conn.execute(
        "INSERT INTO chunks (session_id, source_file, content) VALUES (?, ?, ?)",
        (
            session_id,
            "raft.md",
            "Raft uses randomized election timeouts to prevent split votes.",
        ),
    )
    chunk_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    vector = embed_texts_sync(["Raft consensus leader election randomized timeout"])[0]
    if len(vector) != 384:
        raise AssertionError(f"Expected 384-dim embedding, got {len(vector)}")

    conn.execute(
        "INSERT INTO chunks_vec (chunk_id, session_id, embedding) VALUES (?, ?, ?)",
        (chunk_id, session_id, serialize_f32(vector)),
    )
    conn.commit()

    hits = hybrid_search_sync(conn, session_id, "split votes election", top_k=1)
    if not hits or "Raft" not in hits[0]["content"]:
        raise AssertionError(f"Hybrid search returned unexpected result: {hits}")

    fts_rows = conn.execute(
        'SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH \'"Raft"\''
    ).fetchall()
    if not fts_rows:
        raise AssertionError("FTS5 sync trigger did not index the inserted chunk")

    conn.close()
    print("OK: local ONNX embeddings + FTS5 triggers + sqlite-vec hybrid RAG verified")


if __name__ == "__main__":
    main()
