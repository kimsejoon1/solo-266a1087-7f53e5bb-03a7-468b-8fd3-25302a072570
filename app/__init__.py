"""Flask recovery console for a single forward-only TAR tape drive."""

from __future__ import annotations

import os
import secrets
import threading
import time
from io import BytesIO
from pathlib import Path
from typing import Any

from flask import (
    Flask,
    abort,
    jsonify,
    render_template,
    request,
    send_file,
)

from .catalog import CatalogError, CatalogFile, CatalogStore
from .executor import (
    DriveBusy,
    ExecutionError,
    ResumeBlocked,
    RunRecord,
    TapeDrive,
    check_download_allowed,
    execute_plan,
    preview_resume,
    resume_plan,
)
from .solver import PlanError, PlanItem, solve

MAX_SELECTION = 8
MAX_RUNS_IN_MEMORY = 20


class RunStore:
    """Thread-safe store of executed runs (delivered data kept in memory)."""

    def __init__(self, limit: int = MAX_RUNS_IN_MEMORY):
        self._limit = limit
        self._lock = threading.Lock()
        self._runs: dict[str, RunRecord] = {}
        self._order: list[str] = []
        self._resume_locks: dict[str, threading.Lock] = {}

    def put(self, record: RunRecord) -> None:
        with self._lock:
            self._runs[record.run_id] = record
            self._order.append(record.run_id)
            self._resume_locks.setdefault(record.run_id, threading.Lock())
            while len(self._order) > self._limit:
                dropped = self._order.pop(0)
                self._runs.pop(dropped, None)
                self._resume_locks.pop(dropped, None)

    def get(self, run_id: str) -> RunRecord | None:
        with self._lock:
            return self._runs.get(run_id)

    def resume_lock(self, run_id: str) -> threading.Lock:
        """One lock per run so duplicate resume requests execute only once."""
        with self._lock:
            return self._resume_locks.setdefault(run_id, threading.Lock())


def create_app(*, volumes_dir: str | Path | None = None, testing: bool = False) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
    app.config["TESTING"] = testing

    root = Path(volumes_dir or os.environ.get("VOLUMES_DIR", "volumes"))
    if not root.is_absolute():
        root = (Path(app.root_path).parent / root).resolve()
    app.config["VOLUMES_DIR"] = str(root)
    app.extensions["catalog_store"] = CatalogStore(root)
    app.extensions["run_store"] = RunStore()
    app.extensions["tape_drive"] = TapeDrive()

    @app.get("/")
    def index():
        try:
            catalog = app.extensions["catalog_store"].get()
        except CatalogError as exc:
            return (
                render_template("error.html", title="样例卷不可用", message=str(exc)),
                503,
            )
        public_volumes = [volume.to_public() for volume in catalog.volumes]
        all_files = [item for volume in catalog.volumes for item in volume.files]
        return render_template(
            "index.html",
            volumes=public_volumes,
            files=[item.to_public() for item in all_files],
            max_selection=MAX_SELECTION,
            volume_count=len(public_volumes),
            file_count=len(all_files),
            total_bytes=sum(item.size for item in all_files),
        )

    @app.get("/api/volumes")
    def api_volumes():
        try:
            catalog = app.extensions["catalog_store"].get()
        except CatalogError as exc:
            return jsonify({"error": str(exc)}), 503
        return jsonify({"volumes": [volume.to_public() for volume in catalog.volumes]})

    @app.post("/api/plan")
    def api_plan():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "请求体必须是 JSON 对象。"}), 400
        try:
            catalog = app.extensions["catalog_store"].get()
        except CatalogError as exc:
            return jsonify({"error": str(exc)}), 503

        order = payload.get("order")
        staging_limit = payload.get("staging_limit")
        max_mounts = payload.get("max_mounts")

        field_errors: dict[str, str] = {}
        if not isinstance(order, list) or not order:
            field_errors["order"] = "请按交付顺序选择至少 1 个文件。"
        elif len(order) > MAX_SELECTION:
            field_errors["order"] = f"一次最多选择 {MAX_SELECTION} 个文件。"
        elif len({str(item) for item in order}) != len(order):
            field_errors["order"] = "所选文件不能重复。"
        elif any(not isinstance(item, str) for item in order):
            field_errors["order"] = "文件标识格式不正确。"

        selected: list[CatalogFile] = []
        if not field_errors.get("order"):
            for file_id in order:
                item = catalog.files_by_id.get(file_id)
                if item is None:
                    field_errors["order"] = f"未知文件：{file_id}"
                    break
                selected.append(item)

        staging_limit = _parse_limit(
            staging_limit, "staging_limit", 1, 1_000_000_000, field_errors
        )
        max_mounts = _parse_limit(max_mounts, "max_mounts", 1, 64, field_errors)
        if field_errors:
            return jsonify({"error": "输入有误。", "field_errors": field_errors}), 400

        plan_items = [
            PlanItem(
                index=index,
                file_id=item.file_id,
                name=item.name,
                volume_id=item.volume_id,
                volume_label=item.volume_label,
                offset=item.offset,
                size=item.size,
                sha256=item.sha256,
            )
            for index, item in enumerate(selected)
        ]
        try:
            result = solve(plan_items, staging_limit)
        except PlanError as exc:
            return jsonify({"error": str(exc)}), 400

        response = {
            "selection": [item.to_public() for item in selected],
            "staging_limit": staging_limit,
            "max_mounts": max_mounts,
        }
        if not result["feasible"]:
            response.update(
                {
                    "feasible": False,
                    "reason": result["reason"],
                    "message": result["message"],
                    "min_staging": result.get("min_staging"),
                }
            )
            # Still show how many mounts the fewest-mount plan needs when the
            # only blocker is the staging limit, so the user can adjust it.
            suggestion = _suggest_bounds(plan_items)
            response["suggestion"] = suggestion
            return jsonify(response)

        plan = result["plan"]
        feasible = plan["mounts"] <= max_mounts
        response.update(
            {
                "feasible": feasible,
                "reason": "ok" if feasible else "mount_limit",
                "min_mounts": plan["mounts"],
                "peak_staging": plan["peak_staging"],
                "total_bytes": plan["total_bytes"],
                "plan": plan,
            }
        )
        if not feasible:
            response["message"] = (
                f"在暂存上限 {staging_limit} 字节下，最少需要 {plan['mounts']} 次挂载，"
                f"超过上限 {max_mounts} 次。"
            )
            response["suggestion"] = _suggest_bounds(plan_items)
        return jsonify(response)

    @app.post("/api/run")
    def api_run():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "请求体必须是 JSON 对象。"}), 400
        try:
            catalog = app.extensions["catalog_store"].get()
        except CatalogError as exc:
            return jsonify({"error": str(exc)}), 503

        order = payload.get("order")
        plan = payload.get("plan")
        staging_limit = payload.get("staging_limit")
        max_mounts = payload.get("max_mounts")
        fault_enabled = bool(payload.get("fault_enabled"))
        fault_file_id = payload.get("fault_file_id")

        if not isinstance(order, list) or not order:
            return jsonify({"error": "缺少交付顺序。"}), 400
        if not isinstance(plan, dict) or not isinstance(plan.get("steps"), list):
            return jsonify({"error": "缺少恢复计划。"}), 400
        if len(order) > MAX_SELECTION:
            return jsonify({"error": f"一次最多选择 {MAX_SELECTION} 个文件。"}), 400

        selected: list[CatalogFile] = []
        for file_id in order:
            item = catalog.files_by_id.get(str(file_id))
            if item is None:
                return jsonify({"error": f"未知文件：{file_id}"}), 400
            selected.append(item)

        errors: dict[str, str] = {}
        staging_limit = _parse_limit(
            staging_limit, "staging_limit", 1, 1_000_000_000, errors
        )
        max_mounts = _parse_limit(max_mounts, "max_mounts", 1, 64, errors)
        if errors:
            return jsonify({"error": "输入有误。", "field_errors": errors}), 400

        # Re-derive the plan server-side; never trust client-provided steps.
        plan_items = [
            PlanItem(
                index=index,
                file_id=item.file_id,
                name=item.name,
                volume_id=item.volume_id,
                volume_label=item.volume_label,
                offset=item.offset,
                size=item.size,
                sha256=item.sha256,
            )
            for index, item in enumerate(selected)
        ]
        try:
            result = solve(plan_items, staging_limit)
        except PlanError as exc:
            return jsonify({"error": str(exc)}), 400
        if not result["feasible"]:
            return jsonify({"error": result["message"], "reason": result["reason"]}), 422
        server_plan = result["plan"]
        if server_plan["mounts"] > max_mounts:
            return (
                jsonify(
                    {
                        "error": (
                            f"在暂存上限 {staging_limit} 字节下最少需要 "
                            f"{server_plan['mounts']} 次挂载，超过上限 {max_mounts}。"
                        ),
                        "reason": "mount_limit",
                    }
                ),
                422,
            )
        if plan.get("mounts") != server_plan.get("mounts"):
            # A stale client plan must not change what actually runs.
            app.logger.info("client plan differs from server plan; using server plan")

        fault_after_bytes = None
        if fault_enabled:
            fault_file = next(
                (item for item in selected if item.file_id == fault_file_id), None
            )
            if fault_file is None:
                return jsonify({"error": "模拟错误文件不在所选文件中。"}), 400
            raw = payload.get("fault_after_bytes")
            if raw in (None, ""):
                fault_after_bytes = None
            else:
                try:
                    fault_after_bytes = int(raw)
                except (TypeError, ValueError):
                    return jsonify({"error": "模拟错误位置必须是整数。"}), 400
                if not 1 <= fault_after_bytes < fault_file.size:
                    return (
                        jsonify(
                            {
                                "error": (
                                    "模拟错误位置必须落在文件内部（1 到 "
                                    f"{fault_file.size - 1} 字节之间）。"
                                )
                            }
                        ),
                        400,
                    )

        run_id = f"run-{int(time.time() * 1000):x}-{secrets.token_hex(3)}"
        try:
            record = execute_plan(
                catalog=catalog,
                plan=server_plan,
                selected=selected,
                staging_limit=staging_limit,
                max_mounts=max_mounts,
                fault_file_id=fault_file_id if fault_enabled else None,
                fault_after_bytes=fault_after_bytes,
                run_id=run_id,
                drive=app.extensions["tape_drive"],
            )
        except DriveBusy as exc:
            return jsonify({"error": str(exc), "reason": "drive_busy"}), 409
        except (ExecutionError, PlanError) as exc:
            return jsonify({"error": str(exc)}), 500

        app.extensions["run_store"].put(record)
        return jsonify(_record_public(app, record))

    @app.get("/api/run/<run_id>")
    def api_run_status(run_id: str):
        record = app.extensions["run_store"].get(run_id)
        if record is None:
            return jsonify({"error": "找不到该次执行记录，可能已过期。"}), 404
        return jsonify(_record_public(app, record))

    @app.post("/api/run/<run_id>/resume")
    def api_run_resume(run_id: str):
        run_store = app.extensions["run_store"]
        record = run_store.get(run_id)
        if record is None:
            return jsonify({"error": "找不到该次执行记录，可能已过期。"}), 404
        try:
            catalog = app.extensions["catalog_store"].get()
        except CatalogError as exc:
            return jsonify({"error": str(exc)}), 503

        selected = _selected_for_record(catalog, record)
        if selected is None:
            return jsonify({"error": "原方案引用的文件已不在样例卷中。"}), 409

        lock = run_store.resume_lock(run_id)
        # Serialise attempts for this round.  A duplicate request waits for the
        # in-flight one, then sees the finished record and returns it without
        # executing anything a second time.
        if not lock.acquire(timeout=30):
            return (
                jsonify(
                    {
                        "error": "该轮已有一条续跑请求正在执行，请稍后查看结果。",
                        "reason": "resume_in_progress",
                    }
                ),
                409,
            )
        try:
            record = run_store.get(run_id)
            if record is None:
                return jsonify({"error": "找不到该次执行记录，可能已过期。"}), 404
            if record.status == "delivered":
                if record.resumes:
                    # Idempotent: the same resume request was already carried
                    # out, so just return the finished record.
                    return jsonify(_record_public(app, record))
                return (
                    jsonify({"error": "该轮已完整交付，没有可续跑的中断记录。"}),
                    409,
                )
            if not record.resumable or record.resume_state is None:
                return (
                    jsonify({"error": "该轮没有可续跑的中断记录。"}),
                    409,
                )
            drive = app.extensions["tape_drive"]
            preview = preview_resume(record, drive)
            if preview.get("blocked"):
                # Do not mount or read anything: report the shortfall and keep
                # the original download links intact.
                return (
                    jsonify(
                        {
                            "error": preview["blocked"]["message"],
                            "reason": preview["blocked"]["reason"],
                            "resume": preview,
                            "record": _record_public(app, record),
                        }
                    ),
                    422,
                )
            try:
                resume_plan(
                    record=record,
                    catalog=catalog,
                    selected=selected,
                    drive=drive,
                )
            except ResumeBlocked as exc:
                return (
                    jsonify(
                        {
                            "error": str(exc),
                            "reason": exc.reason,
                            "details": exc.details,
                            "record": _record_public(app, record),
                        }
                    ),
                    exc.status,
                )
            except DriveBusy as exc:
                return jsonify({"error": str(exc), "reason": "drive_busy"}), 409
            except ExecutionError as exc:
                return jsonify({"error": str(exc)}), 500
            return jsonify(_record_public(app, record))
        finally:
            lock.release()

    @app.post("/api/run/<run_id>/resume-preview")
    def api_run_resume_preview(run_id: str):
        record = app.extensions["run_store"].get(run_id)
        if record is None:
            return jsonify({"error": "找不到该次执行记录，可能已过期。"}), 404
        return jsonify(
            {
                "preview": preview_resume(
                    record, app.extensions["tape_drive"]
                ),
                "record": _record_public(app, record),
            }
        )

    @app.get("/download/<run_id>/<int:index>")
    def download(run_id: str, index: int):
        record = app.extensions["run_store"].get(run_id)
        if record is None:
            abort(404, description="找不到该次执行记录。")
        try:
            item = check_download_allowed(record, index)
        except ExecutionError as exc:
            abort(403, description=str(exc))
        return send_file(
            BytesIO(item.data),
            mimetype="application/octet-stream",
            as_attachment=True,
            download_name=Path(item.name).name,
            max_age=0,
        )

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True})

    @app.errorhandler(404)
    def not_found(error):
        if request.path.startswith("/api/"):
            return jsonify({"error": getattr(error, "description", "未找到资源。")}), 404
        return render_template("error.html", title="未找到", message="页面不存在。"), 404

    @app.errorhandler(403)
    def forbidden(error):
        if request.path.startswith("/api/"):
            return jsonify({"error": getattr(error, "description", "禁止访问。")}), 403
        return render_template("error.html", title="禁止访问", message=str(error.description)), 403

    return app


def _record_public(app: Flask, record: RunRecord) -> dict[str, Any]:
    """Record payload plus a live resume preview (without touching the drive)."""
    drive = app.extensions["tape_drive"]
    preview = (
        preview_resume(record, drive)
        if record.resumable and record.status == "failed"
        else {"available": False}
    )
    return record.to_public({"preview": preview})


def _selected_for_record(catalog, record: RunRecord) -> list[CatalogFile] | None:
    """Rebuild the original selection order from the stored plan."""
    selected: list[CatalogFile] = []
    for item in sorted(record.plan.get("files", []), key=lambda it: it["index"]):
        file = catalog.files_by_id.get(item.get("id"))
        if file is None:
            return None
        selected.append(file)
    return selected


def _parse_limit(value, name: str, minimum: int, maximum: int, errors: dict[str, str]):
    if value is None or value == "":
        errors[name] = "请填写该上限。"
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        errors[name] = "必须是整数。"
        return None
    if parsed < minimum or parsed > maximum:
        errors[name] = f"必须在 {minimum} 到 {maximum} 之间。"
        return None
    return parsed


def _suggest_bounds(items: list[PlanItem]) -> dict[str, int | None]:
    """Cheap heuristic bounds used to help the user adjust the limits."""
    if not items:
        return {"min_staging": None, "min_mounts": None, "min_mounts_unbounded": None}
    largest = max(item.size for item in items)
    total = sum(item.size for item in items)
    try:
        unlimited = solve(items, total)
    except PlanError:
        unlimited = {"feasible": False, "max_mounts": None}
    mounts_at_largest = None
    try:
        result = solve(items, largest)
        if result["feasible"]:
            mounts_at_largest = result["plan"]["mounts"]
    except PlanError:
        pass
    return {
        "min_staging": largest,
        "min_mounts_unbounded": unlimited.get("plan", {}).get("mounts")
        if unlimited.get("feasible")
        else None,
        "min_mounts_at_min_staging": mounts_at_largest,
    }
