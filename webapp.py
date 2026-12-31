"""Local browser workspace for prompt configuration and release evaluation."""

import argparse
import json
import math
import os
from datetime import timedelta
from hmac import compare_digest
from pathlib import Path
from secrets import token_hex

from flask import Flask, abort, flash, g, jsonify, redirect, render_template, request, session, url_for
from jsonschema.exceptions import SchemaError
from sqlalchemy.exc import SQLAlchemyError

from data_archive import export_archive, import_archive, load_archive
from evaluation import ready_for_live_model
from evaluation_jobs import EvaluationWorker
from read_api import api_path, read_api
from runtime import describe_release, placeholder_for, reject_constant, render_templates, sha256, unique_keys, validate_version
from storage import Store, review_cases
from task_config import DEFAULT_TASK, EVALUATION_ASSETS, TASK_FIELDS, suite_example, validate_suite
from team_access import LoginThrottle, PERMISSIONS, ROLES, TeamAccounts


FORM_FIELDS = ("version", "change", "system_prompt", "user_prompt", "model_name", "timeout", "parameters")
FORM_LIMIT = 2 * 1024 * 1024
ARCHIVE_LIMIT = 32 * 1024 * 1024
TASK_ENDPOINTS = {
    "index", "version_view", "draft_view", "migration_view", "evaluate_view", "runs_view", "run_view", "review_view",
    "report_download", "compare_view", "publish_view", "history_view", "publication_view", "rollback_view",
    "jobs_view", "job_view", "retry_job_view", "export_task_view", "review_queue_view",
}
ENDPOINT_PERMISSIONS = {
    **dict.fromkeys(("tasks_view", "index", "version_view", "runs_view", "run_view", "report_download",
                     "jobs_view", "job_view", "compare_view", "history_view", "publication_view"), "read"),
    **dict.fromkeys(("create_task_view", "draft_view", "migration_view", "evaluate_view", "retry_job_view"), "edit"),
    **dict.fromkeys(("review_queue_view", "review_view"), "review"),
    **dict.fromkeys(("publish_view", "rollback_view"), "release"),
    **dict.fromkeys(("export_task_view", "import_task_view", "accounts_view", "account_state_view", "audit_view"), "manage"),
}
TEAM_ONLY = {"accounts_view", "account_state_view", "audit_view"}
AUDIT_LABELS = {"task_created": "新建任务", "task_imported": "导入任务", "draft_saved": "保存草稿", "version_frozen": "冻结版本",
                "evaluation_queued": "提交评测", "evaluation_saved": "保存评测", "review_submitted": "提交评分", "version_published": "启用版本",
                "version_rolled_back": "回滚版本", "account_created": "创建账号", "account_status_changed": "修改账号状态"}
JOB_LABELS = {"queued": "待执行", "running": "评测中", "succeeded": "已完成", "failed": "失败"}
METRICS = {"accuracy": "准确率", "format_compliance": "格式合规率", "human_mean": "人工均分"}
REASONS = {
    **{f"{key}_below_minimum": f"{label}低于门槛" for key, label in METRICS.items()},
    **{f"{key}_below_baseline": f"{label}低于基线" for key, label in METRICS.items()},
    "critical_regression": "出现关键用例回归",
    "critical_failure": "有关键用例失败",
    "critical_human_score_below_minimum": "人工关键样本未达到单条最低分",
}


def draft_fields(settings):
    model = settings["model"]
    return {
        **settings, "model_name": model["name"], "timeout": model["timeout_seconds"],
        "parameters": json.dumps(model["parameters"], ensure_ascii=False, indent=2),
    }


def draft_from_form(form, adapter, require_adapter):
    name = form["model_name"].strip()
    if not name and require_adapter:
        raise ValueError("请填写模型名称。")
    try:
        timeout = float(form["timeout"])
        parameters = json.loads(form["parameters"], object_pairs_hook=unique_keys, parse_constant=reject_constant)
    except ValueError as error:
        raise ValueError(f"请检查超时秒数和模型参数 JSON：{error}") from None
    if not math.isfinite(timeout) or timeout <= 0 or not isinstance(parameters, dict):
        raise ValueError("超时秒数必须为正数，模型参数必须是 JSON 对象。")
    # Ensure nested values can also be stored as portable JSON.
    json.dumps(parameters, allow_nan=False)
    model = {"name": name, "timeout_seconds": timeout, "parameters": parameters}
    if name and name != "offline-demo":
        if adapter is None and require_adapter:
            raise ValueError("冻结实际模型版本前，请通过 PROMPT_ADAPTER 配置本地适配器脚本。")
        if adapter is not None:
            model["adapter_sha256"] = sha256(adapter)
    return {
        "version": form["version"].strip(), "change": form["change"].strip(), "model": model,
        "system_prompt": form["system_prompt"], "user_prompt": form["user_prompt"],
    }


def run_status(entry):
    if entry["scored"]:
        return "已评分"
    review_count = len(entry["reviews"]) if "reviews" in entry else entry["revision"]
    return ("待首次评分", "待第二次评分", "待第三人裁决")[review_count]


def review_sheet(form, run_id, cases, rubric):
    scores = {}
    for row, case in enumerate(cases):
        scores[case["id"]] = {}
        for column, dimension in enumerate(rubric["dimensions"]):
            value = form.get(f"score-{row}-{column}")
            if value not in ("0", "1", "2"):
                raise ValueError("请为每个维度选择分数，再提交。")
            scores[case["id"]][dimension] = int(value)
    return {"packet_id": run_id, "reviewer": form.get("reviewer", "").strip(), "scores": scores}


def check_version_path(version):
    try:
        validate_version(version)
    except ValueError:
        raise LookupError("找不到版本。") from None


def uploaded_suite(upload):
    if upload is None or not upload.filename:
        raise ValueError("请选择要导入的 JSONL 文件。")
    try:
        return upload.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("请将评测集文件保存为 UTF-8 编码后重新导入。") from None


def create_app(database=None, adapter=None, allow_demo=False):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=token_hex(32), TRUSTED_HOSTS=["127.0.0.1", "localhost", "[::1]"],
        SESSION_COOKIE_SAMESITE="Strict", MAX_CONTENT_LENGTH=FORM_LIMIT, MAX_FORM_MEMORY_SIZE=FORM_LIMIT,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8), SESSION_REFRESH_EACH_REQUEST=False,
    )
    catalog = Store(database)
    catalog.initialize()
    app.extensions["prompt_store"] = catalog
    team = TeamAccounts(catalog)
    throttle = LoginThrottle()
    app.extensions["team_accounts"] = team
    adapter = Path(adapter).resolve(strict=True) if adapter else None
    if adapter is not None and not adapter.is_file():
        raise ValueError("PROMPT_ADAPTER 必须指向本地 Python 脚本文件。")
    worker = EvaluationWorker(catalog, adapter)
    app.extensions["evaluation_worker"] = worker
    app.register_blueprint(read_api)

    @app.before_request
    def protect_forms():
        if request.endpoint == "static" or api_path(request.path):
            return
        g.team_enabled = team.enabled()
        g.account = None
        if g.team_enabled and request.endpoint != "login_view":
            g.account = team.session_account(session.get("username"), session.get("account_revision"))
            if g.account is None:
                return redirect(url_for("login_view"), code=303)
            permission = ENDPOINT_PERMISSIONS.get(request.endpoint)
            if request.endpoint not in {None, "logout_view"} and permission not in PERMISSIONS[g.account["role"]]:
                abort(403)
        elif not g.team_enabled and request.endpoint in TEAM_ONLY:
            abort(403)
        if request.endpoint == "import_task_view":
            request.max_content_length = ARCHIVE_LIMIT
        if request.method == "POST":
            token = session.get("csrf", "")
            submitted = request.form.get("csrf", "").encode("utf-8")
            if not token or not compare_digest(token.encode("ascii"), submitted):
                abort(400, "页面会话已过期，请刷新后重试。")
        if request.endpoint in TASK_ENDPOINTS:
            task_id = request.args.get("task", DEFAULT_TASK["id"])
            g.store = catalog.for_task(task_id, actor=g.account["username"] if g.account else None)

    @app.url_defaults
    def task_links(endpoint, values):
        store = g.get("store")
        if endpoint in TASK_ENDPOINTS and store is not None and store.task_id != DEFAULT_TASK["id"]:
            values.setdefault("task", store.task_id)

    @app.context_processor
    def page_helpers():
        if "csrf" not in session:
            session["csrf"] = token_hex(32)
        database_label = {"sqlite": "SQLite", "mysql": "MySQL", "postgresql": "PostgreSQL"}[catalog.engine.name]
        store = g.get("store")
        def can(permission):
            account = g.get("account")
            return not g.get("team_enabled") or (account is not None and permission in PERMISSIONS[account["role"]])

        return {"csrf": session["csrf"], "database_label": database_label, "run_status": run_status, "metrics": METRICS,
                "job_labels": JOB_LABELS,
                "team_enabled": g.get("team_enabled"), "account": g.get("account"), "can": can, "roles": ROLES,
                "task": store.task if store is not None else None}

    @app.template_filter("pretty_json")
    def pretty_json(value):
        return json.dumps(value, ensure_ascii=False, indent=2)

    @app.template_filter("metric_value")
    def metric_value(value, name):
        if value is None:
            return "—"
        return f"{value:.2f}" if name == "human_mean" else f"{value:.1%}"

    @app.errorhandler(LookupError)
    def missing(error):
        return render_template("error.html", title="未找到记录", message=str(error)), 404

    @app.errorhandler(SQLAlchemyError)
    def database_error(error):
        app.logger.error("Database operation failed: %s", type(error).__name__)
        return render_template("error.html", title="数据库暂不可用", message="请检查数据库连接后重试。"), 503

    @app.errorhandler(400)
    def invalid_request(error):
        return render_template("error.html", title="无法提交", message=error.description), 400

    @app.errorhandler(413)
    def form_too_large(error):
        message = ("请使用 CLI 导入超过 32 MiB 的任务归档。" if request.endpoint == "import_task_view"
                   else "请将单次表单内容控制在 2 MiB 以内。")
        return render_template("error.html", title="提交内容过大", message=message), 413

    @app.errorhandler(403)
    def forbidden(error):
        return render_template("error.html", title="权限不足", message="此操作需要相应的账号权限。"), 403

    @app.route("/login", methods=["GET", "POST"])
    def login_view():
        if not g.team_enabled:
            return redirect(url_for("index"), code=303)
        username, error = "", None
        if request.method == "POST":
            username = request.form.get("username", "")
            password = request.form.get("password", "")
            if not throttle.allow(username, request.remote_addr):
                return render_template("login.html", username=username[:48], error="登录尝试过多，请稍后重试。"), 429
            account = team.authenticate(username, password)
            if account is not None:
                session.clear()
                session.permanent = True
                session.update(username=account["username"], account_revision=account["session_revision"])
                endpoint = "review_queue_view" if account["role"] == "reviewer" else "index"
                return redirect(url_for(endpoint), code=303)
            error = "无法登录，请核对账号和密码。"
        return render_template("login.html", username=username[:48], error=error), 401 if error else 200

    @app.post("/logout")
    def logout_view():
        session.clear()
        return redirect(url_for("login_view"), code=303)

    @app.route("/admin/accounts", methods=["GET", "POST"])
    def accounts_view():
        username, role, error = "", "editor", None
        if request.method == "POST":
            username = request.form.get("username", "")
            role = request.form.get("role", "")
            try:
                team.create(username, request.form.get("password", ""), role, actor=g.account["username"])
            except ValueError as exc:
                error = str(exc)
            else:
                flash("账号已创建。", "success")
                return redirect(url_for("accounts_view"), code=303)
        return render_template("accounts.html", users=team.list_users(), username=username, selected_role=role, error=error), 422 if error else 200

    @app.post("/admin/accounts/<username>/status")
    def account_state_view(username):
        status = request.form.get("active")
        if status not in {"true", "false"}:
            abort(400)
        try:
            team.set_active(username, status == "true", g.account["username"])
        except ValueError as exc:
            flash(str(exc), "error")
        else:
            flash("账号状态已更新。", "success")
        return redirect(url_for("accounts_view"), code=303)

    @app.get("/admin/audit")
    def audit_view():
        events, pagination = team.audit_page(request.args.get("page", 1, type=int))
        return render_template("audit.html", events=events, pagination=pagination, audit_labels=AUDIT_LABELS)

    @app.get("/tasks")
    def tasks_view():
        return render_template("tasks.html", tasks=catalog.list_tasks())

    @app.get("/tasks/export")
    def export_task_view():
        archive = export_archive(g.store, g.store.task_id)
        response = jsonify(archive)
        response.headers["Content-Disposition"] = f'attachment; filename="{g.store.task_id}-archive.json"'
        return response

    @app.route("/tasks/import", methods=["GET", "POST"])
    def import_task_view():
        error = None
        if request.method == "POST":
            try:
                upload = request.files.get("archive")
                if upload is None or not upload.filename:
                    raise ValueError("请选择任务归档 JSON 文件。")
                task_id, = import_archive(catalog, load_archive(upload.read()), "task", actor=g.account["username"] if g.account else None)
            except ValueError as exc:
                error = str(exc)
            else:
                flash("任务已导入。", "success")
                return redirect(url_for("index", task=task_id), code=303)
        return render_template("import_task.html", error=error), 422 if error else 200

    @app.route("/tasks/new", methods=["GET", "POST"])
    def create_task_view():
        values, error = {}, None
        if request.method == "POST":
            values = {field: request.form.get(field, "").strip() for field in TASK_FIELDS}
            try:
                catalog.create_task(values, actor=g.account["username"] if g.account else None)
            except ValueError as exc:
                error = str(exc)
            else:
                flash("任务已创建，请配置首个版本。", "success")
                return redirect(url_for("draft_view", task=values["id"]), code=303)
        return render_template("new_task.html", values=values, error=error), 422 if error else 200

    @app.get("/")
    def index():
        active = g.store.active_version()
        _, revision = g.store.draft(active or "")
        return render_template("index.html", versions=g.store.list_versions(), active=active, has_draft=bool(revision))

    @app.get("/versions/<version>")
    def version_view(version):
        check_version_path(version)
        snapshot = g.store.snapshot(version)
        evaluations, pagination = g.store.run_page(request.args.get("page", 1, type=int), version)
        return render_template(
            "version.html", release=describe_release(snapshot), assets=snapshot["assets"],
            active=g.store.active_version(), evaluations=evaluations, pagination=pagination,
        )

    @app.route("/draft", defaults={"version": ""}, methods=["GET", "POST"])
    @app.route("/versions/<version>/draft", methods=["GET", "POST"])
    def draft_view(version, migration=False):
        if version:
            check_version_path(version)
        else:
            active = g.store.active_version()
            if active is not None:
                return redirect(url_for("draft_view", version=active), code=303)
        if migration and g.store.active_version() != version:
            flash("请从当前启用版本开始迁移。", "error")
            return redirect(url_for("version_view", version=version), code=303)
        settings, revision = g.store.draft(version, migration=migration)
        form = draft_fields(settings)
        preview, error, suite_feedback = None, None, None
        edit_suite = not version or migration
        suite_input = "ticket" if g.store.task_id == DEFAULT_TASK["id"] else "input"
        example = suite_example(suite_input) if edit_suite else None
        input_example = "扣款有疑问，同时无法收到验证码，请帮我处理。" if g.store.task_id == DEFAULT_TASK["id"] else ""
        input_variable = g.store.task["input_variable"]
        if request.method == "POST":
            edit_fields = FORM_FIELDS
            if edit_suite:
                edit_fields += EVALUATION_ASSETS
            if migration:
                edit_fields += ("baseline_version",)
            form = {field: request.form.get(field, "") for field in edit_fields}
            revision = request.form.get("revision", "")
            input_example = request.form.get("ticket", "")
            intent = request.form.get("intent", "")
            try:
                if intent == "preview":
                    preview = render_templates(form["system_prompt"], form["user_prompt"], input_example, input_variable)
                elif edit_suite and intent == "example_suite":
                    if form["suite"].strip():
                        suite_feedback = "可展开「查看样本示例」并复制所需字段。"
                    else:
                        form["suite"] = example
                        suite_feedback = "已填入示例，可按当前输出约束修改后校验。"
                elif edit_suite and intent in {"import_suite", "check_suite"}:
                    if intent == "import_suite":
                        form["suite"] = uploaded_suite(request.files.get("suite_file"))
                    cases = validate_suite(form["suite"], form["schema"], suite_input)
                    reviewed = sum(case["human_review"] for case in cases)
                    suite_feedback = f"评测集校验通过，共 {len(cases)} 条样本，其中 {reviewed} 条需要盲评。"
                elif intent in {"save", "freeze"}:
                    settings = draft_from_form(form, adapter, intent == "freeze")
                    if edit_suite:
                        settings.update({key: form[key] for key in EVALUATION_ASSETS})
                    if migration:
                        settings["baseline_version"] = form["baseline_version"].strip()
                    if intent == "save":
                        g.store.save_draft(version, revision, settings, migration=migration)
                        flash("草稿已保存。", "success")
                        endpoint = "migration_view" if migration else "draft_view"
                        return redirect(url_for(endpoint, version=version), code=303)
                    candidate = g.store.freeze(version, revision, settings, migration=migration)
                    message = (f"迁移基线 {settings['baseline_version']} 和候选 {candidate} 已冻结，请分别评测。"
                               if migration else f"候选版本 {candidate} 已冻结，可以开始评测。")
                    flash(message, "success")
                    return redirect(url_for("version_view", version=candidate), code=303)
                else:
                    abort(400)
            except SchemaError as exc:
                error = f"输出约束不是有效的 JSON Schema：{exc.message}"
            except (OSError, ValueError) as exc:
                error = str(exc)
        return render_template(
            "draft.html", base=version, form=form, revision=revision, ticket=input_example,
            preview=preview, error=error, placeholder=placeholder_for(input_variable), migration=migration,
            suite_example=example, suite_feedback=suite_feedback,
        ), 422 if error else 200

    @app.route("/versions/<version>/migration", methods=["GET", "POST"])
    def migration_view(version):
        return draft_view(version, migration=True)

    @app.post("/versions/<version>/evaluate")
    def evaluate_view(version):
        check_version_path(version)
        try:
            job_id = worker.submit(g.store, version)
        except (OSError, ValueError) as exc:
            flash(str(exc), "error")
            return redirect(url_for("version_view", version=version), code=303)
        return redirect(url_for("job_view", job_id=job_id), code=303)

    @app.get("/runs")
    def runs_view():
        evaluations, pagination = g.store.run_page(request.args.get("page", 1, type=int))
        return render_template("runs.html", evaluations=evaluations, pagination=pagination)

    @app.get("/jobs")
    def jobs_view():
        entries, pagination = worker.queue.list_page(g.store, request.args.get("page", 1, type=int))
        return render_template("jobs.html", jobs=entries, pagination=pagination)

    @app.get("/jobs/<job_id>")
    def job_view(job_id):
        job = worker.queue.read(g.store.task_id, job_id)
        return render_template("job.html", job=job, adapter_available=job["backend_key"] in worker.backend_keys)

    @app.post("/jobs/<job_id>/retry")
    def retry_job_view(job_id):
        job = worker.queue.read(g.store.task_id, job_id)
        if job["status"] != "failed":
            flash("只有失败的评测可重试。", "error")
            return redirect(url_for("job_view", job_id=job_id), code=303)
        try:
            retry_id = worker.submit(g.store, job["version"], retry_of=job_id)
        except (OSError, ValueError) as exc:
            flash(str(exc), "error")
            return redirect(url_for("job_view", job_id=job_id), code=303)
        return redirect(url_for("job_view", job_id=retry_id), code=303)

    @app.get("/runs/<run_id>")
    def run_view(run_id):
        entry = g.store.run(run_id)
        return render_template("run.html", entry=entry, report=entry["scored"] or entry["report"])

    @app.get("/reviews")
    def review_queue_view():
        entries, pagination = g.store.pending_review_page(request.args.get("page", 1, type=int))
        return render_template("review_queue.html", entries=entries, pagination=pagination, task_choices=catalog.list_tasks())

    @app.route("/reviews/<run_id>", methods=["GET", "POST"])
    def review_view(run_id):
        entry = g.store.run(run_id)
        if entry["scored"] is not None:
            flash("这份评测已完成评分。", "info")
            if g.team_enabled:
                return redirect(url_for("review_queue_view"), code=303)
            return redirect(url_for("run_view", run_id=run_id), code=303)
        if g.account is not None and any(review["reviewer"].strip().casefold() == g.account["username"] for review in entry["reviews"]):
            flash("该账号已经提交过这次评测的评分。", "info")
            return redirect(url_for("review_queue_view"), code=303)
        required = review_cases(entry)
        cases = [case for case in entry["packet"]["cases"] if case["id"] in required]
        rubric = entry["packet"]["rubric"]
        posted, error = {}, None
        if request.method == "POST":
            if request.form.get("revision") != str(entry["revision"]):
                error = "评分状态已变化，请根据下方样本重新填写。"
            else:
                posted = request.form
                try:
                    g.store.submit_review(run_id, entry["revision"], review_sheet(posted, run_id, cases, rubric))
                except ValueError as exc:
                    error = str(exc)
                else:
                    flash("评分已保存。", "success")
                    return redirect(url_for("review_queue_view" if g.team_enabled else "runs_view"), code=303)
        return render_template(
            "review.html", entry=entry, cases=cases, rubric=rubric, posted=posted, error=error,
        ), 422 if error else 200

    @app.get("/runs/<run_id>/report.json")
    def report_download(run_id):
        entry = g.store.run(run_id)
        response = jsonify(entry["scored"] or entry["report"])
        response.headers["Content-Disposition"] = f'attachment; filename="run-{run_id}.json"'
        return response

    @app.get("/compare")
    def compare_view():
        active, active_revision = g.store.active_state()
        initial = active is None or request.args.get("initial") == "1"
        available = g.store.scored_runs()
        candidate = request.args.get("candidate", "")
        candidate_run = g.store.run(candidate)["scored"] if any(row["id"] == candidate for row in available) else None
        release = candidate_run["release"] if candidate_run is not None else {}
        migration = release.get("migration")
        baseline_version = migration["baseline_version"] if migration is not None else active
        baseline = "" if initial else request.args.get("baseline") or next(
            (row["id"] for row in available if row["version"] == baseline_version), "",
        )
        result, error, publish_block = None, None, None
        if candidate and candidate_run is None:
            error = "请选择已评分的候选评测。"
        elif candidate_run is not None and (initial or baseline):
            try:
                result = g.store.compare(baseline, candidate)
                if initial and (active is not None or release["parent"] is not None):
                    publish_block = "只有尚未启用的任务可以发布首个版本。"
                elif migration is not None:
                    if active == result["candidate"]:
                        publish_block = "此迁移候选已启用。"
                    elif active != migration["source_version"]:
                        publish_block = "启用版本已变化，请从当前启用版本重新迁移。"
                elif result["baseline"] != active or release["parent"] != active:
                    publish_block = "请使用当前启用版本作为基线，并选择它的直接候选版本。"
                if publish_block is None and not allow_demo and not ready_for_live_model(candidate_run):
                    publish_block = "演示评测可用于对比。实际发布需要真实模型适配器和人工评分。"
            except (LookupError, ValueError) as exc:
                error = str(exc)
        return render_template(
            "compare.html", active=active, active_revision=active_revision, available=available,
            baseline=baseline, candidate=candidate, result=result,
            error=error, publish_block=publish_block, reasons=REASONS, allow_demo=allow_demo, initial=initial, migration=migration,
        )

    @app.post("/publish")
    def publish_view():
        baseline, candidate = request.form.get("baseline", ""), request.form.get("candidate", "")
        try:
            result = g.store.publish(baseline, candidate, allow_demo, expected_revision=release_form_revision())
            if not result["passed"]:
                raise ValueError("候选版本未通过发布门禁。")
        except (LookupError, ValueError) as exc:
            flash(str(exc), "error")
            return redirect(url_for("compare_view", baseline=baseline, candidate=candidate, initial=None if baseline else 1), code=303)
        message = f"迁移完成，{result['candidate']} 已启用。" if "migration" in result else f"{result['candidate']} 已启用。"
        flash(message, "success")
        return redirect(url_for("history_view"), code=303)

    def release_form_revision():
        revision = request.form.get("expected_revision", type=int)
        if revision is None or revision < 0:
            raise ValueError("页面缺少有效的发布状态修订号，请刷新后重试。")
        return revision

    @app.get("/history")
    def history_view():
        active = g.store.active_version()
        return render_template("history.html", active=active, history=g.store.history(), targets=g.store.rollback_targets(active))

    @app.get("/history/<event_id>")
    def publication_view(event_id):
        record = g.store.publication(event_id)
        return render_template("publication.html", record=record, result=record["report"], reasons=REASONS)

    @app.route("/history/rollback", methods=["GET", "POST"])
    def rollback_view():
        target, reason, error = "", "", None
        if request.method == "POST":
            target = request.form.get("target", "")
            reason = request.form.get("reason", "")
            try:
                record = g.store.rollback(request.form.get("expected_active", ""), target, reason,
                                          expected_revision=release_form_revision())
            except ValueError as exc:
                error = str(exc)
            else:
                flash(f"已从 {record['previous']} 回滚到 {record['active']}。", "success")
                return redirect(url_for("history_view"), code=303)
        active, active_revision = g.store.active_state()
        return render_template(
            "rollback.html", active=active, active_revision=active_revision, targets=g.store.rollback_targets(active),
            target=target, reason=reason, error=error,
        ), 422 if error else 200

    worker.start()
    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="启动本地提示词配置页")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--allow-demo", action="store_true", help="仅在本地演示数据库中允许发布离线评测")
    args = parser.parse_args()
    try:
        app = create_app(adapter=os.environ.get("PROMPT_ADAPTER"), allow_demo=args.allow_demo)
    except SQLAlchemyError:
        parser.exit(1, "数据库初始化失败，请检查连接地址、驱动和建表权限。\n")
    except (ValueError, OSError) as error:
        parser.exit(1, f"无法启动：{error}\n")
    app.run(host="127.0.0.1", port=args.port, debug=False)
