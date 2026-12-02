"""Flask 入口：路由 + SSE。"""
import os
import threading
import uuid
from typing import Optional, Tuple

from flask import Flask, Response, jsonify, request, send_from_directory

from sdk.delete_all_resources import DELETE_OPERATIONS, fetch_project_list, validate_credentials
from sdk.runner_core import CLEANUP_MODES, resolve_env_name
from web import accounts
from web.auto_manager import (
    AutoCleanupManager,
    AutoConflictError,
    AutoScopeError,
    AutoStateError,
)
from web.mode_lock import ModeLock
from web.scan_manager import ScanManager
from web.sse import stream_events, stream_scan_events
from web.task_manager import Task, TaskManager, _load_regions_for_env


def _err(code: str, http: int, message: Optional[str] = None) -> Tuple[Response, int]:
    return jsonify(error=message or code, code=code), http


def create_app(testing: bool = False) -> Tuple[Flask, TaskManager]:
    app = Flask(
        __name__,
        static_folder=os.path.join(os.path.dirname(__file__), "static"),
        static_url_path="",
    )
    # 保持 dict 插入顺序输出 JSON（区域接口按 region 文件数组顺序返回给前端）
    app.json.sort_keys = False
    manager = TaskManager(autostart=not testing)
    scan_manager = ScanManager()
    auto_manager = AutoCleanupManager(scan_manager)
    scan_manager.on_scan_finished = auto_manager.on_scan_finished
    mode_lock = ModeLock(manager, auto_manager)
    # 模式提交互斥：三个会改变模式占用状态的路由在此锁内完成「查模式锁 + 执行」，
    # 消除 check-then-act 的 TOCTOU 窗口（多标签页同时提交时两种模式不得同时运行）
    mode_submit_lock = threading.Lock()
    app.config["TASK_MANAGER"] = manager
    app.config["SCAN_MANAGER"] = scan_manager
    app.config["AUTO_MANAGER"] = auto_manager
    app.config["MODE_LOCK"] = mode_lock

    @app.route("/")
    def index():
        return send_from_directory(app.static_folder, "index.html")

    @app.route("/api/accounts", methods=["GET"])
    def get_accounts():
        return jsonify(accounts=accounts.list_accounts())

    @app.route("/api/accounts", methods=["POST"])
    def save_account():
        payload = request.get_json(silent=True) or {}
        public_key = (payload.get("public_key") or "").strip()
        private_key = (payload.get("private_key") or "").strip()
        base_url = (payload.get("base_url") or "").strip()
        # 必填项齐全时，先校验公私钥能否获取项目
        if public_key and private_key and base_url:
            ok, msg = validate_credentials(public_key, private_key, base_url or None)
            if not ok:
                return _err("INVALID_CREDENTIALS", 400, f"公私钥校验失败: {msg}")
        try:
            acct = accounts.upsert_account(payload)
        except ValueError as e:
            return _err("INVALID_PARAM", 400, str(e))
        return jsonify(account=acct)

    @app.route("/api/accounts", methods=["DELETE"])
    def remove_account():
        account_id = (request.args.get("id") or "").strip()
        if not account_id:
            return _err("INVALID_PARAM", 400, "id 不能为空")
        if not accounts.delete_account(account_id):
            return _err("ACCOUNT_NOT_FOUND", 404)
        return jsonify(ok=True)

    @app.route("/api/regions")
    def get_regions():
        account_id = (request.args.get("account_id") or "").strip()
        if not account_id:
            return jsonify({})
        acct = accounts.get_account(account_id)
        if not acct:
            return _err("ACCOUNT_NOT_FOUND", 404)
        env_name = resolve_env_name(acct["base_url"])
        try:
            regions = _load_regions_for_env(env_name)
            return jsonify(regions)
        except FileNotFoundError as e:
            return _err("INTERNAL", 500, str(e))

    @app.route("/api/resources")
    def get_resources():
        return jsonify([name for name, _ in DELETE_OPERATIONS])

    @app.route("/api/snapshot")
    def get_snapshot():
        return jsonify(manager.snapshot())

    @app.route("/api/projects", methods=["POST"])
    def get_projects():
        payload = request.get_json(silent=True) or {}
        account_id = (payload.get("account_id") or "").strip()
        if not account_id:
            return _err("INVALID_PARAM", 400, "account_id 不能为空")
        acct = accounts.get_account(account_id)
        if not acct:
            return _err("ACCOUNT_NOT_FOUND", 404)
        projects = fetch_project_list(
            acct["public_key"], acct["private_key"], base_url=acct["base_url"] or None
        )
        return jsonify(projects=projects)

    VALID_RESOURCE_NAMES = {name for name, _ in DELETE_OPERATIONS}

    def _resolve_account(payload: dict):
        account_id = (payload.get("account_id") or "").strip()
        if not account_id:
            return None, "account_id 不能为空"
        acct = accounts.get_account(account_id)
        if not acct:
            return None, "账号不存在"
        return acct, None

    def _validate_time_filter(tf) -> Optional[str]:
        if tf is None:
            return None
        if not isinstance(tf, dict):
            return "time_filter 必须是对象"
        mode = tf.get("mode")
        if mode == "preset":
            try:
                value = int(tf.get("value"))
            except (TypeError, ValueError):
                return "preset 的 value 必须是正整数"
            if value <= 0:
                return "preset 的 value 必须是正整数"
            if tf.get("unit") not in {"hour", "day"}:
                return "preset 的 unit 必须是 hour 或 day"
        elif mode == "custom":
            start = tf.get("start_ts")
            end = tf.get("end_ts")
            if not isinstance(start, int) or not isinstance(end, int):
                return "custom 的 start_ts/end_ts 必须是整数"
            if start > end:
                return "custom 的 start_ts 不能大于 end_ts"
        else:
            return "time_filter 的 mode 必须是 preset 或 custom"
        return None

    def _validate_payload(payload: dict) -> Optional[str]:
        if not isinstance(payload, dict):
            return "请求体必须是 JSON 对象"
        acct, err = _resolve_account(payload)
        if err:
            return err
        pids = payload.get("project_ids")
        if not isinstance(pids, list) or not pids or not all(isinstance(p, str) and p.strip() for p in pids):
            return "project_ids 必须是非空字符串数组"
        regions = payload.get("selected_regions")
        if not isinstance(regions, list) or not regions:
            return "selected_regions 不能为空"
        resources = payload.get("selected_resources")
        if not isinstance(resources, list) or not resources:
            return "selected_resources 不能为空"
        # 区域必须是该账号对应环境下的合法 key
        env_name = resolve_env_name(acct["base_url"])
        try:
            valid_regions = set(_load_regions_for_env(env_name).keys())
        except FileNotFoundError as e:
            return f"区域文件加载失败: {e}"
        invalid_r = set(regions) - valid_regions
        if invalid_r:
            return f"未知区域: {sorted(invalid_r)}"
        # 资源名必须合法
        invalid_res = set(resources) - VALID_RESOURCE_NAMES
        if invalid_res:
            return f"未知资源类型: {sorted(invalid_res)}"
        # 清理模式（可选，缺省 parallel）
        cm = payload.get("cleanup_mode")
        if cm is not None and cm not in CLEANUP_MODES:
            return "cleanup_mode 必须是 parallel、zone_parallel 或 serial"
        # 时间范围过滤（可选）
        return _validate_time_filter(payload.get("time_filter"))

    @app.route("/api/tasks", methods=["POST"])
    def submit_task():
        payload = request.get_json(silent=True) or {}
        if mode_lock.auto_active():
            return _err("MODE_CONFLICT", 409, "自动清理进行中，手动模式已禁用")
        err = _validate_payload(payload)
        if err:
            return _err("INVALID_PARAM", 400, err)
        acct = accounts.get_account((payload.get("account_id") or "").strip())
        with mode_submit_lock:
            # 锁内复查：消除检查与入队之间的竞态窗口
            if mode_lock.auto_active():
                return _err("MODE_CONFLICT", 409, "自动清理进行中，手动模式已禁用")
            task = Task(
                task_id=uuid.uuid4().hex[:8],
                account_id=acct["id"],
                account_name=acct["name"],
                env_name=resolve_env_name(acct["base_url"]),
                api_url=acct["base_url"],
                public_key=acct["public_key"],
                private_key=acct["private_key"],
                project_ids=[p.strip() for p in payload["project_ids"]],
                selected_regions=list(payload["selected_regions"]),
                selected_resources=list(payload["selected_resources"]),
                time_filter=payload.get("time_filter"),
                cleanup_mode=payload.get("cleanup_mode") or "parallel",
            )
            pos = manager.submit(task)
        return jsonify(task_id=task.task_id, position=pos)

    def _find_task(task_id):
        """在手动与自动两个 TaskManager 中查找任务。"""
        return manager.get(task_id) or auto_manager.task_manager.get(task_id)

    @app.route("/api/tasks/<task_id>")
    def get_task(task_id):
        t = _find_task(task_id)
        if not t:
            return _err("TASK_NOT_FOUND", 404)
        return jsonify(t.to_public_dict())

    @app.route("/api/tasks/<task_id>/stop", methods=["POST"])
    def stop_task(task_id):
        t = _find_task(task_id)
        if not t:
            return _err("TASK_NOT_FOUND", 404)
        if t.state in {"succeeded", "failed", "stopped"}:
            return _err("TASK_FINISHED", 409, "任务已结束")
        # 自动清理任务请走 /api/auto/run/<id>/cancel；此处只停手动任务
        if manager.get(task_id) is None:
            return _err("TASK_NOT_FOUND", 404)
        ok = manager.stop(task_id)
        return jsonify(ok=ok)

    @app.route("/api/tasks/<task_id>/stream")
    def stream_task(task_id):
        t = _find_task(task_id)
        if not t:
            return _err("TASK_NOT_FOUND", 404)
        resp = Response(stream_events(t), mimetype="text/event-stream")
        resp.headers["Cache-Control"] = "no-cache"
        resp.headers["X-Accel-Buffering"] = "no"
        return resp

    # ---------- 资源扫描（自动清理模式）与自动流程 ----------

    @app.route("/api/mode-status")
    def mode_status():
        return jsonify(mode_lock.as_dict())

    @app.route("/api/auto/scan", methods=["POST"])
    def auto_scan():
        payload = request.get_json(silent=True) or {}
        acct, err = _resolve_account(payload)
        if err:
            code, http = ("ACCOUNT_NOT_FOUND", 404) if err == "账号不存在" else ("INVALID_PARAM", 400)
            return _err(code, http, err)
        pid = (payload.get("project_id") or "").strip()
        if not pid:
            return _err("INVALID_PARAM", 400, "project_id 不能为空")
        if mode_lock.manual_busy():
            return _err("MODE_CONFLICT", 409, "手动清理进行中，请等待完成或取消")
        with mode_submit_lock:
            # 锁内复查 + 启动：与手动提交串行化，消除 TOCTOU 窗口
            if mode_lock.manual_busy():
                return _err("MODE_CONFLICT", 409, "手动清理进行中，请等待完成或取消")
            try:
                run = auto_manager.start_scan(
                    acct, pid, project_name=payload.get("project_name") or ""
                )
            except AutoConflictError as e:
                return _err("MODE_CONFLICT", 409, str(e))
        return jsonify(run_id=run.run_id, scan_id=run.scan_id, phase=run.phase), 201

    @app.route("/api/auto/run/<run_id>")
    def get_auto_run(run_id):
        run = auto_manager.get(run_id)
        if not run:
            return _err("RUN_NOT_FOUND", 404)
        return jsonify(run.to_public_dict())

    @app.route("/api/auto/history")
    def auto_history():
        return jsonify(history=[r.to_public_dict() for r in auto_manager.history()])

    @app.route("/api/auto/run/<run_id>/cleanup", methods=["POST"])
    def auto_cleanup(run_id):
        payload = request.get_json(silent=True) or {}
        resources = payload.get("selected_resources")
        if not isinstance(resources, list) or not resources or not all(isinstance(r, str) and r.strip() for r in resources):
            return _err("INVALID_PARAM", 400, "selected_resources 必须是非空字符串数组")
        resources = [r.strip() for r in resources]
        invalid = set(resources) - VALID_RESOURCE_NAMES
        if invalid:
            return _err("INVALID_PARAM", 400, f"未知资源类型: {sorted(invalid)}")
        cm = payload.get("cleanup_mode")
        if cm is not None and cm not in CLEANUP_MODES:
            return _err("INVALID_PARAM", 400, "cleanup_mode 必须是 parallel、zone_parallel 或 serial")
        tf_err = _validate_time_filter(payload.get("time_filter"))
        if tf_err:
            return _err("INVALID_PARAM", 400, tf_err)
        if not auto_manager.get(run_id):
            return _err("RUN_NOT_FOUND", 404)
        if mode_lock.manual_busy():
            return _err("MODE_CONFLICT", 409, "手动清理进行中，请等待完成或取消")
        with mode_submit_lock:
            # 锁内复查 + 提交：与手动提交串行化，消除 TOCTOU 窗口
            if mode_lock.manual_busy():
                return _err("MODE_CONFLICT", 409, "手动清理进行中，请等待完成或取消")
            try:
                task_id = auto_manager.start_cleanup(
                    run_id,
                    resources,
                    cleanup_mode=cm or "parallel",
                    time_filter=payload.get("time_filter"),
                )
            except (AutoStateError, AutoScopeError) as e:
                return _err("INVALID_STATE", 400, str(e))
        return jsonify(task_id=task_id)

    @app.route("/api/auto/run/<run_id>/cancel", methods=["POST"])
    def auto_cancel(run_id):
        if not auto_manager.cancel(run_id):
            return _err("RUN_NOT_FOUND", 404)
        return jsonify(ok=True)

    @app.route("/api/scan/<scan_id>")
    def get_scan(scan_id):
        s = scan_manager.get(scan_id)
        if not s:
            return _err("SCAN_NOT_FOUND", 404)
        return jsonify(s.to_public_dict())

    @app.route("/api/scan/<scan_id>/stream")
    def stream_scan(scan_id):
        s = scan_manager.get(scan_id)
        if not s:
            return _err("SCAN_NOT_FOUND", 404)
        resp = Response(stream_scan_events(s), mimetype="text/event-stream")
        resp.headers["Cache-Control"] = "no-cache"
        resp.headers["X-Accel-Buffering"] = "no"
        return resp

    @app.route("/api/scan/<scan_id>/cancel", methods=["POST"])
    def cancel_scan(scan_id):
        if not scan_manager.cancel(scan_id):
            return _err("SCAN_NOT_FOUND", 404)
        return jsonify(ok=True)

    return app, manager


def _load_config() -> dict:
    cfg_path = os.path.join(os.path.dirname(__file__), "config.json")
    if not os.path.exists(cfg_path):
        return {"host": "127.0.0.1", "port": 5000}
    import json
    with open(cfg_path, "r", encoding="utf-8") as f:
        return json.load(f)


if __name__ == "__main__":
    cfg = _load_config()
    app, _ = create_app(testing=False)
    host = cfg.get("host", "127.0.0.1")
    port = int(cfg.get("port", 5000))
    print(f"UCloud Cleaner 已启动")
    print(f"访问地址: http://{host}:{port}")
    print(f"按 Ctrl+C 退出")
    app.run(host=host, port=port, threaded=True, use_reloader=False)
