# -*- coding: utf-8 -*-
"""Web JSON API（/api/*）：供 CLI 远程客户端与 AI agent 驱动平台。

复用 Service 业务层与 JobManager（执行在平台进程后台跑）。服务端渲染页面与 API 并存。
本地工具，暂不含鉴权（绑定 127.0.0.1）；对外暴露需另加认证。
"""
import os

from flask import Blueprint, current_app, jsonify, request
from flask_login import login_required

bp = Blueprint("api", __name__, url_prefix="/api")


def _svc():
    return current_app.extensions["svc"]


def _jobs():
    return current_app.extensions["jobs"]


def _err(msg, code=400):
    return jsonify({"error": msg}), code


def _body():
    return request.get_json(silent=True) or {}


# ---------------- skills ----------------
@bp.route("/skills", methods=["GET"])
@login_required
def skills_list():
    return jsonify({"skills": _svc().list_skills()})


@bp.route("/skills/<int:skill_id>", methods=["GET"])
@login_required
def skill_get(skill_id):
    s = _svc().get_skill(skill_id)
    if not s:
        return _err("skill 不存在", 404)
    return jsonify({"skill": s, "cases": _svc().list_cases(skill_id),
                    "executions": _svc().list_executions(skill_id, limit=20)})


@bp.route("/skills/import", methods=["POST"])
@login_required
def skill_import():
    path = (_body().get("path") or "").strip()
    if not path or not os.path.exists(path):
        return _err("需提供有效的 skill 包路径 path")
    try:
        sids = _svc().import_package(path)  # 支持单技能与多技能包
    except Exception as e:
        return _err(f"导入失败：{e}")
    return jsonify({"skill_ids": sids, "count": len(sids),
                    "skill_id": sids[0] if len(sids) == 1 else None})


@bp.route("/skills/<int:skill_id>", methods=["DELETE"])
@login_required
def skill_delete(skill_id):
    _svc().delete_skill(skill_id)
    return jsonify({"ok": True})


@bp.route("/skills/<int:skill_id>/contract", methods=["POST"])
@login_required
def skill_contract(skill_id):
    contract = _body().get("contract")
    if not isinstance(contract, dict):
        return _err("需提供 contract 对象")
    _svc().update_contract(skill_id, contract)
    return jsonify({"ok": True})


# ---------------- cases ----------------
@bp.route("/skills/<int:skill_id>/cases", methods=["GET"])
@login_required
def cases_list(skill_id):
    return jsonify({"cases": _svc().list_cases(skill_id)})


@bp.delete("/skills/<int:skill_id>/cases")
@login_required
def cases_delete(skill_id):
    body = request.get_json(silent=True)
    ids = body.get("case_ids") if isinstance(body, dict) else None
    if (not isinstance(ids, list) or not ids
            or any(type(cid) is not int or not 0 < cid < 2**63 for cid in ids)
            or len(set(ids)) != len(ids)):
        return _err("请提供非空且不重复的用例 ID 列表")
    try:
        deleted = _svc().delete_cases(skill_id, ids)
    except ValueError as exc:
        return _err(str(exc), 409)
    return jsonify({"deleted": deleted})


@bp.route("/cases/<int:case_id>", methods=["GET"])
@login_required
def case_get(case_id):
    c = _svc().get_case(case_id)
    if not c:
        return _err("用例不存在", 404)
    return jsonify({"case": c})


@bp.route("/skills/<int:skill_id>/cases", methods=["POST"])
@login_required
def cases_upload(skill_id):
    body = _body()
    cases = body.get("cases")
    if isinstance(cases, dict):
        cases = [cases]
    if not isinstance(cases, list) or not cases:
        return _err("需提供 cases 数组")
    ids = _svc().upload_cases(skill_id, cases, origin=body.get("origin", "manual"))
    return jsonify({"ids": ids})


@bp.route("/cases/<int:case_id>", methods=["PUT"])
@login_required
def case_update(case_id):
    if not _svc().get_case(case_id):
        return _err("用例不存在", 404)
    fields = _body().get("fields") or {}
    _svc().update_case(case_id, fields)
    return jsonify({"ok": True})


@bp.route("/cases/<int:case_id>", methods=["DELETE"])
@login_required
def case_delete(case_id):
    _svc().delete_case(case_id)
    return jsonify({"ok": True})


# ---------------- executions ----------------
@bp.route("/executions", methods=["POST"])
@login_required
def exec_start():
    body = _body()
    if not isinstance(body, dict):
        return _err("需要 JSON 对象")
    skill_id = body.get("skill_id")
    if not skill_id:
        return _err("需提供 skill_id")
    case_keys = body.get("case_keys") or []
    case_filter = body.get("case_filter") or []
    if not case_keys and not case_filter:
        return _err("需至少指定 case_keys 或 case_filter")
    mode = body.get("mode", "execute")
    runner_kind = body.get("runner", "chat")
    allow_write = bool(body.get("allow_write"))
    if "retry_of" in body:
        source = body["retry_of"]
        if (type(source) is not int or not 0 < source < 2**63 or type(skill_id) is not int
                or case_filter or not isinstance(case_keys, list) or len(case_keys) != 1
                or not isinstance(case_keys[0], str) or not case_keys[0].strip()
                or mode not in ("execute", "dry-run", "mock")
                or body.get("runner") not in ("chat", "winnexo", "mock")
                or type(body.get("allow_write", False)) is not bool):
            return _err("请指定一条用例并确认重试方式")
        try:
            exec_id = _jobs().retry(source, skill_id, case_keys[0], mode, runner_kind, allow_write)
        except LookupError as exc:
            return _err(str(exc), 404)
        except ValueError as exc:
            return _err(str(exc), 409)
        return jsonify({"exec_id": exec_id})
    execute = mode != "dry-run"
    doctor = _svc().load_doctor()
    exec_id = _jobs().submit(skill_id, case_filter=case_filter, mode=mode, allow_write=allow_write,
                             execute=execute, runner_kind=runner_kind, doctor=doctor, case_keys=case_keys)
    return jsonify({"exec_id": exec_id})


@bp.route("/executions", methods=["GET"])
@login_required
def exec_list():
    skill_id = request.args.get("skill", type=int)
    return jsonify({"executions": _svc().list_executions(skill_id, limit=100)})


@bp.route("/executions/<int:exec_id>", methods=["GET"])
@login_required
def exec_get(exec_id):
    e = _svc().get_execution(exec_id)
    if not e:
        return _err("执行不存在", 404)
    e.pop("report_html", None)
    return jsonify({"execution": e, "running": _jobs().is_running(exec_id)})


@bp.post("/executions/<int:exec_id>/resume")
@login_required
def exec_resume(exec_id):
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or body.get("confirm") is not True:
        return _err("请确认继续执行")
    try:
        _jobs().resume(exec_id)
    except LookupError as exc:
        return _err(str(exc), 404)
    except ValueError as exc:
        return _err(str(exc), 409)
    return jsonify({"exec_id": exec_id}), 202


@bp.post("/executions/<int:exec_id>/run-case")
@login_required
def exec_run_case(exec_id):
    body = request.get_json(silent=True)
    if (not isinstance(body, dict) or set(body) != {"case_id"}
            or not isinstance(body["case_id"], str) or not body["case_id"].strip()):
        return _err("请指定一个 case_id")
    try:
        _jobs().run_case(exec_id, body["case_id"])
    except ValueError as exc:
        return _err(str(exc), 409)
    return jsonify({"exec_id": exec_id}), 202


@bp.post("/executions/<int:exec_id>/stop")
@login_required
def exec_stop(exec_id):
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _err("需要 JSON 请求")
    case_id = body.get("case_id")
    queued_only = body.get("queued_only") is True
    fields = {"case_id", "queued_only"} if queued_only else {"case_id"}
    if not (set(body) == {"all"} and body["all"] is True) and (
            not isinstance(case_id, str) or not case_id or set(body) != fields):
        return _err("请指定一个 case_id 或 all=true")
    if not _jobs().stop(exec_id, case_id, queued_only=queued_only):
        if queued_only:
            return _err("用例已离开排队状态，请刷新进度。", 409)
        return _err("执行或指定用例已结束，无法停止", 409)
    return jsonify({"stopping": True}), 202


@bp.route("/executions/<int:exec_id>/status", methods=["GET"])
@login_required
def exec_status(exec_id):
    e = _svc().get_execution(exec_id)
    if not e:
        return _err("执行不存在", 404)
    return jsonify({"status": e["status"], "running": _jobs().is_running(exec_id), "error": e.get("error")})


@bp.route("/executions/<int:exec_id>/log", methods=["GET"])
@login_required
def exec_log(exec_id):
    e = _svc().get_execution(exec_id)
    if not e:
        return _err("执行不存在", 404)
    return jsonify({"status": e["status"], "running": _jobs().is_running(exec_id),
                    "lines": _svc().store.get_log_lines(exec_id)})


@bp.route("/executions/<int:exec_id>/cases", methods=["GET"])
@login_required
def exec_cases(exec_id):
    data = _jobs().case_progress(exec_id)
    if data is None:
        return _err("执行不存在", 404)
    return jsonify(data)


@bp.route("/executions/<int:exec_id>/report", methods=["GET"])
@login_required
def exec_report(exec_id):
    html = _svc().get_report_html(exec_id)
    if not html:
        return _err("报告尚未生成", 404)
    return current_app.response_class(html, mimetype="text/html")


# ---------------- config / doctor ----------------
@bp.route("/config", methods=["GET"])
@login_required
def config_get():
    return jsonify({"config": _svc().get_winnexo_config()})


@bp.route("/config", methods=["POST"])
@login_required
def config_set():
    cfg = _body().get("config") or {}
    _svc().set_winnexo_config(cfg)
    return jsonify({"ok": True})


@bp.route("/config/test", methods=["POST"])
@login_required
def config_test():
    cfg = _body().get("config") or _svc().get_winnexo_config()
    return jsonify({"result": _svc().test_connection(cfg)})


# ---------------- git 化存储（仓库地址/token 运行态可配置） ----------------
@bp.route("/gitstore/config", methods=["GET"])
@login_required
def gitstore_config_get():
    return jsonify({"config": _svc().get_git_config()})


@bp.route("/gitstore/config", methods=["POST"])
@login_required
def gitstore_config_set():
    cfg = _body().get("config") or {}
    return jsonify({"config": _svc().set_git_config(cfg)})


@bp.route("/gitstore/status", methods=["GET"])
@login_required
def gitstore_status():
    return jsonify({"status": _svc().gitstore.sync_status()})


@bp.route("/gitstore/sync", methods=["POST"])
@login_required
def gitstore_sync():
    b = _body()
    return jsonify({"result": _svc().git_sync_now(
        kind=b.get("kind", "all"), skill_id=b.get("skill_id"), exec_id=b.get("exec_id"))})


@bp.route("/doctor", methods=["GET"])
@login_required
def doctor_get():
    data = _svc().load_doctor()
    return jsonify({"doctor": data})


@bp.route("/doctor/run", methods=["POST"])
@login_required
def doctor_run():
    return jsonify({"doctor": _svc().doctor()})
