"""Persist exact request and fragment-combination decisions without inferring a rejected axis."""

import base64
import hashlib
import hmac
import json
from functools import lru_cache

from server.image_prompt_cleanup import clean_image_prompt
from server.portrait_dimensions import HEADINGS, _heading, portrait_mix_parts, split_mix_dimensions, split_portrait_mix_dimensions
from server.prompt_hash import prompt_hash


LEGACY_REJECTION = "参考素材或本次组合未通过 ChatGPT 内容安全检查"
REJECTION_CODES = {"CONTENT_REJECTED", "moderation_blocked", "content_policy_violation"}


def is_content_rejected(error, params):
    code = params.get("errorCode")
    if code:
        return code in REJECTION_CODES
    # Older jobs only saved the bridge's own public message.
    return isinstance(error, str) and error.startswith(LEGACY_REJECTION)


def is_original_request(mode, params):
    return mode in ("text2img", "img2img") and not any(params.get(k) for k in (
        "portraitMixId", "presetKind", "stylePreset", "studioStyleModule", "outfitAction", "recreateArchive",
        "conversionTags"))


def snapshot_pending_original(conn, mode, prompt, params):
    """Bind a pasted studio original to the queue revision that existed at submission."""
    params = {k: v for k, v in params.items() if k not in ("pendingOriginalId", "pendingOriginalRevision")}
    if mode != "text2img" or params.get("libraryPromptId") or not is_original_request(mode, params):
        return params
    row = conn.execute("""SELECT p.id,p.updated_at FROM prompts p WHERE p.retry_root='' AND p.prompt_hash=? AND p.prompt=?
        AND p.source NOT IN ('十维混搭','收藏混搭','文生图混搭')
        AND NOT EXISTS(SELECT 1 FROM mix_prompt_versions m WHERE m.current_prompt_id=p.id)
        """, (prompt_hash(prompt), prompt)).fetchone()
    if row:
        return {**params, "pendingOriginalId": row["id"], "pendingOriginalRevision": row["updated_at"]}
    return params


def init_schema(conn):
    # execute each DDL statement in the caller's transaction, including old schema migrations.
    statements = (
        "CREATE TABLE IF NOT EXISTS fragment_signing_key(id INTEGER PRIMARY KEY CHECK(id=1), secret BLOB NOT NULL)",
        "INSERT OR IGNORE INTO fragment_signing_key VALUES(1,randomblob(32))",
        """CREATE TABLE IF NOT EXISTS fragment_mix_lineage(
            version_id TEXT PRIMARY KEY, combo_key TEXT NOT NULL, donors_json TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS fragment_rejected_requests(
            job_id TEXT PRIMARY KEY, request_key TEXT NOT NULL, combo_key TEXT)""",
        "CREATE INDEX IF NOT EXISTS idx_fragment_rejected_request ON fragment_rejected_requests(request_key)",
        """CREATE TABLE IF NOT EXISTS rejected_image_prompts(
            job_id TEXT PRIMARY KEY, request_key TEXT NOT NULL)""",
        "CREATE INDEX IF NOT EXISTS idx_rejected_image_prompt ON rejected_image_prompts(request_key)",
        """CREATE TABLE IF NOT EXISTS fragment_source_outcomes(
            source_id TEXT NOT NULL, source_hash TEXT NOT NULL, combo_key TEXT NOT NULL, accepted INTEGER NOT NULL,
            PRIMARY KEY(source_id,source_hash,combo_key,accepted))""",
    )
    for statement in statements:
        conn.execute(statement)


def _bytes(data):
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False, sort_keys=True).encode()


def combination_key(parts):
    return hashlib.sha256(_bytes({axis: prompt_hash(text) for axis, text in parts.items()})).hexdigest()


@lru_cache(maxsize=1024)
def _portrait_blocked_key(combo, prompt):
    """Translate only a complete, verifiable rejected recipe when its section names change."""
    body = clean_image_prompt(prompt)
    old = split_mix_dimensions(body, allow_prose=False)
    if not old or combination_key(old) != combo:
        return None
    projected = split_portrait_mix_dimensions(body, allow_prose=False)
    for key, text in old.items():
        represented = portrait_mix_parts({key: text})
        # Dropping even one section would ban a subset of the rejected request.
        if not represented or any(text not in projected.get(axis, "") for axis in represented):
            return None
    return combination_key(projected)


def projected_blocks(conn):
    return {key for combo, prompt in conn.execute("""
        SELECT DISTINCT r.combo_key, COALESCE(NULLIF(j.library_prompt,''), j.prompt)
        FROM fragment_rejected_requests r JOIN jobs j ON j.id=r.job_id
        WHERE r.combo_key IS NOT NULL AND j.mode='text2img'
    """) if (key := _portrait_blocked_key(combo, prompt))}


def blocked_combinations(db, *, portrait=False):
    with db._connect() as conn:
        blocked = {row[0] for row in conn.execute(
            "SELECT DISTINCT combo_key FROM fragment_rejected_requests WHERE combo_key IS NOT NULL"
        )}
        return blocked | projected_blocks(conn) if portrait and blocked else blocked


def paused_sources(conn):
    return {tuple(row) for row in conn.execute("""
        SELECT source_id,source_hash FROM fragment_source_outcomes GROUP BY source_id,source_hash
        HAVING COUNT(DISTINCT combo_key)>=3 AND MAX(accepted)=0
    """)}


def _request_key(mode, prompt, params, job_id=None):
    refs = []
    for item in params.get("referencesMeta") or []:
        identity = (item.get("assetId") or item.get("uploadSha256")) if isinstance(item, dict) else None
        if not identity:
            # Legacy uploads sometimes only retained their display name.
            identity = ["unknown-reference", job_id]
        refs.append(identity)
    if mode == "img2img" and not refs:
        refs = [["unknown-reference", job_id]]
    return hashlib.sha256(_bytes([mode, prompt_hash(prompt), refs])).hexdigest()


def request_blocked(conn, mode, prompt, params):
    raw_key = _request_key(mode, prompt, params)
    effective = params.get("effectiveImagePrompt")
    if effective is None:
        effective = clean_image_prompt(prompt)
    sent_key = _request_key(mode, effective, params)
    return conn.execute("""
        SELECT 1 FROM fragment_rejected_requests WHERE request_key IN (?,?)
        UNION ALL SELECT 1 FROM rejected_image_prompts WHERE request_key IN (?,?) LIMIT 1
        """, (raw_key, sent_key, raw_key, sent_key)).fetchone() is not None


def _signing_key(conn):
    return conn.execute("SELECT secret FROM fragment_signing_key WHERE id=1").fetchone()[0]


def corpus_signature(conn, group_id, version_id, selection):
    """Bind optional writing examples to one preview, separate from the actual donor lineage."""
    payload = _bytes(["mix-corpus-v1", group_id, version_id, selection])
    return hmac.digest(_signing_key(conn), payload, "sha256").hex()


def lineage_token(db, group_id, kind, plan):
    """Bind the server-selected donor versions to the final text for a durable write-only retry."""
    from server.fragment_store import fragment_id

    dims = plan["dimensions"]
    if not dims or any(not d.get("sourceId") or not d.get("sourceText") for d in dims):
        # Earlier intake clients had only final text, with no attributable source.
        return None
    parts = {d["key"]: d["sourceText"] for d in dims}
    donors = []
    for d in dims:
        source_id = d["sourceId"] if kind in ("prompts", "unified") else "asset:" + d["sourceId"]
        donor = [source_id, d.get("sourceHash", ""), d["key"], fragment_id(d["key"], d["sourceText"]),
                 prompt_hash(d["sourceText"]), prompt_hash(d["text"])]
        if d.get("originalFragmentIds"):
            donor.append(d["originalFragmentIds"])
        donors.append(donor)
    payload = _bytes([group_id, kind, plan["versionId"], prompt_hash(plan["prompt"]), combination_key(parts), donors])
    with db._connect() as conn:
        signature = hmac.digest(_signing_key(conn), payload, "sha256")
    return base64.urlsafe_b64encode(signature + payload).decode("ascii")


def read_lineage(conn, token, group_id, kind, version_id, prompt):
    if not token:
        return None
    try:
        if not isinstance(token, str) or len(token) > 2_000_000:
            raise ValueError
        raw = base64.b64decode(token, altchars=b"-_", validate=True)
        signature, payload = raw[:32], raw[32:]
        if not hmac.compare_digest(signature, hmac.digest(_signing_key(conn), payload, "sha256")):
            raise ValueError
        g, k, v, digest, combo_key, donors = json.loads(payload)
        if (g, k, v, digest) != (group_id, kind, version_id, prompt_hash(prompt)):
            raise ValueError
    except (ValueError, TypeError, UnicodeError) as exc:
        raise ValueError("混搭来源记录与本次方案不匹配") from exc
    return combo_key, donors


def register_lineage(conn, lineage, version_id):
    if lineage:
        combo_key, donors = lineage
        conn.execute("INSERT OR IGNORE INTO fragment_mix_lineage VALUES(?,?,?)",
                     (version_id, combo_key, json.dumps(donors)))


def unavailable_donors(conn, donors):
    for donor in donors:
        origin, digest, _, fid = donor[:4]
        fragments = [fid, *donor[6]] if len(donor) > 6 else [fid]
        if conn.execute("""SELECT 1 FROM fragments WHERE disabled=1 AND id IN (SELECT value FROM json_each(?))
                           UNION ALL SELECT 1 FROM fragment_sources WHERE restricted=1 AND (id=? OR prompt_hash=?)
                           UNION ALL SELECT 1 FROM removed_prompt_sources WHERE source_id=? LIMIT 1""",
                        (json.dumps(fragments), origin, digest, origin)).fetchone():
            return True
    return False


def attributed_dimension(prompt, params):
    """Locate a provider-attributed excerpt in exactly one dimension of the actual input."""
    digest = params.get("rejectedPromptExcerptHash")
    if not digest:
        return None
    sent = params.get("effectiveImagePrompt", prompt)
    parts = split_mix_dimensions(sent, allow_prose=False)
    excerpt = params.get("rejectedPromptExcerpt")
    if excerpt is not None:
        if (not isinstance(excerpt, str) or not excerpt.strip() or prompt_hash(excerpt) != digest
                or sent.count(excerpt) != 1):
            return None
        matches = [(axis, body) for axis, body in parts.items() if excerpt in body]
        # Some providers include the heading in the excerpt. A trailing piece of
        # the preceding section must never be attributed to the next heading.
        if not matches:
            quoted = split_mix_dimensions(excerpt, allow_prose=False)
            header = _heading(excerpt.splitlines()[0].strip())
            axes = quoted.keys() if excerpt.lstrip().startswith("## ") else (HEADINGS.get(header[2], ()) if header else ())
            if len(quoted) == 1 and quoted.keys() == set(axes):
                axis, quote_body = next(iter(quoted.items()))
                if quote_body and quote_body in parts.get(axis, ""):
                    matches = [(axis, parts[axis])]
    else:
        # Older receipts only saved a hash; a partial excerpt cannot be located reliably.
        matches = [(axis, body) for axis, body in parts.items() if prompt_hash(body) == digest
                   and sent.count(body) == 1]
    return matches[0] if len(matches) == 1 else None


def record_outcome(conn, job, version):
    """Record terminal moderation/success evidence; reference-specific failures cannot ban a text mix."""
    params = json.loads(job["params_json"])
    rejected = job["status"] == "failed" and is_content_rejected(job["error"], params)
    success = job["status"] == "completed" and job["prompt_image_saved"]
    if not rejected and not success:
        return False
    line = None
    # A pre-existing in-flight request can be reused by multiple queue versions. Only
    # the version actually submitted supplied these fragments; matching prose is insufficient.
    if (version and params.get("portraitMixId") == version["version_id"]
            and version["prompt_hash"] == job["prompt_hash"]):
        line = conn.execute("SELECT combo_key,donors_json FROM fragment_mix_lineage WHERE version_id=?",
                            (version["version_id"],)).fetchone()
    combo = line[0] if line and job["mode"] == "text2img" else None
    if rejected:
        conn.execute("INSERT OR IGNORE INTO fragment_rejected_requests VALUES(?,?,?)",
                     (job["id"], _request_key(job["mode"], job["prompt"], params, job["id"]), combo))
        effective = params.get("effectiveImagePrompt")
        if effective is not None and effective != job["prompt"]:
            conn.execute("INSERT OR IGNORE INTO rejected_image_prompts(job_id, request_key) VALUES(?,?)",
                         (job["id"], _request_key(job["mode"], effective, params, job["id"])))
    if rejected and not params.get("portraitMixId"):
        from server.fragment_store import record_rejected_dimensions
        record_rejected_dimensions(conn, job)
    if line:
        donors = json.loads(line[1])
        if combo:
            conn.executemany("INSERT OR IGNORE INTO fragment_source_outcomes VALUES(?,?,?,?)",
                             [(d[0], d[1], combo, int(bool(success))) for d in donors if d[1]])
        if rejected and (attributed := attributed_dimension(job["prompt"], params)):
            from server.fragment_store import disable_fragment
            axis, sent_body = attributed
            for donor in donors:
                _, _, donor_axis, fid, source_digest, final_digest = donor[:6]
                if donor_axis == axis and source_digest == final_digest == prompt_hash(sent_body):
                    disable_fragment(conn, fid)
    return rejected


def remove_rejected_pending(conn, job, version=None):
    params = json.loads(job["params_json"])
    ids = {value for value in (params.get("libraryPromptId"),
                                version["current_prompt_id"] if version and version["was_created"] else None) if value}
    pasted_id = params.get("pendingOriginalId") if job["mode"] == "text2img" and is_original_request(job["mode"], params) else None
    # A newer in-flight/unknown attempt may still own the queue row with this text.
    conn.execute("""DELETE FROM prompts WHERE prompt_hash=? AND retry_root=? AND (
          (source_job_id=? AND prompt=?)
          OR (id=? AND updated_at=? AND prompt=?)
          OR (id IN (SELECT value FROM json_each(?))
              AND (source_job_id IS NULL OR source_job_id=? OR source_job_id=?)))
        AND NOT EXISTS(SELECT 1 FROM jobs j WHERE j.id!=? AND j.retry_root=prompts.retry_root
            AND j.mode IN ('text2img','img2img') AND j.status IN ('queued','running','unknown')
            AND (json_extract(j.params_json,'$.libraryPromptId')=prompts.id OR j.prompt_hash=prompts.prompt_hash))""",
                 (job["prompt_hash"], job["retry_root"], job["id"], job["library_prompt"] or job["prompt"],
                  pasted_id, params.get("pendingOriginalRevision"), job["prompt"],
                  json.dumps(sorted(ids)), job["id"], params.get("sourceJobId"), job["id"]))


def backfill(conn):
    """Mark explicit old refusals once, leaving unrelated or edited queue records alone."""
    from server.db import StudioDB
    for job in conn.execute("SELECT * FROM jobs WHERE status='failed' AND mode IN ('text2img','img2img')"):
        if not is_content_rejected(job["error"], json.loads(job["params_json"])):
            continue
        version = StudioDB._mix_version_for_job(conn, job)
        record_outcome(conn, job, version)
        if version:
            # Historical aliases only identify the donor when a real submission referenced it.
            if not json.loads(job["params_json"]).get("portraitMixId") and version["reused_job_id"] != job["id"]:
                version = None
        remove_rejected_pending(conn, job, version)
