"""Read and restore task or workspace archives across database engines."""

import json

from sqlalchemy import Boolean, Integer, String, inspect, select
from sqlalchemy.exc import DataError, IntegrityError

from runtime import RELEASE_ASSETS, describe_release, reject_constant, unique_keys, validate_version
from storage import (
    accounts, audit_events, drafts, jobs, migration_drafts, publications, record_audit, rollbacks, runs,
    schema_versions, state, tasks, utc_now, versions,
)
from task_config import validate_task
from team_access import PASSWORD_METHOD, ROLES, valid_username


FORMAT = "prompt-optimize-engineering"
FORMAT_VERSION = 3
ARCHIVE_TABLES = {
    "tasks": tasks, "versions": versions, "drafts": drafts, "migration_drafts": migration_drafts,
    "runs": runs, "state": state, "publications": publications, "rollbacks": rollbacks, "jobs": jobs,
}
WORKSPACE_TABLES = {**ARCHIVE_TABLES, "accounts": accounts, "audit_events": audit_events}


def archived_job(record):
    record = {**record, "lease_token": None, "lease_until": None}
    if record["status"] in ("queued", "running"):
        record.update(status="failed", run_id=None, finished_at=utc_now(), error="归档时评测尚未完成，可手动重试。")
    return record


def export_archive(store, task_id=None):
    children = {}
    tables = ARCHIVE_TABLES if task_id is not None else WORKSPACE_TABLES
    with store.engine.connect() as conn:
        # Each table must be read at the same database snapshot while the Web worker is writing.
        if conn.dialect.name == "sqlite":
            conn.exec_driver_sql("BEGIN")
        else:
            conn.execution_options(isolation_level="REPEATABLE READ").begin()
        for name, table in tables.items():
            query = select(table).order_by(*table.primary_key.columns)
            if task_id is not None:
                column = table.c.id if table is tasks else table.c.task_id
                query = query.where(column == task_id)
            children[name] = [dict(row) for row in conn.execute(query).mappings()]
    if task_id is not None and not children["tasks"]:
        raise LookupError("找不到要导出的任务。")
    children["jobs"] = [archived_job(row) for row in children["jobs"]]
    return {"format": FORMAT, "format_version": FORMAT_VERSION, "scope": "task" if task_id else "workspace",
            "created_at": utc_now(), "data": children}


def load_archive(raw):
    try:
        return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_keys, parse_constant=reject_constant)
    except UnicodeDecodeError:
        raise ValueError("请使用 UTF-8 编码的归档文件。") from None
    except (ValueError, RecursionError):
        raise ValueError("归档文件中的 JSON 格式无效。") from None


def archive_data(archive, scope):
    if not isinstance(archive, dict) or archive.get("format") != FORMAT:
        raise ValueError("请选择提示词工作台生成的归档文件。")
    version = archive.get("format_version")
    if type(version) is not int or version not in (1, 2, FORMAT_VERSION):
        raise ValueError("归档版本不受支持，请使用与归档匹配的程序版本。")
    if archive.get("scope") != scope:
        raise ValueError("请选择任务归档。" if scope == "task" else "请选择工作区备份。")
    data = archive.get("data")
    tables = WORKSPACE_TABLES if scope == "workspace" and version >= 2 else ARCHIVE_TABLES
    if not isinstance(data, dict) or set(data) != set(tables):
        raise ValueError("归档缺少所需的数据表。")
    for name, table in tables.items():
        columns = [column for column in table.columns
                   if not (table is state and column.name == "revision" and version < 3)]
        fields = {column.name for column in columns}
        if not isinstance(data[name], list) or any(not isinstance(row, dict) or set(row) != fields for row in data[name]):
            raise ValueError(f"归档数据表 {name} 的字段无效。")
        for row in data[name]:
            for column in columns:
                value = row[column.name]
                if value is None and column.nullable:
                    continue
                if (value is None or (isinstance(column.type, String) and
                        (not isinstance(value, str) or (column.type.length is not None and len(value) > column.type.length)))
                        or (isinstance(column.type, Integer) and type(value) is not int)
                        or (isinstance(column.type, Boolean) and type(value) is not bool)):
                    raise ValueError(f"归档数据表 {name} 的字段 {column.name} 无效。")
    if scope == "task" and len(data["tasks"]) != 1:
        raise ValueError("任务归档必须包含恰好一个任务。")
    if version < 3:
        data = {**data, "state": [{**row, "revision": 0} for row in data["state"]]}
    if scope == "workspace" and version == 1:
        data = {**data, "accounts": [], "audit_events": []}
    return data


def validate_records(data):
    task_ids = set()
    for task in data["tasks"]:
        if not all(isinstance(value, str) for value in task.values()):
            raise ValueError("归档中的任务信息无效。")
        validate_task(task)
        task_ids.add(task["id"])
    if len(task_ids) != len(data["tasks"]):
        raise ValueError("归档中的任务标识重复。")
    for name, entries in data.items():
        if name in ("tasks", "accounts", "audit_events"):
            continue
        if any(not isinstance(row["task_id"], str) or row["task_id"] not in task_ids for row in entries):
            raise ValueError("归档含有不属于其任务的数据。")

    if any(not 0 <= row["revision"] < 2**63 for row in data["state"]):
        raise ValueError("归档含有无效的发布状态修订号。")

    for row in data["versions"]:
        snapshot = row["snapshot"]
        try:
            validate_version(row["version"])
            if set(snapshot["assets"]) != set(RELEASE_ASSETS) or describe_release(snapshot)["version"] != row["version"]:
                raise ValueError("快照与版本号不匹配。")
        except (AttributeError, KeyError, TypeError, ValueError):
            raise ValueError(f"归档中的版本快照无效（{row['task_id']} / {row['version']}）。") from None

    run_records = {row["id"]: row for row in data["runs"] if isinstance(row["id"], str)}
    job_records = {row["id"]: row for row in data["jobs"] if isinstance(row["id"], str)}
    if len(job_records) != len(data["jobs"]) or len(run_records) != len(data["runs"]):
        raise ValueError("归档中的评测记录标识重复。")
    for row in [*data["publications"], *data["jobs"]]:
        run_ids = (row.get("baseline_run_id"), row.get("candidate_run_id"), row.get("run_id"))
        for record_id in run_ids:
            if record_id is not None and (not isinstance(record_id, str)
                                          or run_records.get(record_id, {}).get("task_id") != row["task_id"]):
                raise ValueError("归档中的评测关联无效或指向其他任务。")
    for row in data["jobs"]:
        parent = row["retry_of"]
        if row["status"] not in ("queued", "running", "succeeded", "failed"):
            raise ValueError("归档中的评测任务状态无效。")
        if parent is not None and (not isinstance(parent, str)
                                   or job_records.get(parent, {}).get("task_id") != row["task_id"]):
            raise ValueError("归档中的重试关联无效或指向其他任务。")
    checked = set()
    for job_id in job_records:
        chain = set()
        while job_id is not None and job_id not in checked:
            if job_id in chain:
                raise ValueError("归档中的评测重试关联形成循环。")
            chain.add(job_id)
            job_id = job_records[job_id]["retry_of"]
        checked.update(chain)
    users = data.get("accounts", [])
    for row in users:
        if (not valid_username(row["username"]) or row["role"] not in ROLES
                or not row["password_hash"].startswith(PASSWORD_METHOD + "$")):
            raise ValueError("归档中的账号配置无效。")
    if users and not any(row["role"] == "admin" and row["active"] for row in users):
        raise ValueError("工作区备份需要至少一个可用的管理员账号。")
    return sorted(task_ids)


def import_archive(store, archive, scope, *, actor=None):
    data = archive_data(archive, scope)
    task_ids = validate_records(data)
    try:
        with store.engine.begin() as conn:
            conn.execute(schema_versions.update().where(schema_versions.c.version == 1).values(version=1))
            if scope == "workspace":
                if (conn.scalar(select(tasks.c.id).limit(1)) is not None
                        or conn.scalar(select(accounts.c.username).limit(1)) is not None or inspect(conn).has_table("prompt_state")):
                    raise ValueError("请选择一个空数据库恢复工作区。")
            else:
                existing = conn.scalar(select(tasks.c.id).where(tasks.c.id == task_ids[0]))
                if existing is not None:
                    raise ValueError(f"任务 {existing} 已存在，请使用其他数据库导入。")
            tables = WORKSPACE_TABLES if scope == "workspace" else ARCHIVE_TABLES
            for name, table in tables.items():
                rows = data[name]
                if name == "jobs":
                    rows = [{**archived_job(row), "retry_of": None} for row in rows]
                if rows:
                    conn.execute(table.insert(), rows)
            for row in data["jobs"]:
                if row["retry_of"] is not None:
                    conn.execute(jobs.update().where(jobs.c.id == row["id"]).values(retry_of=row["retry_of"]))
            if scope == "task":
                record_audit(conn, actor, "task_imported", task_ids[0])
    except (DataError, IntegrityError):
        raise ValueError("归档中的标识已占用或存在无效关联，导入已取消。") from None
    return task_ids
