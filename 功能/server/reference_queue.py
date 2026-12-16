"""Keep reference-bound retries separate from the deduplicated text library."""

import datetime
import json
import sqlite3
import uuid


def retry_root(conn: sqlite3.Connection, job_id: str, mode: str, params: dict) -> str:
    """Only retries of the original image job share its queue slot."""
    has_input = any(params.get(key) for key in ("referencesMeta", "sourceAssetId", "baseAssetId", "references"))
    if mode != "img2img" or not (has_input or params.get("provider") == "local"):
        return ""
    if source := params.get("sourceJobId"):
        row = conn.execute("SELECT retry_root FROM jobs WHERE id=?", (source,)).fetchone()
        if row and row["retry_root"]:
            return row["retry_root"]
    return job_id


def migrate(conn: sqlite3.Connection) -> None:
    """Run once inside the caller's schema transaction. Never recreate deleted entries."""
    conn.execute("ALTER TABLE jobs ADD COLUMN retry_root TEXT NOT NULL DEFAULT ''")
    for job in conn.execute("SELECT id, mode, params_json FROM jobs WHERE mode='img2img' ORDER BY rowid").fetchall():
        root = retry_root(conn, job["id"], job["mode"], json.loads(job["params_json"]))
        if root:
            conn.execute("UPDATE jobs SET retry_root=? WHERE id=?", (root, job["id"]))

    # SQLite cannot drop the old inline UNIQUE(prompt_hash) constraint in place.
    conn.execute("""CREATE TABLE scoped_prompts (
        id TEXT PRIMARY KEY, title TEXT NOT NULL, prompt TEXT NOT NULL, prompt_hash TEXT NOT NULL,
        source TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, source_job_id TEXT,
        retry_root TEXT NOT NULL DEFAULT '', UNIQUE(prompt_hash, retry_root)
    )""")
    conn.execute("""INSERT INTO scoped_prompts
        SELECT p.id,p.title,p.prompt,p.prompt_hash,p.source,p.created_at,p.updated_at,p.source_job_id,
               COALESCE(j.retry_root,'')
        FROM prompts p LEFT JOIN jobs j ON j.id=p.source_job_id ORDER BY p.rowid""")
    # Older failures could overwrite the source_job_id of an unrelated saved
    # text or mix row. Leave that row and its receipts in place, split off the
    # surviving reference job, and never infer additional retries from history.
    collisions = conn.execute("""
        SELECT p.*, j.title AS job_title FROM scoped_prompts p JOIN jobs j ON p.source_job_id=j.id
        WHERE p.retry_root<>'' AND (p.source<>'生图失败' OR EXISTS (
            SELECT 1 FROM mix_prompt_versions v WHERE v.current_prompt_id=p.id))
    """).fetchall()
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="microseconds")
    for row in collisions:
        conn.execute("UPDATE scoped_prompts SET source_job_id=NULL,retry_root='',updated_at=? WHERE id=?",
                     (now, row["id"]))
        conn.execute("""INSERT INTO scoped_prompts VALUES (?,?,?,?,'生图失败',?,?,?,?)""",
                     (str(uuid.uuid4()), row["job_title"] or row["title"], row["prompt"], row["prompt_hash"],
                      row["created_at"], row["updated_at"], row["source_job_id"], row["retry_root"]))
    # An unedited merged retry may still show the first image's title despite
    # targeting a later job. Preserve any title intentionally changed by the user.
    conn.execute("""UPDATE scoped_prompts SET title=(SELECT title FROM jobs WHERE id=source_job_id),updated_at=?
                    WHERE retry_root<>'' AND created_at=updated_at AND EXISTS (
                        SELECT 1 FROM jobs WHERE id=source_job_id AND title<>'' AND title<>scoped_prompts.title
                    )""", (now,))
    conn.execute("DROP TABLE prompts")
    conn.execute("ALTER TABLE scoped_prompts RENAME TO prompts")
    conn.execute("CREATE INDEX idx_prompts_updated ON prompts(updated_at DESC)")
