"""Durable local receipts for remix and portrait writing tasks."""

import hashlib
import json
import logging
import sqlite3
import threading

from server import unified_mix
from server.db import utc_now
from server.generator import GenerationError
from server.mix_intake import _plan_title, finish_mix_intake, generate_and_store_mix, require_mix_id


LOGGER = logging.getLogger(__name__)
CREATION_SOURCE = "CCD 直闪创作"
LEVEL_NAMES = {"close": "保守", "free": "自由", "bold": "大胆"}


def _creation_metadata(options, result, saved=()):
    metadata = {k: options[k] for k in ("count", "source", "style", "level")}
    metadata["savedPromptIds"] = [item["promptId"] for item in saved]
    fields = ("textModel", "textModelSource", "textProfile")
    records = result.get("models")
    models = []
    for row in records if isinstance(records, list) and records else [result]:
        if isinstance(row, dict):
            record = {k: row[k] for k in fields if isinstance(row.get(k), str) and row[k]}
            if record:
                models.append(record)
    if models:
        # Preserve profile-only calls without inferring a model ID from a profile.
        reported = next((row for row in reversed(models) if "textModel" in row), models[-1])
        metadata.update(reported, models=models)
    return metadata


def _creation_outputs(conn, prompt_ids):
    """Resolve live queue links without mutating the original idempotent receipt."""
    rows = conn.execute("""
        WITH selected(id) AS (SELECT value FROM json_each(?)),
        images AS (
            SELECT json_extract(j.params_json, '$.libraryPromptId') AS prompt_id, a.id AS asset_id,
                   row_number() OVER (
                       PARTITION BY json_extract(j.params_json, '$.libraryPromptId')
                       ORDER BY a.created_at DESC, a.rowid DESC
                   ) AS position
            FROM jobs j JOIN assets a ON a.id=j.asset_id
            WHERE j.mode IN ('text2img','img2img') AND j.status='completed'
              AND json_extract(j.params_json, '$.libraryPromptId') IN (SELECT id FROM selected)
        )
        SELECT s.id, p.id IS NOT NULL AS pending, i.asset_id
        FROM selected s LEFT JOIN prompts p ON p.id=s.id
        LEFT JOIN images i ON i.prompt_id=s.id AND i.position=1
    """, (json.dumps(prompt_ids),))
    return {row["id"]: {
        "queueState": "pending" if row["pending"] else "generated" if row["asset_id"] else "removed",
        "assetId": row["asset_id"],
    } for row in rows}


class RemixRequests:
    def __init__(self, db):
        self.db = db
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.worker = None

    def submit(self, body):
        if (not isinstance(body, dict) or set(body) != {"requestId", "batch", "options"}
                or type(body["batch"]) is not bool or not isinstance(body["options"], dict)):
            raise GenerationError("请提供混搭请求编号、类型及选项")
        if body["options"].get("sourceKind", "assets") != "assets" or "promptIds" in body["options"]:
            raise GenerationError("请选择图片作为混搭来源")
        request_id = require_mix_id(body["requestId"])
        require_mix_id(body["options"].get("mixGroupId"))
        return self._enqueue(request_id, {"batch": body["batch"], "options": body["options"]})

    def submit_refinement(self, body):
        request_id = require_mix_id(body.get("requestId"))
        group, preview = unified_mix.validate_refinement(self.db, body)
        # Transient UI status must not change the fingerprint on a network retry.
        plan = {key: preview[key] for key in ("versionId", "lineageToken", "prompt", "dimensions")}
        if "corpus" in preview:
            plan["corpus"] = preview["corpus"]
        labels = "、".join(unified_mix.DIMENSIONS[key] for key in preview["creativeAxes"])
        return self._enqueue(request_id, {"operation": "refine", "groupId": group, "plan": plan},
                             task_title=_plan_title({**plan, "summary": labels or "提示词"}, "混搭创作"))

    def _enqueue(self, request_id, command, *, task_title=None):
        payload = json.dumps(command, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        with self.db._connect() as conn:
            inserted = conn.execute("""INSERT INTO remix_requests(id,fingerprint,status,payload,updated_at)
                            VALUES(?,?,'queued',?,unixepoch()) ON CONFLICT(id) DO NOTHING""",
                         (request_id, digest, payload)).rowcount
            if inserted and task_title:
                now = utc_now()
                added = conn.execute("""INSERT INTO jobs(id,mode,title,prompt,params_json,status,created_at,updated_at)
                                VALUES(?,?,?,'',?,'queued',?,?) ON CONFLICT(id) DO NOTHING""",
                             (request_id, "mix_refine", task_title, "{}", now, now)).rowcount
                if not added:
                    raise GenerationError("该请求编号已用于其他任务", status=409)
            row = conn.execute("SELECT * FROM remix_requests WHERE id=?", (request_id,)).fetchone()
            if row["fingerprint"] != digest:
                raise GenerationError("该请求编号已用于另一组参数", status=409)
        if row["status"] in ("queued", "running", "saving"):
            self._wake()
        return self._public(row)

    @staticmethod
    def _public(row):
        status = row["status"]
        result = {"requestId": row["id"], "status": "running" if status == "saving" else status}
        if status == "completed":
            result["result"] = json.loads(row["result"])
        if status == "failed":
            result.update(error=row["error"], errorStatus=row["error_status"])
        return result

    def status(self, request_id):
        with self.db._connect() as conn:
            row = conn.execute("""SELECT r.* FROM remix_requests r WHERE r.id=?
                AND NOT EXISTS (SELECT 1 FROM jobs WHERE id=r.id AND mode='portrait_create')""",
                               (request_id,)).fetchone()
        if row is None:
            raise GenerationError("尚未登记这次混搭请求", status=404)
        return self._public(row)

    def creation_status(self, request_id=None):
        query = """SELECT r.* FROM remix_requests r JOIN jobs j ON j.id=r.id
            WHERE j.mode='portrait_create' """
        with self.db._connect() as conn:
            if request_id is None:
                row = conn.execute(query + "ORDER BY r.rowid DESC LIMIT 1").fetchone()
                return self._public(row) if row and row["error_status"] != 410 else {}
            row = conn.execute(query + "AND r.id=?", (request_id,)).fetchone()
        if row is None:
            raise GenerationError("尚未登记这次创作请求", status=404)
        return self._public(row)

    def creation_batches(self, selected=None):
        """Poll every active batch and recent outcomes without transferring draft bodies."""
        with self.db._connect() as conn:
            conn.execute("BEGIN")
            rows = conn.execute("""
                WITH batches AS (
                    SELECT r.rowid AS seq, r.id, r.status, j.created_at, j.params_json,
                           substr(coalesce(nullif(json_extract(r.payload, '$.options.idea'), ''),
                                           json_extract(r.result, '$.items[0].title')), 1, 36) AS label
                    FROM remix_requests r JOIN jobs j ON j.id=r.id
                    WHERE j.mode='portrait_create' AND r.error_status IS NOT 410
                )
                SELECT * FROM batches
                WHERE status IN ('queued','running','saving') OR id=? OR seq IN (
                    SELECT seq FROM batches WHERE status IN ('completed','failed')
                    ORDER BY seq DESC LIMIT 8
                )
                ORDER BY seq DESC
            """, (selected,)).fetchall()
            current = next((r for r in rows if r["id"] == selected and r["status"] == "completed"), None)
            outputs = _creation_outputs(conn, json.loads(current["params_json"])["savedPromptIds"]) if current else None
        items = []
        for row in rows:
            params = json.loads(row["params_json"])
            items.append({
                "requestId": row["id"], "createdAt": row["created_at"], "label": row["label"] or "",
                "status": "running" if row["status"] == "saving" else row["status"],
                "source": params["source"], "level": params["level"], "count": params["count"],
                "saved": len(params["savedPromptIds"]),
            })
        return {"items": items, **({"outputs": outputs} if outputs is not None else {})}

    def active_count(self):
        with self.db._connect() as conn:
            return conn.execute("""SELECT COUNT(*) FROM remix_requests
                                   WHERE status IN ('queued','running','saving')""").fetchone()[0]

    def resume(self):
        # Before the checkpoint, only text model calls may have happened. After it,
        # replay the same version IDs against intake's existing idempotent receipts.
        if self.active_count():
            self._wake()

    def shutdown(self):
        # Leave unclaimed receipts for the next owner. A claimed request must
        # finish or checkpoint before the workspace changes hands.
        with self.lock:
            self.stopping.set()
            worker = self.worker
        if worker is not None:
            worker.join()

    def _wake(self):
        with self.lock:
            if self.worker is None and not self.stopping.is_set():
                self.worker = threading.Thread(target=self._drain, daemon=True, name="remix-requests")
                self.worker.start()

    def _drain(self):
        delay = 1
        while not self.stopping.is_set():
            try:
                self._process_ready()
                return
            except sqlite3.OperationalError:
                LOGGER.exception("混搭任务暂时无法写库，稍后继续")
                self.stopping.wait(delay)
                delay = min(delay * 2, 30)
            except Exception:
                LOGGER.exception("混搭任务队列执行异常")
                with self.lock:
                    self.worker = None
                return

    def _process_ready(self):
        # Only the single drain worker claims rows. A prior attempt may have
        # lost its SQLite connection before it could persist the result.
        with self.db._connect() as conn:
            conn.execute("UPDATE remix_requests SET status='queued' WHERE status='running'")
        while True:
            with self.lock, self.db._connect() as conn:
                if self.stopping.is_set():
                    return
                row = conn.execute("""SELECT * FROM remix_requests WHERE status IN ('queued','saving')
                                      ORDER BY rowid LIMIT 1""").fetchone()
                if row is None:
                    # Keep compact request IDs after the browser recovery window so
                    # a stale tab cannot accidentally resubmit a consumed group.
                    conn.execute("""UPDATE remix_requests SET status='failed', result=NULL, error_status=410,
                                    error='这次任务的回执已过期，请在 Prompt 管理查看已收录的方案'
                                    WHERE status='completed' AND updated_at < unixepoch()-604800
                                    AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.id=remix_requests.id
                                                    AND j.mode='portrait_create')""")
                    self.worker = None
                    return
                if row["status"] == "queued":
                    conn.execute("UPDATE remix_requests SET status='running' WHERE id=?", (row["id"],))
                    conn.execute("""UPDATE jobs SET status='running',updated_at=?
                                    WHERE mode IN ('mix_refine','portrait_create') AND id=?""",
                                 (utc_now(), row["id"]))
            self._run(row)

    def _save_creation(self, request_id, options, result):
        # Commit ordinary prompts and the terminal receipt together. A resumed request
        # cannot recreate a prompt that has already been edited, consumed or removed.
        with self.db._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            saved = []
            for item in result["items"]:
                title = self.db._prompt_text(item["title"], "标题").strip()
                if item.get("concept"):
                    title = f"{LEVEL_NAMES[options['level']]} {len(saved) + 1:02d} · {title}"
                prompt = self.db._prompt_text(item["prompt"], "提示词")
                added, created = self.db._add_library_prompt(conn, title, prompt, CREATION_SOURCE)
                if created:
                    notes = {k: item[k] for k in ("castKey", "concept", "modelId", "modelTitle") if k in item}
                    saved.append({"title": added["title"], "prompt": added["prompt"], "promptId": added["id"],
                                  **notes})
            if not saved:
                message = "本次创作与待拍内容重复，没有新增提示词" if result["items"] else "本次创作没有可用的提示词"
                raise GenerationError(message, status=409, details={"models": result.get("models", [])})
            warnings = list(result.get("warnings", []))
            skipped = len(result["items"]) - len(saved)
            if skipped:
                warnings.append(f"已跳过 {skipped} 条重复提示词。")
            receipt = {**result, "items": saved, "count": options["count"], "warnings": warnings}
            metadata = _creation_metadata(options, result, saved)
            conn.execute("""UPDATE jobs SET status='completed',params_json=?,updated_at=?
                            WHERE id=? AND mode='portrait_create'""",
                         (json.dumps(metadata), utc_now(), request_id))
            conn.execute("""UPDATE remix_requests SET status='completed',result=?,payload=NULL,
                            updated_at=unixepoch() WHERE id=?""",
                         (json.dumps(receipt, ensure_ascii=False), request_id))

    def _run(self, row):
        request_id = row["id"]
        payload = json.loads(row["payload"])
        refinement = payload.get("operation") == "refine"
        creating = payload.get("operation") == "create"

        def checkpoint(result):
            with self.db._connect() as conn:
                conn.execute("""UPDATE remix_requests SET status='saving',result=?,updated_at=unixepoch()
                                WHERE id=?""", (json.dumps(result, ensure_ascii=False), request_id))

        try:
            if creating:
                # Preserve recoverable historical output, but never restart the retired writer.
                if row["status"] != "saving" or not row["result"]:
                    raise GenerationError("人像创作已停用，未找到可恢复的生成结果。", status=409)
                self._save_creation(request_id, payload["options"], json.loads(row["result"]))
                return
            if refinement:
                if row["status"] == "saving":
                    result = json.loads(row["result"])
                else:
                    result = unified_mix.refine(self.db, payload)
                    result["mixGroupId"] = payload["groupId"]
                    checkpoint(result)
                result = finish_mix_intake(self.db, result, "unified", False)
                if result.get("intakeError"):
                    # Saving is server-owned. Retry the checkpoint without calling the model again.
                    raise sqlite3.OperationalError(result["intakeError"])
            elif row["status"] == "saving":
                result = finish_mix_intake(self.db, json.loads(row["result"]),
                                           payload["options"].get("sourceKind", "assets"), payload["batch"])
            else:
                result = generate_and_store_mix(self.db, payload["options"], batch=payload["batch"],
                                                checkpoint=checkpoint)
        except sqlite3.OperationalError:
            raise
        except Exception as exc:
            if isinstance(exc, GenerationError):
                error, status = str(exc), exc.status
            else:
                LOGGER.exception("提示词任务执行异常 %s", request_id)
                error, status = "提示词任务执行异常，请查看工作台日志", 500
            with self.db._connect() as conn:
                conn.execute("""UPDATE remix_requests SET status='failed', error=?, error_status=?,
                                payload=NULL, result=NULL, updated_at=unixepoch() WHERE id=?""",
                             (error, status, request_id))
                if refinement:
                    conn.execute("UPDATE jobs SET status='failed',error=?,updated_at=? WHERE id=? AND mode='mix_refine'",
                                 (error, utc_now(), request_id))
                if creating:
                    details = exc.details if isinstance(exc, GenerationError) else {}
                    metadata = _creation_metadata(payload["options"], details)
                    conn.execute("""UPDATE jobs SET status='failed',error=?,params_json=?,updated_at=?
                                    WHERE id=? AND mode='portrait_create'""",
                                 (error, json.dumps(metadata), utc_now(), request_id))
            return
        with self.db._connect() as conn:
            conn.execute("""UPDATE remix_requests SET status='completed', result=?, payload=NULL,
                            updated_at=unixepoch() WHERE id=?""",
                         (json.dumps(result, ensure_ascii=False), request_id))
            if refinement:
                metadata = {key: result["polish"][key] for key in ("textModel", "textModelSource", "textProfile")
                            if key in result.get("polish", {})}
                metadata["savedPromptId"] = result["promptId"]
                conn.execute("""UPDATE jobs SET status='completed',params_json=?,updated_at=?
                                WHERE id=? AND mode='mix_refine'""",
                             (json.dumps(metadata), utc_now(), request_id))

