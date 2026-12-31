"""HTTP/JSON implementation of the read-only prompt engineering API."""

import json
import re
from datetime import datetime, timezone

from cryptography.fernet import Fernet, InvalidToken
from flask import Blueprint, current_app, request, session
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.exceptions import MethodNotAllowed, NotFound

from runtime import validate_version
from storage import runs, state, tasks, valid_record_id, versions
from task_config import valid_task_id
from team_access import PERMISSIONS


read_api = Blueprint("read_api", __name__, url_prefix="/v1")
ERROR_DOMAIN = "promptengineering.example.com"
PAGE_TOKEN_TTL = 3600
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
SCORE_SOURCES = {"human": "HUMAN", "demo": "DEMO"}
BACKEND_TYPES = {"offline-demo": "OFFLINE_DEMO", "python-adapter": "PYTHON_ADAPTER"}


class ApiError(Exception):
    def __init__(self, code, status, reason, message):
        super().__init__(message)
        self.code = code
        self.status = status
        self.reason = reason

    def response(self):
        return {"error": {
            "code": self.code,
            "status": self.status,
            "message": str(self),
            "details": [{
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": self.reason,
                "domain": ERROR_DOMAIN,
            }],
        }}, self.code


def api_path(path):
    return path == "/v1" or path.startswith("/v1/")


def invalid_argument(reason, message):
    return ApiError(400, "INVALID_ARGUMENT", reason, message)


def not_found():
    return ApiError(404, "NOT_FOUND", "RESOURCE_NOT_FOUND", "The requested resource was not found.")


@read_api.record_once
def initialize_api(setup):
    setup.app.extensions["read_api_page_tokens"] = Fernet(Fernet.generate_key())


@read_api.before_request
def require_read_access():
    team = current_app.extensions["team_accounts"]
    account = team.session_account(session.get("username"), session.get("account_revision"))
    if account is None:
        raise ApiError(401, "UNAUTHENTICATED", "AUTHENTICATION_REQUIRED", "Sign in to access the API.")
    if "read" not in PERMISSIONS[account["role"]]:
        raise ApiError(403, "PERMISSION_DENIED", "READ_ACCESS_REQUIRED", "Workspace read access is required.")


@read_api.after_request
def prevent_shared_caching(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


@read_api.errorhandler(ApiError)
def handle_api_error(error):
    return error.response()


@read_api.errorhandler(SQLAlchemyError)
def handle_database_error(error):
    current_app.logger.error("Read API database operation failed: %s", type(error).__name__)
    return ApiError(503, "UNAVAILABLE", "DATABASE_UNAVAILABLE", "The workspace is temporarily unavailable.").response()


@read_api.app_errorhandler(NotFound)
def handle_missing_route(error):
    return not_found().response() if api_path(request.path) else error


@read_api.app_errorhandler(MethodNotAllowed)
def handle_unsupported_method(error):
    if not api_path(request.path):
        return error
    body, code = ApiError(405, "UNIMPLEMENTED", "METHOD_NOT_ALLOWED", "This HTTP method is not supported.").response()
    return body, code, {"Allow": ", ".join(error.valid_methods or ())}


def engine():
    return current_app.extensions["prompt_store"].engine


def task_name(task):
    return f"tasks/{task}"


def version_name(task, version):
    return f"{task_name(task)}/promptVersions/{version.replace('.', '-')}"


def validate_task_segment(task):
    if not valid_task_id(task):
        raise invalid_argument("INVALID_RESOURCE_NAME", "The task resource name is invalid.")


def version_label(segment):
    label = segment.replace("-", ".")
    try:
        validate_version(label)
    except ValueError:
        raise invalid_argument("INVALID_RESOURCE_NAME", "The prompt version resource name is invalid.") from None
    if label.replace(".", "-") != segment:
        raise invalid_argument("INVALID_RESOURCE_NAME", "The prompt version resource name is invalid.")
    return label


def resource_exists(conn, query):
    if conn.execute(query).first() is None:
        raise not_found()


def validate_query(allowed=()):
    if any(key not in allowed or len(values) != 1 for key, values in request.args.lists()):
        raise invalid_argument("INVALID_QUERY", "The query contains an unsupported or repeated parameter.")


def page_request(parent):
    validate_query(("pageSize", "pageToken"))
    try:
        value = request.args.get("pageSize", "0")
        if not re.fullmatch(r"[0-9]+", value):
            raise ValueError
        size = min(int(value) or DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE)
    except ValueError:
        raise invalid_argument("INVALID_PAGE_SIZE", "pageSize must be a non-negative integer.") from None

    token = request.args.get("pageToken")
    if not token:
        return size, None
    try:
        if len(token) > 2048 or not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", token):
            raise InvalidToken
        codec = current_app.extensions["read_api_page_tokens"]
        cursor = json.loads(codec.decrypt(token, ttl=PAGE_TOKEN_TTL))
        if cursor["method"] != request.endpoint or cursor["parent"] != parent:
            raise InvalidToken
    except (InvalidToken, ValueError):
        raise invalid_argument("INVALID_PAGE_TOKEN", "The page token is invalid for this list or has expired.") from None
    return size, cursor["sort_key"]


def page_response(rows, size, parent, field, serialize, sort_key):
    page = rows[:size]
    response = {field: [serialize(row) for row in page]}
    if len(rows) > size:
        payload = {"method": request.endpoint, "parent": parent, "sort_key": sort_key(page[-1])}
        codec = current_app.extensions["read_api_page_tokens"]
        response["nextPageToken"] = codec.encrypt(json.dumps(payload).encode("utf-8")).decode("ascii")
    return response


TASK_QUERY = select(
    tasks.c.id, tasks.c.name, tasks.c.description, state.c.active_version, state.c.revision,
).select_from(tasks.outerjoin(state, state.c.task_id == tasks.c.id))

VERSION_QUERY = select(versions.c.version, versions.c.snapshot["manifest"].as_string().label("manifest"))

RUN_METRICS = runs.c.report["metrics"]
FINAL_REVIEW = runs.c.scored["human_review"]
RUN_QUERY = select(
    runs.c.id, runs.c.created_at, runs.c.revision, runs.c.scored.is_not(None).label("has_scores"),
    runs.c.report["backend"]["kind"].as_string().label("backend_type"),
    RUN_METRICS["sample_count"].as_integer().label("sample_count"),
    RUN_METRICS["accuracy_sample_count"].as_integer().label("accuracy_sample_count"),
    RUN_METRICS["accuracy"].as_float().label("accuracy"),
    RUN_METRICS["format_compliance"].as_float().label("format_compliance"),
    runs.c.scored["metrics"]["human_mean"].as_float().label("human_mean"),
    FINAL_REVIEW["sample_count"].as_integer().label("human_sample_count"),
    FINAL_REVIEW["max_total"].as_integer().label("human_max_score"),
    FINAL_REVIEW["source"].as_string().label("score_source"),
)


def task_payload(row):
    payload = {
        "name": task_name(row.id),
        "displayName": row.name,
        "description": row.description,
        "releaseRevision": str(row.revision or 0),
    }
    if row.active_version is not None:
        payload["activePromptVersion"] = version_name(row.id, row.active_version)
    return payload


def version_payload(task, row):
    manifest = json.loads(row.manifest.removeprefix("\ufeff"))
    payload = {
        "name": version_name(task, row.version),
        "versionLabel": row.version,
        "changeDescription": manifest.get("change", ""),
    }
    parent = manifest.get("parent")
    if parent is not None:
        payload["basePromptVersion"] = version_name(task, parent)
    return payload


def version_sort_key(version):
    return (*(-int(part) for part in version[1:].split(".")), version.replace(".", "-"))


def run_payload(task, label, row):
    eligible_count = row.accuracy_sample_count
    if eligible_count is None:
        # Reports written before mixed evaluation suites counted every sample.
        eligible_count = row.sample_count if row.accuracy is not None else 0
    metrics = {"sampleCount": row.sample_count, "accuracySampleCount": eligible_count,
               "formatCompliance": row.format_compliance}
    if eligible_count and row.accuracy is not None:
        metrics["accuracy"] = row.accuracy

    created = datetime.fromisoformat(row.created_at)
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    payload = {
        "name": f"{version_name(task, label)}/evaluationRuns/r-{row.id}",
        "createTime": created.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "reviewState": "PENDING_ADJUDICATION" if row.revision == 2 else "PENDING_REVIEW",
        "backendType": BACKEND_TYPES.get(row.backend_type, "BACKEND_TYPE_UNSPECIFIED"),
        "metrics": metrics,
    }
    if row.has_scores:
        payload["reviewState"] = "SCORED"
        if row.score_source in SCORE_SOURCES:
            payload["scoreSource"] = SCORE_SOURCES[row.score_source]
        metrics.update(humanMean=row.human_mean, humanSampleCount=row.human_sample_count,
                       humanMaxScore=row.human_max_score)
    return payload


@read_api.get("/tasks")
def list_tasks():
    size, after = page_request("")
    query = TASK_QUERY
    if after is not None:
        query = query.where(tasks.c.id > after)
    with engine().connect() as conn:
        rows = conn.execute(query.order_by(tasks.c.id).limit(size + 1)).all()
    return page_response(rows, size, "", "tasks", task_payload, lambda row: row.id)


@read_api.get("/tasks/<task>")
def get_task(task):
    validate_query()
    validate_task_segment(task)
    with engine().connect() as conn:
        row = conn.execute(TASK_QUERY.where(tasks.c.id == task)).one_or_none()
    if row is None:
        raise not_found()
    return task_payload(row)


@read_api.get("/tasks/<task>/promptVersions")
def list_prompt_versions(task):
    validate_task_segment(task)
    parent = task_name(task)
    size, after = page_request(parent)
    with engine().connect() as conn:
        resource_exists(conn, select(tasks.c.id).where(tasks.c.id == task))
        labels = conn.scalars(select(versions.c.version).where(versions.c.task_id == task)).all()
        if after is not None:
            labels = [label for label in labels if version_sort_key(label) > version_sort_key(after)]
        labels = sorted(labels, key=version_sort_key)[:size + 1]
        rows = {row.version: row for row in conn.execute(VERSION_QUERY.where(
            versions.c.task_id == task, versions.c.version.in_(labels),
        ))}
    return page_response([rows[label] for label in labels], size, parent, "promptVersions",
                         lambda row: version_payload(task, row), lambda row: row.version)


@read_api.get("/tasks/<task>/promptVersions/<version>")
def get_prompt_version(task, version):
    validate_query()
    validate_task_segment(task)
    with engine().connect() as conn:
        row = conn.execute(VERSION_QUERY.where(versions.c.task_id == task,
                                               versions.c.version == version_label(version))).one_or_none()
    if row is None:
        raise not_found()
    return version_payload(task, row)


@read_api.get("/tasks/<task>/promptVersions/<version>/evaluationRuns")
def list_evaluation_runs(task, version):
    validate_task_segment(task)
    label = version_label(version)
    parent = version_name(task, label)
    size, after = page_request(parent)
    query = RUN_QUERY.where(runs.c.task_id == task, runs.c.version == label)
    if after is not None:
        created_at, run_id = after
        query = query.where(or_(runs.c.created_at < created_at,
                                and_(runs.c.created_at == created_at, runs.c.id < run_id)))
    with engine().connect() as conn:
        resource_exists(conn, select(versions.c.version).where(versions.c.task_id == task, versions.c.version == label))
        rows = conn.execute(query.order_by(runs.c.created_at.desc(), runs.c.id.desc()).limit(size + 1)).all()
    return page_response(rows, size, parent, "evaluationRuns", lambda row: run_payload(task, label, row),
                         lambda row: (row.created_at, row.id))


@read_api.get("/tasks/<task>/promptVersions/<version>/evaluationRuns/<run>")
def get_evaluation_run(task, version, run):
    validate_query()
    validate_task_segment(task)
    label = version_label(version)
    if not run.startswith("r-") or not valid_record_id(run[2:]):
        raise invalid_argument("INVALID_RESOURCE_NAME", "The evaluation run resource name is invalid.")
    with engine().connect() as conn:
        row = conn.execute(RUN_QUERY.where(
            runs.c.task_id == task, runs.c.version == label, runs.c.id == run[2:],
        )).one_or_none()
    if row is None:
        raise not_found()
    return run_payload(task, label, row)
