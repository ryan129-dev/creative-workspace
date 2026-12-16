"""Persistent portrait dimensions with independent provenance and queue lifetime."""

import json

from server import fragment_rejections
from server.image_prompt_cleanup import clean_image_prompt
from server.portrait_dimensions import DIMENSIONS, axis_label, split_mix_dimensions
from server.prompt_hash import ZERO_WIDTH, prompt_hash


def fragment_id(axis, text):
    return prompt_hash(axis + "\n" + text)


def init_schema(conn):
    # Do not use executescript: the schema and data migrations must commit together.
    for statement in (
        """CREATE TABLE IF NOT EXISTS fragment_sources(
               id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, source TEXT NOT NULL,
               prompt_hash TEXT NOT NULL, restricted INTEGER NOT NULL DEFAULT 0)""",
        "CREATE INDEX IF NOT EXISTS idx_fragment_origin_hash ON fragment_sources(prompt_hash)",
        """CREATE TABLE IF NOT EXISTS fragments(
               id TEXT PRIMARY KEY, axis TEXT NOT NULL, body TEXT NOT NULL, disabled INTEGER NOT NULL DEFAULT 0)""",
        """CREATE TABLE IF NOT EXISTS fragment_members(
               source_id TEXT NOT NULL REFERENCES fragment_sources(id) ON DELETE CASCADE, axis TEXT NOT NULL,
               fragment_id TEXT NOT NULL REFERENCES fragments(id), PRIMARY KEY(source_id,axis))""",
        "CREATE INDEX IF NOT EXISTS idx_fragment_members_part ON fragment_members(fragment_id)",
        "CREATE TABLE IF NOT EXISTS fragment_migrations(version INTEGER PRIMARY KEY)",
        "CREATE TABLE IF NOT EXISTS removed_prompt_sources(source_id TEXT PRIMARY KEY)",
        """CREATE TABLE IF NOT EXISTS mix_source_settings(
               source_id TEXT PRIMARY KEY REFERENCES fragment_sources(id) ON DELETE CASCADE,
               enabled INTEGER NOT NULL, excluded_axes TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS mix_source_edits(
               source_id TEXT PRIMARY KEY REFERENCES fragment_sources(id) ON DELETE CASCADE,
               base_hash TEXT NOT NULL, title TEXT, parts_json TEXT NOT NULL)""",
    ):
        conn.execute(statement)


def prune_unused(conn):
    conn.execute("""DELETE FROM fragments WHERE disabled=0 AND NOT EXISTS(
                    SELECT 1 FROM fragment_members m WHERE m.fragment_id=fragments.id)""")


def forget_source(conn, source_id):
    conn.execute("DELETE FROM fragment_sources WHERE id=? AND restricted=0", (source_id,))
    prune_unused(conn)


def restrict_source(conn, source_id, expected_hash=None):
    row = conn.execute("SELECT prompt_hash FROM fragment_sources WHERE id=?", (source_id,)).fetchone()
    if not row or expected_hash and row["prompt_hash"] != expected_hash:
        return False
    conn.execute("UPDATE fragment_sources SET restricted=1 WHERE id=?", (source_id,))
    conn.execute("DELETE FROM fragment_members WHERE source_id=?", (source_id,))
    prune_unused(conn)
    return True


def disable_fragment(conn, fragment_key):
    # A tombstone outlives old provenance and later imports of the same dimension/text.
    conn.execute("""INSERT INTO fragments(id,axis,body,disabled) VALUES(?,'','',1)
                    ON CONFLICT(id) DO UPDATE SET body='',disabled=1""", (fragment_key,))


def _contains_success(conn, digest):
    return conn.execute("""SELECT 1 FROM jobs WHERE prompt_hash=? AND mode='text2img'
                           AND status='completed' AND prompt_image_saved=1 LIMIT 1""", (digest,)).fetchone() is not None


def source_has_success(conn, source_id):
    row = conn.execute("SELECT kind,prompt_hash FROM fragment_sources WHERE id=?", (source_id,)).fetchone()
    if row:
        return row["kind"] == "asset" or _contains_success(conn, row["prompt_hash"])
    if source_id.startswith("asset:"):
        # Older liked assets may be selectable in 收藏混搭 even without structured sections.
        item = conn.execute("""SELECT COALESCE(json_extract(j.params_json,'$.effectiveImagePrompt'), j.prompt) AS executed,
                                      a.prompt_hash FROM assets a JOIN jobs j ON j.asset_id=a.id
                               WHERE a.id=? AND j.status='completed' AND j.prompt_image_saved=1 LIMIT 1""",
                            (source_id.removeprefix("asset:"),)).fetchone()
        return bool(item and prompt_hash(item["executed"]) == item["prompt_hash"])
    return False


def _store(conn, source_id, kind, title, source, digest, parts):
    old = conn.execute("SELECT * FROM fragment_sources WHERE id=?", (source_id,)).fetchone()
    restricted = bool(old and old["prompt_hash"] == digest and old["restricted"])
    conn.execute("""INSERT INTO fragment_sources(id,kind,title,source,prompt_hash,restricted)
                    VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET title=excluded.title,
                    source=excluded.source,prompt_hash=excluded.prompt_hash,restricted=excluded.restricted""",
                 (source_id, kind, title, source, digest, restricted))
    conn.execute("DELETE FROM fragment_members WHERE source_id=?", (source_id,))
    if restricted:
        return
    for axis, body in parts.items():
        key = fragment_id(axis, body)
        conn.execute("INSERT INTO fragments(id,axis,body) VALUES(?,?,?) ON CONFLICT(id) DO NOTHING",
                     (key, axis, body))
        conn.execute("INSERT INTO fragment_members(source_id,axis,fragment_id) VALUES(?,?,?)", (source_id, axis, key))


def _parts(prompt):
    return {axis: body for axis, body in split_mix_dimensions(prompt, allow_prose=False).items()
            if body.translate(ZERO_WIDTH).strip(" *#_-\t\n")}


def _is_child(conn, record):
    if record["source"] in ("十维混搭", "收藏混搭", "文生图混搭"):
        return True
    return conn.execute("""SELECT 1 FROM mix_prompt_versions WHERE prompt_id=? AND was_created=1 LIMIT 1""",
                        (record["id"],)).fetchone() is not None


def record_rejected_dimensions(conn, job):
    """Remember the attributed fragment and blocked combination without creating a donor."""
    params = json.loads(job["params_json"])
    if (job["status"] != "failed" or not fragment_rejections.is_content_rejected(job["error"], params)
            or not fragment_rejections.is_original_request(job["mode"], params)):
        return
    original = job["library_prompt"] or job["prompt"]
    if prompt_hash(original) != job["prompt_hash"]:
        return
    source_id = params.get("libraryPromptId") or params.get("pendingOriginalId")
    row = conn.execute("SELECT id,source FROM prompts WHERE id=?", (source_id,)).fetchone()
    if _is_child(conn, row or {"id": source_id, "source": ""}):
        return
    parts = _parts(clean_image_prompt(original))
    if not parts:
        return

    # Attribution belongs to the submitted text. A later edit or deletion of the
    # source must not revive it, but another source may still share the exact fragment.
    attributed = fragment_rejections.attributed_dimension(job["prompt"], params)
    if attributed:
        axis, sent_body = attributed
        disable_fragment(conn, fragment_id(axis, sent_body))
        body = parts.get(axis)
        excerpt = params.get("rejectedPromptExcerpt")
        if body and body != sent_body and excerpt and excerpt in body:
            disable_fragment(conn, fragment_id(axis, body))
    if job["mode"] == "text2img":
        combo_key = fragment_rejections.combination_key(parts)
        conn.execute("UPDATE fragment_rejected_requests SET combo_key=? WHERE job_id=? AND combo_key IS NULL",
                     (combo_key, job["id"]))


def active_sources(conn):
    rows = conn.execute("""SELECT s.id,s.kind,s.title,s.source,s.prompt_hash,m.axis,f.body,f.id AS fragment_id
                           FROM fragment_sources s JOIN fragment_members m ON m.source_id=s.id
                           JOIN fragments f ON f.id=m.fragment_id
                           WHERE s.restricted=0 AND f.disabled=0 ORDER BY s.rowid DESC,m.rowid""")
    paused = fragment_rejections.paused_sources(conn)
    result = {}
    omitted = set()
    for r in rows:
        if r["id"] in omitted:
            continue
        if r["id"] not in result and (r["id"], r["prompt_hash"]) in paused and not source_has_success(conn, r["id"]):
            omitted.add(r["id"])
            continue
        item = result.setdefault(r["id"], {"id": r["id"], "kind": r["kind"], "title": r["title"], "source": r["source"],
                                           "sourceHash": r["prompt_hash"], "parts": {}, "fragmentIds": {}})
        item["parts"][r["axis"]] = r["body"]
        item["fragmentIds"][r["axis"]] = r["fragment_id"]
    for item in result.values():
        item["prompt"] = "\n".join(f"{axis_label(axis)}：{value}" for axis, value in item["parts"].items())
    # Re-saving an archived word creates a fresh shooting request. Keep its durable
    # provenance, but do not give the same candidate more weight in the draw.
    unique = {}
    for item in result.values():
        signature = (item["kind"], item["sourceHash"], tuple(sorted(item["fragmentIds"].items())))
        unique.setdefault(signature, item)
    return list(unique.values())


def stats(conn):
    sources, restricted = conn.execute("SELECT COUNT(*),COALESCE(SUM(restricted),0) FROM fragment_sources").fetchone()
    eligible = active_sources(conn)
    fragments = {fid for row in eligible for fid in row["fragmentIds"].values()}
    return {"sources": sources, "eligibleSources": len(eligible), "restrictedSources": restricted, "fragments": len(fragments)}


def sync_liked_asset(conn, asset_id):
    source_id = "asset:" + asset_id
    row = conn.execute("""SELECT a.title,a.prompt_hash,
                                COALESCE(json_extract(j.params_json,'$.effectiveImagePrompt'), j.prompt) AS executed,
                                j.library_prompt,j.params_json
                         FROM assets a JOIN jobs j ON j.asset_id=a.id AND j.status='completed'
                           AND j.mode IN ('text2img','img2img') AND j.prompt_image_saved=1
                         WHERE a.id=? AND a.liked=1 ORDER BY j.rowid DESC LIMIT 1""", (asset_id,)).fetchone()
    if row and prompt_hash(row["executed"]) == row["prompt_hash"]:
        params = json.loads(row["params_json"])
        if not any(params.get(k) for k in ("presetKind", "stylePreset", "studioStyleModule", "outfitAction", "recreateArchive", "conversionTags")):
            # Older jobs can have tool framing absent from the original library text.
            source = params.get("effectiveImagePrompt") or row["library_prompt"] or row["executed"]
            parts = _parts(source)
            if parts:
                _store(conn, source_id, "asset", row["title"], "喜欢的成片", prompt_hash(source), parts)
                prune_unused(conn)
                return
    forget_source(conn, source_id)


def migrate(conn):
    if not conn.execute("SELECT 1 FROM fragment_migrations WHERE version=1").fetchone():
        for row in conn.execute("SELECT id FROM assets WHERE liked=1").fetchall():
            sync_liked_asset(conn, row["id"])
        fragment_rejections.backfill(conn)
        conn.execute("INSERT INTO fragment_migrations(version) VALUES(1)")
    if not conn.execute("SELECT 1 FROM fragment_migrations WHERE version=4").fetchone():
        conn.execute("""INSERT OR IGNORE INTO removed_prompt_sources(source_id)
                        SELECT id FROM fragment_sources WHERE kind='prompt'""")
        conn.execute("DELETE FROM fragment_sources WHERE kind='prompt' AND restricted=0")
        prune_unused(conn)
        conn.execute("INSERT INTO fragment_migrations(version) VALUES(4)")
