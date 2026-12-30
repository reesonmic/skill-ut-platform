# -*- coding: utf-8 -*-
"""Web 端：Flask 服务端渲染（非前后端分离），与 CLI 共用 service 层。
PostgreSQL + 多用户认证版。
"""
import json
import os
import secrets

from flask import Flask, redirect, render_template, request, url_for, jsonify, abort, session
from flask_login import login_required

from skillut.core import Service, SKILLS_DIR
from skillut.core.jobs import JobManager
from skillut.core.case_output import read_reply
from skillut.core.service import RUNS_DIR
from skillut.models import db
from .auth import auth_bp, login_manager

HERE = os.path.dirname(os.path.abspath(__file__))


def create_app(service=None, *, database_uri=None):
    app = Flask(__name__, template_folder=os.path.join(HERE, "templates"))
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", secrets.token_hex(32) if database_uri else "dev-secret-key-change-me")
    app.config["SQLALCHEMY_DATABASE_URI"] = database_uri or os.environ.get(
        "DATABASE_URL", "postgresql://skillut:skillut@localhost:5432/skillut")
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

    db_uri = app.config["SQLALCHEMY_DATABASE_URI"]
    if db_uri.startswith("sqlite:///") and ":memory:" not in db_uri:
        db_dir = os.path.dirname(db_uri[len("sqlite:///"):])
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)

    db.init_app(app)
    login_manager.init_app(app)

    app.register_blueprint(auth_bp)
    from .api import bp as api_bp
    app.register_blueprint(api_bp)
    app.config["EXECUTION_STOP_ENABLED"] = "api.exec_stop" in app.view_functions

    with app.app_context():
        db.create_all()
        svc = service or Service(db)
        jobs = JobManager(svc, app.app_context)
        app.extensions["svc"] = svc
        app.extensions["jobs"] = jobs
        jobs.set_retry_limit(svc.store.get_setting("retry_limit", jobs.retry_limit))
        # 启动读路径：若启用 Git 化存储，先拉取产物仓库并物化到本地 DB（缓存重建）；未启用/失败均降级
        try:
            app.extensions["git_startup"] = svc.git_sync_startup()
        except Exception as e:
            app.extensions["git_startup"] = {"status": "error", "error": str(e)}

    _STATUS_LABEL = {"paused": "已暂停", "stopped": "已停止", "done": "完成", "blocked": "阻塞", "error": "错误", "failed": "失败",
                     "running": "运行中", "pending": "等待"}
    _STATUS_CLASS = {"paused": "t-block", "stopped": "t-skip", "done": "t-pass", "blocked": "t-block", "error": "t-fail", "failed": "t-fail",
                     "running": "t-run", "pending": "t-skip"}
    app.jinja_env.filters["status_label"] = lambda s: _STATUS_LABEL.get(s, s)
    app.jinja_env.filters["status_class"] = lambda s: _STATUS_CLASS.get(s, "t-run")

    _NAV_GROUP = {
        "dashboard": "dashboard",
        "skills": "skills", "skill_detail": "skills", "case_detail": "skills", "case_edit": "skills",
        "run_page": "run", "run_submit": "run",
        "executions": "executions", "execution_detail": "executions", "execution_report": "executions",
        "execution_case_detail": "executions",
        "config": "config", "config_test": "config",
        "doctor": "doctor", "doctor_run": "doctor",
    }

    @app.context_processor
    def inject_nav():
        return {"nav_active": _NAV_GROUP.get(request.endpoint or "", ""),
                "retry_limit": jobs.retry_limit}

    def S():
        return app.extensions["svc"]

    # ---------------- 仪表盘 ----------------
    @app.route("/")
    @login_required
    def dashboard():
        skills = S().list_skills()
        execs = S().list_executions(limit=15)
        smap = {s["id"]: s for s in skills}
        for e in execs:
            e["skill_name"] = smap.get(e["skill_id"], {}).get("name", e["skill_id"])
        return render_template("dashboard.html", skills=skills, execs=execs)

    # ---------------- 技能 ----------------
    @app.route("/skills")
    @login_required
    def skills():
        return render_template("skills.html", skills=S().list_skills(),
                               imported=request.args.get("imported", type=int))

    @app.route("/skills/upload", methods=["POST"])
    @login_required
    def skills_upload():
        path = request.form.get("path", "").strip()
        f = request.files.get("file")
        if f and f.filename:
            dest = os.path.join(SKILLS_DIR, f.filename)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            f.save(dest)
            path = dest
        if not path or not os.path.exists(path):
            abort(400, "需提供有效的 skill 包路径或上传文件")
        try:
            sids = S().import_package(path)
        except Exception as e:
            abort(400, f"导入失败：{e}")
        if len(sids) == 1:
            return redirect(url_for("skill_detail", skill_id=sids[0]))
        return redirect(url_for("skills", imported=len(sids)))

    @app.route("/skills/<int:skill_id>")
    @login_required
    def skill_detail(skill_id):
        skill = S().get_skill(skill_id)
        if not skill:
            abort(404)
        cases = S().list_cases(skill_id)
        execs = S().list_executions(skill_id, limit=20)
        return render_template("skill_detail.html", skill=skill, cases=cases, execs=execs,
                               contract=json.dumps(skill["contract"], ensure_ascii=False, indent=2))

    @app.route("/skills/<int:skill_id>/delete", methods=["POST"])
    @login_required
    def skill_delete(skill_id):
        S().delete_skill(skill_id)
        return redirect(url_for("skills"))

    @app.route("/skills/<int:skill_id>/contract", methods=["POST"])
    @login_required
    def skill_contract(skill_id):
        try:
            contract = json.loads(request.form.get("contract", "{}"))
            S().update_contract(skill_id, contract)
        except Exception as e:
            abort(400, f"契约 JSON 无效: {e}")
        return redirect(url_for("skill_detail", skill_id=skill_id))

    # ---------------- 用例 ----------------
    @app.route("/skills/<int:skill_id>/cases/upload", methods=["POST"])
    @login_required
    def cases_upload(skill_id):
        origin = request.form.get("origin", "excel")
        cases = []
        f = request.files.get("file")
        text = request.form.get("json_text", "").strip()
        if f and f.filename:
            data = f.read()
            if f.filename.lower().endswith(".xlsx"):
                cases = _parse_excel(data)
            else:
                cases = json.loads(data.decode("utf-8"))
        elif text:
            cases = json.loads(text)
        if isinstance(cases, dict):
            cases = cases.get("cases", [cases])
        S().upload_cases(skill_id, cases, origin=origin)
        return redirect(url_for("skill_detail", skill_id=skill_id))

    @app.route("/cases/<int:case_id>")
    @login_required
    def case_detail(case_id):
        case = S().get_case(case_id)
        if not case:
            abort(404)
        skill = S().get_skill(case["skill_id"])
        return render_template("case_detail.html", case=case, skill=skill,
                               payload=json.dumps(case.get("payload"), ensure_ascii=False, indent=2) if case.get("payload") else "",
                               scenario=json.dumps(case.get("scenario"), ensure_ascii=False, indent=2) if case.get("scenario") else "",
                               expected=json.dumps(case.get("expected"), ensure_ascii=False, indent=2) if case.get("expected") else "")

    @app.route("/cases/<int:case_id>/edit", methods=["GET", "POST"])
    @login_required
    def case_edit(case_id):
        case = S().get_case(case_id)
        if not case:
            abort(404)
        if request.method == "POST":
            fields = {"name": request.form.get("name"), "level": request.form.get("level"),
                      "assertion": request.form.get("assertion")}
            for k in ("payload", "scenario", "expected"):
                v = request.form.get(k, "").strip()
                if v:
                    try:
                        fields[k] = json.loads(v)
                    except Exception:
                        abort(400, f"{k} JSON 无效")
            S().update_case(case_id, fields)
            return redirect(url_for("skill_detail", skill_id=case["skill_id"]))
        return render_template("case_edit.html", case=case, skill=S().get_skill(case["skill_id"]),
                               payload=json.dumps(case.get("payload"), ensure_ascii=False, indent=2) if case.get("payload") else "",
                               scenario=json.dumps(case.get("scenario"), ensure_ascii=False, indent=2) if case.get("scenario") else "",
                               expected=json.dumps(case.get("expected"), ensure_ascii=False, indent=2) if case.get("expected") else "")

    @app.route("/cases/<int:case_id>/delete", methods=["POST"])
    @login_required
    def case_delete(case_id):
        case = S().get_case(case_id)
        sid = case["skill_id"] if case else None
        S().delete_case(case_id)
        return redirect(url_for("skill_detail", skill_id=sid))

    # ---------------- 执行 ----------------
    @app.route("/run", methods=["GET"])
    @login_required
    def run_page():
        skills = S().list_skills()
        preselect = request.args.get("skill", type=int)
        cases = S().list_cases(preselect) if preselect else []
        return render_template("run.html", skills=skills, preselect=preselect, cases=cases)

    @app.route("/run", methods=["POST"])
    @login_required
    def run_submit():
        skill_id = request.form.get("skill_id", type=int)
        if not skill_id:
            abort(400, "请选择技能")
        case_keys = request.form.getlist("case_keys")
        case_filter = request.form.getlist("case_filter")
        if not case_keys and not case_filter:
            abort(400, "请至少勾选一个用例")
        mode = request.form.get("mode", "execute")
        runner_kind = request.form.get("runner", "chat")
        allow_write = request.form.get("allow_write") == "on"
        execute = mode != "dry-run"
        doctor = S().load_doctor()
        exec_id = jobs.submit(skill_id, case_filter=case_filter, mode=mode, allow_write=allow_write,
                              execute=execute, runner_kind=runner_kind, doctor=doctor, case_keys=case_keys)
        return redirect(url_for("execution_detail", exec_id=exec_id))

    @app.route("/skills/<int:skill_id>/run", methods=["POST"])
    @login_required
    def run(skill_id):
        case_keys = request.form.getlist("case_keys")
        case_filter = request.form.getlist("case_filter")
        if not case_keys and not case_filter:
            abort(400, "请至少勾选一个用例")
        mode = request.form.get("mode", "execute")
        runner_kind = request.form.get("runner", "chat")
        allow_write = request.form.get("allow_write") == "on"
        execute = mode != "dry-run"
        doctor = S().load_doctor()
        exec_id = jobs.submit(skill_id, case_filter=case_filter, mode=mode, allow_write=allow_write,
                              execute=execute, runner_kind=runner_kind, doctor=doctor, case_keys=case_keys)
        return redirect(url_for("execution_detail", exec_id=exec_id))

    @app.route("/executions")
    @login_required
    def executions():
        skill_id = request.args.get("skill", type=int)
        if "delete_token" not in session:
            session["delete_token"] = secrets.token_urlsafe(32)
        execs = S().list_executions(skill_id, limit=100)
        smap = {s["id"]: s for s in S().list_skills()}
        for e in execs:
            e["skill_name"] = smap.get(e["skill_id"], {}).get("name", e["skill_id"])
            e["busy"] = e["status"] in ("pending", "running", "queued") or jobs.is_running(e["id"])
        skill = S().get_skill(skill_id) if skill_id else None
        return render_template("executions.html", execs=execs, skill=skill, skill_id=skill_id)

    @app.post("/executions/<int:exec_id>/delete")
    @login_required
    def execution_delete(exec_id):
        token = session.get("delete_token")
        if not token or not secrets.compare_digest(token.encode(), request.form.get("token", "").encode()):
            abort(403, "请刷新执行记录页后重试")
        try:
            jobs.delete_execution(exec_id)
        except LookupError:
            abort(404, "执行记录不存在")
        except ValueError as exc:
            abort(409, str(exc))
        except OSError:
            abort(500, "记录已删除，但本地回复文件清理失败，请检查文件权限。")
        return redirect(url_for("executions", skill=request.args.get("skill", type=int)), code=303)

    @app.route("/executions/<int:exec_id>")
    @login_required
    def execution_detail(exec_id):
        e = S().get_execution(exec_id)
        if not e:
            abort(404)
        skill = S().get_skill(e["skill_id"])
        running = jobs.is_running(exec_id)
        resume = resume_error = None
        if not running:
            try:
                resume = S().resume_plan(e)
            except ValueError as exc:
                resume_error = str(exc)
        review_keys = S().review_cases(e, skill) if not running else []
        if review_keys and "review_token" not in session:
            session["review_token"] = secrets.token_urlsafe(32)
        review_json = json.dumps(skill["contract"], ensure_ascii=False, indent=2) if review_keys else None
        return render_template("execution_detail.html", e=e, skill=skill, review_keys=review_keys,
                               review_json=review_json, retry_runner=S().retry_runner(e), retry_in_place=True,
                               running=running, resume=resume, resume_error=resume_error, manual_execution=True)

    @app.post("/executions/<int:exec_id>/review-run")
    @login_required
    def review_run(exec_id):
        token = session.get("review_token")
        if not token or not secrets.compare_digest(token, request.form.get("token", "")):
            abort(403, "请刷新页面后重新确认")
        e = S().get_execution(exec_id)
        if not e:
            abort(404)
        skill = S().get_skill(e["skill_id"])
        keys = S().review_cases(e, skill)
        if not keys or jobs.is_running(exec_id):
            abort(409, "执行状态、契约或用例已变化，请返回技能详情核对")
        basis = request.form.get("basis", "").strip()
        if not basis or any(request.form.get(k) != "on" for k in ("reviewed", "allow_write")):
            abort(400, "请填写预算依据、确认契约评审并授权本次写入")
        doctor = S().load_doctor()
        try:
            S().review_for_run(skill, basis)
        except ValueError as exc:
            abort(400, str(exc))
        new_id = jobs.submit(skill["id"], case_keys=keys, mode="execute", execute=True,
                             runner_kind="chat", allow_write=True, doctor=doctor)
        return redirect(url_for("execution_detail", exec_id=new_id), code=303)

    @app.route("/executions/<int:exec_id>/status")
    @login_required
    def execution_status(exec_id):
        e = S().get_execution(exec_id)
        if not e:
            abort(404)
        return jsonify({"status": e["status"], "running": jobs.is_running(exec_id),
                        "error": e.get("error")})

    @app.route("/executions/<int:exec_id>/log")
    @login_required
    def execution_log(exec_id):
        e = S().get_execution(exec_id)
        if not e:
            abort(404)
        return jsonify({"status": e["status"], "running": jobs.is_running(exec_id),
                        "lines": S().store.get_log_lines(exec_id)})

    @app.route("/executions/<int:exec_id>/cases")
    @login_required
    def execution_cases(exec_id):
        data = jobs.case_progress(exec_id)
        if data is None:
            abort(404)
        return jsonify(data)

    @app.route("/executions/<int:exec_id>/case")
    @login_required
    def execution_case_detail(exec_id):
        e = S().get_execution(exec_id)
        if not e:
            abort(404)
        key = request.args.get("key", "")
        result = next((c for c in (e.get("results") or []) if c["case_id"] == key), None)
        skill = S().get_skill(e["skill_id"])
        case_def = next((c for c in S().list_cases(e["skill_id"]) if c["case_key"] == key), None)
        dump = lambda v: json.dumps(v, ensure_ascii=False, indent=2) if v else ""
        payload = (case_def or {}).get("payload") or (result or {}).get("payload_preview")
        chat_urls = [S()._chat_url(r) for r in (result or {}).get("runIds", []) if r]
        reply, full_reply = read_reply(RUNS_DIR, exec_id, result)
        return render_template("execution_case_detail.html", e=e, skill=skill, key=key,
                               reply=reply, full_reply=full_reply,
                               result=result, case_def=case_def, chat_urls=chat_urls,
                               payload_json=dump(payload),
                               expected_json=dump((case_def or {}).get("expected")),
                               scenario_json=dump((case_def or {}).get("scenario")))

    @app.route("/executions/<int:exec_id>/report")
    @login_required
    def execution_report(exec_id):
        html = S().get_report_html(exec_id)
        if not html:
            abort(404, "报告尚未生成")
        if request.args.get("download") == "1":
            response = app.response_class(html, mimetype="text/html")
            response.headers.set("Content-Disposition", "attachment", filename=f"skill-report-{exec_id}.html")
            return response
        button = render_template("_report_download.html", exec_id=exec_id)
        return html.replace("<h1>", button + "<h1>", 1)

    # ---------------- WinNexO 环境配置 ----------------
    @app.route("/config", methods=["GET", "POST"])
    @login_required
    def config():
        if request.method == "POST":
            cfg = {k: request.form.get(k, "").strip() for k in
                   ("binary", "server_domain", "user_token", "tenant_id", "employee")}
            S().set_winnexo_config(cfg)
            return redirect(url_for("config"))
        cfg = S().get_winnexo_config()
        return render_template("config.html", cfg=cfg, test=None,
                               git=S().get_git_config(), git_msg=None)

    @app.post("/config/retries")
    @login_required
    def config_retries():
        limit = request.form.get("retry_limit", type=int)
        if not limit or limit < 1:
            abort(400, "用例并发数必须是正整数")
        S().store.set_setting("retry_limit", limit)
        jobs.set_retry_limit(limit)
        return redirect(url_for("config", _anchor="retries"), code=303)

    @app.route("/config/test", methods=["POST"])
    @login_required
    def config_test():
        cfg = {k: request.form.get(k, "").strip() for k in
               ("binary", "server_domain", "user_token", "tenant_id", "employee")}
        S().set_winnexo_config(cfg)
        result = S().test_connection(cfg)
        return render_template("config.html", cfg=cfg, test=result,
                               git=S().get_git_config(), git_msg=None)

    @app.route("/config/git", methods=["POST"])
    @login_required
    def config_git():
        form = request.form
        cfg = {
            "enabled": form.get("enabled") == "on",
            "repo_url": form.get("repo_url", "").strip(),
            "branch": form.get("branch", "").strip() or "main",
        }
        token = form.get("token", "").strip()
        if token:
            cfg["token"] = token
            cfg["username"] = form.get("username", "").strip() or "oauth2"
        S().set_git_config(cfg)
        return redirect(url_for("config"))

    @app.route("/config/git/sync", methods=["POST"])
    @login_required
    def config_git_sync():
        kind = request.form.get("kind", "all")
        result = S().git_sync_now(kind=kind)
        cfg = S().get_winnexo_config()
        msg = {"all": "全量同步", "pull": "拉取物化", "push": "推送"}.get(kind, kind)
        status = result.get("status")
        text = f"Git {msg}：{status}" + (f" — {result.get('error')}" if result.get("error") else "")
        return render_template("config.html", cfg=cfg, test=None,
                               git=S().get_git_config(), git_msg=text)

    # ---------------- doctor ----------------
    @app.route("/doctor")
    @login_required
    def doctor():
        data = S().load_doctor()
        return render_template("doctor.html", data=data)

    @app.route("/doctor/run", methods=["POST"])
    @login_required
    def doctor_run():
        S().doctor()
        return redirect(url_for("doctor"))

    return app


def _parse_excel(data):
    import io
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []
    headers = [str(h).strip() if h else f"col{i}" for i, h in enumerate(rows[0])]
    cases = []
    for row in rows[1:]:
        if not any(row):
            continue
        rec = {headers[i]: row[i] for i in range(len(headers)) if i < len(row)}
        case = {"case_id": rec.get("case_id") or rec.get("用例") or f"UPLOAD#{len(cases)}",
                "template": rec.get("template") or rec.get("模板") or "C-13",
                "name": rec.get("name") or rec.get("名称") or "导入用例",
                "level": rec.get("level") or rec.get("必选") or "必",
                "assertion": rec.get("assertion") or rec.get("断言") or ""}
        for k in ("payload", "scenario", "expected"):
            v = rec.get(k)
            if isinstance(v, str) and v.strip():
                try:
                    case[k] = json.loads(v)
                except Exception:
                    pass
            elif isinstance(v, dict):
                case[k] = v
        cases.append(case)
    return cases
