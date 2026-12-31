"""Portable storage for configuration, review, and publication."""

import json
import os
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import (
    JSON, BigInteger, Boolean, Column, ForeignKey, ForeignKeyConstraint, Index, Integer, MetaData, String, Table, Text,
    create_engine, event, func, inspect, select, text,
)
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.pool import QueuePool

from evaluation import (
    attach_scores, check_initial_release, check_promotion, comparison, review_disagreements, validate_promotion, validate_sheet,
)
from runtime import PROD, ROOT, describe_release, load_snapshot, render_templates, validate_version
from task_config import DEFAULT_TASK, EVALUATION_ASSETS, initial_settings, valid_task_id, validate_evaluation_assets, validate_task


metadata = MetaData()
tasks = Table(
    "prompt_tasks", metadata,
    Column("id", String(48), primary_key=True),
    Column("name", String(120), nullable=False),
    Column("description", String(300), nullable=False),
    Column("input_label", String(64), nullable=False),
    Column("input_variable", String(48), nullable=False),
)
versions = Table(
    "prompt_task_versions", metadata,
    Column("task_id", ForeignKey(tasks.c.id), primary_key=True),
    Column("version", String(64), primary_key=True),
    Column("snapshot", JSON, nullable=False),
)
drafts = Table(
    "prompt_task_drafts", metadata,
    Column("task_id", ForeignKey(tasks.c.id), primary_key=True),
    Column("base_version", String(64), primary_key=True),
    Column("revision", String(32), nullable=False),
    Column("settings", JSON, nullable=False),
)
migration_drafts = drafts.to_metadata(metadata, name="prompt_task_migration_drafts")
runs = Table(
    "prompt_task_runs", metadata,
    Column("id", String(32), primary_key=True),
    Column("task_id", String(48), nullable=False, index=True),
    Column("version", String(64), nullable=False),
    Column("report", JSON, nullable=False),
    Column("packet", JSON, nullable=False),
    Column("reviews", JSON, nullable=False),
    Column("scored", JSON(none_as_null=True)),
    Column("revision", Integer, nullable=False),
    Column("created_at", String(40), nullable=False),
    ForeignKeyConstraint(["task_id", "version"], [versions.c.task_id, versions.c.version]),
)
state = Table(
    "prompt_task_state", metadata,
    Column("task_id", String(48), primary_key=True),
    Column("active_version", String(64), nullable=False),
    Column("revision", BigInteger, nullable=False, server_default="0"),
    ForeignKeyConstraint(["task_id", "active_version"], [versions.c.task_id, versions.c.version]),
)
publications = Table(
    "prompt_task_publications", metadata,
    Column("id", String(32), primary_key=True),
    Column("task_id", String(48), nullable=False, index=True),
    Column("previous", String(64)),
    Column("active", String(64), nullable=False),
    Column("baseline_run_id", ForeignKey(runs.c.id)),
    Column("candidate_run_id", ForeignKey(runs.c.id), nullable=False),
    Column("report", JSON, nullable=False),
    Column("created_at", String(40), nullable=False),
    ForeignKeyConstraint(["task_id", "previous"], [versions.c.task_id, versions.c.version]),
    ForeignKeyConstraint(["task_id", "active"], [versions.c.task_id, versions.c.version]),
)
rollbacks = Table(
    "prompt_task_rollbacks", metadata,
    Column("id", String(32), primary_key=True),
    Column("task_id", String(48), nullable=False, index=True),
    Column("previous", String(64), nullable=False),
    Column("active", String(64), nullable=False),
    Column("reason", String(500), nullable=False),
    Column("created_at", String(40), nullable=False),
    ForeignKeyConstraint(["task_id", "previous"], [versions.c.task_id, versions.c.version]),
    ForeignKeyConstraint(["task_id", "active"], [versions.c.task_id, versions.c.version]),
)
jobs = Table(
    "prompt_evaluation_jobs", metadata,
    Column("id", String(32), primary_key=True),
    Column("task_id", String(48), nullable=False, index=True),
    Column("version", String(64), nullable=False),
    Column("backend_key", String(64), nullable=False),
    Column("status", String(16), nullable=False),
    Column("completed", Integer, nullable=False),
    Column("total", Integer),
    Column("error", Text),
    Column("run_id", ForeignKey(runs.c.id)),
    Column("retry_of", ForeignKey("prompt_evaluation_jobs.id"), unique=True),
    Column("lease_token", String(32)),
    Column("lease_until", BigInteger),
    Column("created_at", String(40), nullable=False),
    Column("finished_at", String(40)),
    ForeignKeyConstraint(["task_id", "version"], [versions.c.task_id, versions.c.version]),
    Index("ix_prompt_eval_jobs_queue", "status", "created_at"),
)
schema_versions = Table(
    "prompt_schema_versions", metadata,
    Column("version", Integer, primary_key=True, autoincrement=False),
    Column("applied_at", String(40), nullable=False),
)
accounts = Table(
    "prompt_accounts", metadata,
    Column("username", String(48), primary_key=True),
    Column("role", String(16), nullable=False),
    Column("password_hash", String(255), nullable=False),
    Column("active", Boolean, nullable=False),
    Column("session_revision", String(32), nullable=False),
    Column("created_at", String(40), nullable=False),
)
audit_events = Table(
    "prompt_audit_events", metadata,
    Column("id", String(32), primary_key=True),
    Column("actor", String(48), nullable=False),
    Column("task_id", String(48)),
    Column("action", String(32), nullable=False),
    Column("details", JSON, nullable=False),
    Column("created_at", String(40), nullable=False),
)


def database_url(value=None):
    if value is None:
        value = os.environ.get("PROMPT_DATABASE_URL")
    if not value:
        path = ROOT / ".local" / "prompt-engineering.sqlite3"
        path.parent.mkdir(exist_ok=True)
        return URL.create("sqlite", database=path.as_posix())
    url = make_url(value)
    drivers = {"mysql": "mysql+pymysql", "postgres": "postgresql+psycopg", "postgresql": "postgresql+psycopg"}
    url = url.set(drivername=drivers.get(url.drivername, url.drivername))
    if url.drivername not in {"sqlite", "sqlite+pysqlite", "mysql+pymysql", "postgresql+psycopg"}:
        raise ValueError("数据库连接须使用 SQLite、mysql+pymysql 或 postgresql+psycopg。")
    return url


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def ensure_tables(engine, tables):
    try:
        metadata.create_all(engine, tables=tables)
    except SQLAlchemyError:
        available = set(inspect(engine).get_table_names())
        if not all(table.name in available for table in tables):
            raise


def ensure_release_revision(engine):
    def has_revision():
        return any(column["name"] == "revision" for column in inspect(engine).get_columns(state.name))

    if has_revision():
        return
    try:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE prompt_task_state ADD COLUMN revision BIGINT NOT NULL DEFAULT 0"))
    except SQLAlchemyError:
        if not has_revision():
            raise


SCHEMA_MIGRATIONS = (
    (tasks, versions, drafts, runs, state, publications),
    (migration_drafts,),
    (rollbacks,),
    (jobs,),
    (accounts, audit_events),
    ensure_release_revision,
)


def upgrade_schema(engine):
    ensure_tables(engine, (schema_versions,))
    with engine.connect() as conn:
        applied = conn.scalars(select(schema_versions.c.version).order_by(schema_versions.c.version)).all()
    if applied != list(range(1, len(applied) + 1)) or len(applied) > len(SCHEMA_MIGRATIONS):
        raise ValueError("数据库结构版本与程序不兼容，请使用匹配的程序版本。")
    for version, migration in enumerate(SCHEMA_MIGRATIONS, start=1):
        if version in applied:
            continue
        if callable(migration):
            migration(engine)
        else:
            ensure_tables(engine, migration)
        try:
            with engine.begin() as conn:
                conn.execute(schema_versions.insert().values(version=version, applied_at=utc_now()))
        except IntegrityError:
            with engine.connect() as conn:
                if conn.scalar(select(schema_versions.c.version).where(schema_versions.c.version == version)) is None:
                    raise
    return len(SCHEMA_MIGRATIONS)


def valid_record_id(value):
    return isinstance(value, str) and len(value) == 32 and all(char in "0123456789abcdef" for char in value)


def record_audit(conn, actor, action, task_id=None, **details):
    if actor is not None:
        conn.execute(audit_events.insert().values(id=uuid4().hex, actor=actor, task_id=task_id,
                                                 action=action, details=details, created_at=utc_now()))


def draft_settings(snapshot):
    release = describe_release(snapshot)
    return {
        "version": "", "change": "", "model": release["model"],
        "system_prompt": snapshot["assets"]["system_prompt"], "user_prompt": snapshot["assets"]["user_prompt"],
    }


def freeze_snapshot(manifest, assets, *, version, parent, change, model):
    release = {**manifest, "version": version, "parent": parent, "change": change, "model": model}
    return {"manifest": json.dumps(release, ensure_ascii=False, allow_nan=False), "assets": assets}


def migration_snapshots(source_version, source, settings):
    baseline_version, candidate_version = settings["baseline_version"], settings["version"]
    validate_version(baseline_version)
    if len({baseline_version, candidate_version, source_version}) != 3:
        raise ValueError("迁移基线和候选需要各自使用一个未占用的版本号。")
    manifest = describe_release(source)
    manifest.pop("sha256")
    validate_evaluation_assets(settings, "input" if "input_variable" in manifest else "ticket")
    migration = {"source_version": source_version, "baseline_version": baseline_version, "candidate_version": candidate_version}
    manifest["migration"] = migration
    prompts = ("system_prompt", "user_prompt")
    assets = {key: settings[key] for key in EVALUATION_ASSETS}
    baseline = freeze_snapshot(
        {**manifest, **{key: f"{key}:{baseline_version}" for key in (*EVALUATION_ASSETS, *prompts)}},
        {**assets, **{key: source["assets"][key] for key in prompts}}, version=baseline_version, parent=source_version,
        change=f"用新配置重评 {source_version} 的提示词", model=settings["model"],
    )
    candidate = freeze_snapshot(
        {**manifest, **{key: f"{key}:{candidate_version}" for key in (*EVALUATION_ASSETS, *prompts)}},
        {**assets, **{key: settings[key] for key in prompts}}, version=candidate_version, parent=baseline_version,
        change=settings["change"], model=settings["model"],
    )
    return {baseline_version: baseline, candidate_version: candidate}


def review_cases(entry):
    if entry["scored"] is not None:
        return set()
    if len(entry["reviews"]) == 2:
        return review_disagreements(*entry["reviews"])
    return {case["id"] for case in entry["packet"]["cases"]}


class Store:
    def __init__(self, url=None, *, engine=None, task=DEFAULT_TASK, actor=None):
        self.task = task
        self.task_id = task["id"]
        self.actor = actor
        if engine is not None:
            self.engine = engine
            return
        database = database_url(url)
        if database.get_backend_name() == "sqlite" and database.database in (None, "", ":memory:"):
            # An in-memory database belongs to its connection. The pool serializes access across threads.
            self.engine = create_engine(database, poolclass=QueuePool, pool_size=1, max_overflow=0,
                                        connect_args={"check_same_thread": False})
        else:
            self.engine = create_engine(database, pool_pre_ping=True)
        if self.engine.name == "sqlite":
            @event.listens_for(self.engine, "connect")
            def enable_foreign_keys(connection, record):
                connection.execute("PRAGMA foreign_keys=ON")

    def initialize(self, *, bootstrap=True):
        version = upgrade_schema(self.engine)
        if bootstrap:
            self.bootstrap()
        return version

    def bootstrap(self):
        try:
            with self.engine.begin() as conn:
                if conn.scalar(select(tasks.c.id).where(tasks.c.id == DEFAULT_TASK["id"])) is not None:
                    return
                conn.execute(tasks.insert().values(DEFAULT_TASK))
                if not inspect(conn).has_table("prompt_state") or not self.import_single_task(conn):
                    self.seed_default_task(conn)
        except IntegrityError:
            with self.engine.connect() as conn:
                if conn.scalar(select(tasks.c.id).where(tasks.c.id == DEFAULT_TASK["id"])) is None:
                    raise

    def seed_default_task(self, conn):
        initial = PROD.read_text(encoding="utf-8-sig").strip()
        imports = {path.stem: load_snapshot(path.stem) for path in sorted((ROOT / "releases").glob("v*.json"))}
        if initial not in imports:
            raise ValueError("prod.txt 指向的版本没有可导入的发布清单。")
        conn.execute(versions.insert(), [dict(task_id=DEFAULT_TASK["id"], version=version, snapshot=snapshot)
                                         for version, snapshot in imports.items()])
        conn.execute(state.insert().values(task_id=DEFAULT_TASK["id"], active_version=initial))

    def import_single_task(self, conn):
        legacy = MetaData()
        legacy_state = Table("prompt_state", legacy, autoload_with=conn)
        if conn.scalar(select(legacy_state.c.active_version).where(legacy_state.c.id == 1)) is None:
            return False
        for name, target in (("prompt_versions", versions), ("prompt_drafts", drafts), ("prompt_runs", runs),
                             ("prompt_state", state), ("prompt_publications", publications)):
            source = Table(name, legacy, autoload_with=conn)
            rows = [dict(row, task_id=DEFAULT_TASK["id"]) for row in conn.execute(select(source)).mappings()]
            if target is state:
                for row in rows:
                    row.pop("id")
            if rows:
                conn.execute(target.insert(), rows)
        return True

    def for_task(self, task_id, *, actor=None):
        if not valid_task_id(task_id):
            raise LookupError("找不到任务。")
        with self.engine.connect() as conn:
            task = conn.execute(select(tasks).where(tasks.c.id == task_id)).mappings().one_or_none()
        if task is None:
            raise LookupError("找不到任务。")
        return Store(engine=self.engine, task=task, actor=actor if actor is not None else self.actor)

    def list_tasks(self):
        query = select(tasks, state.c.active_version).outerjoin(state, tasks.c.id == state.c.task_id).order_by(tasks.c.id)
        with self.engine.connect() as conn:
            return conn.execute(query).mappings().all()

    def create_task(self, task, *, actor=None):
        validate_task(task)
        try:
            with self.engine.begin() as conn:
                conn.execute(tasks.insert().values(task))
                record_audit(conn, actor if actor is not None else self.actor, "task_created", task["id"])
        except IntegrityError:
            raise ValueError("该任务标识已存在，请使用另一个标识。") from None

    def active_version(self):
        return self.active_state()[0]

    def read_active(self, conn):
        return conn.scalar(select(state.c.active_version).where(state.c.task_id == self.task_id))

    def active_state(self, conn=None):
        if conn is None:
            with self.engine.connect() as connection:
                return self.active_state(connection)
        row = conn.execute(select(state.c.active_version, state.c.revision)
                           .where(state.c.task_id == self.task_id)).one_or_none()
        return (row.active_version, row.revision) if row is not None else (None, 0)

    def snapshot(self, version, conn=None):
        if conn is None:
            with self.engine.connect() as connection:
                return self.snapshot(version, connection)
        data = conn.scalar(select(versions.c.snapshot).where(versions.c.task_id == self.task_id, versions.c.version == version))
        if data is None:
            raise LookupError(f"找不到版本 {version}。")
        return data

    def list_versions(self):
        with self.engine.connect() as conn:
            query = select(versions.c.snapshot).where(versions.c.task_id == self.task_id)
            releases = [describe_release(snapshot) for snapshot in conn.scalars(query)]
        return sorted(releases, key=lambda release: tuple(map(int, release["version"][1:].split("."))), reverse=True)

    def draft(self, base_version, *, migration=False):
        table = migration_drafts if migration else drafts
        with self.engine.connect() as conn:
            entry = conn.execute(select(table).where(
                table.c.task_id == self.task_id, table.c.base_version == base_version,
            )).mappings().one_or_none()
            if entry is not None:
                return entry["settings"], entry["revision"]
            if base_version:
                snapshot = self.snapshot(base_version, conn)
                settings = draft_settings(snapshot)
                if migration:
                    settings.update({key: snapshot["assets"][key] for key in EVALUATION_ASSETS})
                    settings["baseline_version"] = ""
            else:
                settings = initial_settings(self.task)
            return settings, ""

    def save_draft(self, base_version, revision, settings, *, migration=False):
        table = migration_drafts if migration else drafts
        try:
            with self.engine.begin() as conn:
                new_revision = uuid4().hex
                if not revision:
                    conn.execute(table.insert().values(
                        task_id=self.task_id, base_version=base_version, revision=new_revision, settings=settings,
                    ))
                else:
                    result = conn.execute(table.update().where(
                        table.c.task_id == self.task_id, table.c.base_version == base_version, table.c.revision == revision,
                    ).values(revision=new_revision, settings=settings))
                    if result.rowcount != 1:
                        raise ValueError("草稿已变化，请重新打开草稿后再保存。")
                record_audit(conn, self.actor, "draft_saved", self.task_id, base_version=base_version or None, migration=migration)
        except IntegrityError:
            raise ValueError("草稿已变化，请重新打开草稿后再保存。") from None

    def freeze(self, base_version, revision, settings, *, migration=False):
        version = settings["version"]
        validate_version(version)
        if not settings["change"] or not settings["system_prompt"].strip():
            raise ValueError("请填写改动说明和系统提示词。")
        if self.task_id != DEFAULT_TASK["id"] and settings["model"]["name"] == "offline-demo":
            raise ValueError("离线演示模型仅用于客服工单，请为此任务选择实际模型并配置适配器。")
        render_templates(settings["system_prompt"], settings["user_prompt"], "", self.task["input_variable"])
        if not base_version and not migration:
            validate_evaluation_assets(settings)
        table = migration_drafts if migration else drafts
        try:
            with self.engine.begin() as conn:
                if migration:
                    if not base_version or self.read_active(conn) != base_version:
                        raise ValueError("启用版本已变化，请从当前启用版本开始迁移。")
                    snapshots = migration_snapshots(base_version, self.snapshot(base_version, conn), settings)
                else:
                    snapshots = {version: self.regular_snapshot(conn, base_version, settings)}
                # The draft revision is consumed in the same transaction as the immutable version is added.
                if not revision:
                    revision = uuid4().hex
                    conn.execute(table.insert().values(
                        task_id=self.task_id, base_version=base_version, revision=revision, settings=settings,
                    ))
                removed = conn.execute(table.delete().where(
                    table.c.task_id == self.task_id, table.c.base_version == base_version, table.c.revision == revision,
                ))
                if removed.rowcount != 1:
                    raise ValueError("草稿已变化，请重新打开后再生成版本。")
                conn.execute(versions.insert(), [dict(task_id=self.task_id, version=key, snapshot=snapshot)
                                                 for key, snapshot in snapshots.items()])
                record_audit(conn, self.actor, "version_frozen", self.task_id, versions=list(snapshots))
        except IntegrityError:
            raise ValueError("版本号已存在，或草稿已变化。请重新打开草稿后再试。") from None
        return version

    def regular_snapshot(self, conn, base_version, settings):
        version = settings["version"]
        if base_version:
            base = self.snapshot(base_version, conn)
            manifest = describe_release(base)
            manifest.pop("sha256")
            manifest.pop("migration", None)
            assets = base["assets"]
        else:
            if self.read_active(conn) is not None:
                raise ValueError("该任务已有启用版本，请基于已有版本创建草稿。")
            manifest = {"task_id": self.task_id, "input_variable": self.task["input_variable"]}
            assets = {key: settings[key] for key in EVALUATION_ASSETS}
            manifest.update({key: f"{key}:{version}" for key in EVALUATION_ASSETS})
        for key in ("system_prompt", "user_prompt"):
            manifest[key] = f"{key}:{version}"
            assets[key] = settings[key]
        return freeze_snapshot(manifest, assets, version=version, parent=base_version or None,
                               change=settings["change"], model=settings["model"])

    def save_run(self, run, packet, conn=None):
        if conn is None:
            with self.engine.begin() as connection:
                self.save_run(run, packet, connection)
            return
        conn.execute(runs.insert().values(
            id=run["packet_id"], task_id=self.task_id, version=run["release"]["version"], report=run, packet=packet,
            created_at=run["evaluated_at_utc"], reviews=[], revision=0,
        ))
        record_audit(conn, self.actor, "evaluation_saved", self.task_id, version=run["release"]["version"], run_id=run["packet_id"])

    def run(self, run_id, conn=None):
        if not valid_record_id(run_id):
            raise LookupError("找不到评测记录。")
        if conn is None:
            with self.engine.connect() as connection:
                return self.run(run_id, connection)
        entry = conn.execute(select(runs).where(runs.c.task_id == self.task_id, runs.c.id == run_id)).mappings().one_or_none()
        if entry is None:
            raise LookupError("找不到评测记录。")
        return entry

    def list_runs(self, version=None):
        query = select(runs).where(runs.c.task_id == self.task_id).order_by(runs.c.created_at.desc(), runs.c.id.desc())
        if version is not None:
            query = query.where(runs.c.version == version)
        with self.engine.connect() as conn:
            return conn.execute(query).mappings().all()

    def run_page(self, page, version=None):
        metrics = runs.c.report["metrics"]
        query = select(
            runs.c.id, runs.c.version, runs.c.created_at, runs.c.revision,
            metrics["accuracy"].as_float().label("accuracy"),
            metrics["format_compliance"].as_float().label("format_compliance"),
            runs.c.scored.is_not(None).label("scored"),
        ).where(runs.c.task_id == self.task_id)
        if version is not None:
            query = query.where(runs.c.version == version)
        return self.page(query.order_by(runs.c.created_at.desc(), runs.c.id.desc()), page)

    def scored_runs(self):
        query = select(runs.c.id, runs.c.version).where(
            runs.c.task_id == self.task_id, runs.c.scored.is_not(None),
        ).order_by(runs.c.created_at.desc(), runs.c.id.desc())
        with self.engine.connect() as conn:
            return conn.execute(query).mappings().all()

    def pending_review_page(self, page):
        query = select(runs.c.id, runs.c.created_at, runs.c.revision).where(
            runs.c.task_id == self.task_id, runs.c.scored.is_(None),
        ).order_by(runs.c.created_at.desc(), runs.c.id.desc())
        return self.page(query, page)

    def page(self, query, page, size=20):
        with self.engine.connect() as conn:
            count = conn.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
            pages = max(1, (count + size - 1) // size)
            current = min(max(1, page), pages)
            records = conn.execute(query.offset((current - 1) * size).limit(size)).mappings().all()
        return records, {"number": current, "pages": pages, "count": count}

    def submit_review(self, run_id, revision, sheet):
        if self.actor is not None:
            sheet = {**sheet, "reviewer": self.actor}
        with self.engine.begin() as conn:
            entry = self.run(run_id, conn)
            if entry["scored"] is not None or entry["revision"] != revision:
                raise ValueError("评分状态已变化，请重新打开评分页。")
            validate_sheet(entry["report"], sheet, review_cases(entry))
            reviewers = {review["reviewer"].strip().casefold() for review in entry["reviews"]}
            if sheet["reviewer"].strip().casefold() in reviewers:
                raise ValueError("请使用不同的评分人标识。")
            reviews = [*entry["reviews"], sheet]
            scored = None
            if len(reviews) == 3 or (len(reviews) == 2 and not review_disagreements(*reviews)):
                scored = attach_scores(entry["report"], *reviews)
            self.update_reviews(conn, entry, reviews, scored)
            record_audit(conn, self.actor, "review_submitted", self.task_id, run_id=run_id, round=len(reviews))

    def record_scores(self, run_id, first, second, adjudication):
        with self.engine.begin() as conn:
            entry = self.run(run_id, conn)
            reviews = [first, second] + ([adjudication] if adjudication is not None else [])
            if reviews[:len(entry["reviews"])] != entry["reviews"]:
                raise ValueError("导入评分与数据库中已提交的评分不一致。")
            if entry["scored"] is not None:
                if reviews == entry["reviews"]:
                    return entry["scored"]
                raise ValueError("这次评测已经完成评分。")
            scored = attach_scores(entry["report"], first, second, adjudication)
            self.update_reviews(conn, entry, reviews, scored)
            return scored

    def update_reviews(self, conn, entry, reviews, scored):
        result = conn.execute(runs.update().where(
            runs.c.id == entry["id"], runs.c.revision == entry["revision"],
        ).values(reviews=reviews, scored=scored, revision=entry["revision"] + 1))
        if result.rowcount != 1:
            raise ValueError("评分状态已变化，请重新打开评分页。")

    def scored_pair(self, conn, baseline_id, candidate_id):
        candidate = self.run(candidate_id, conn)["scored"]
        baseline = self.run(baseline_id, conn)["scored"] if baseline_id else None
        if candidate is None or (baseline_id and baseline is None):
            raise ValueError("请先完成所选评测的评分。")
        return baseline, candidate

    def compare(self, baseline_id, candidate_id):
        with self.engine.connect() as conn:
            active, revision = self.active_state(conn)
            baseline, candidate = self.scored_pair(conn, baseline_id, candidate_id)
            result = comparison(baseline, candidate) if baseline_id else check_initial_release(candidate)
        return {**result, "active_version": active, "active_revision": revision}

    def publish(self, baseline_id, candidate_id, allow_demo=False, *, expected_revision=None):
        with self.engine.begin() as conn:
            active, revision = self.active_state(conn)
            self.check_release_revision(expected_revision, revision)
            baseline, candidate = self.scored_pair(conn, baseline_id, candidate_id)
            result = check_promotion(baseline, candidate, allow_demo)
            if not result["passed"]:
                return result
            if baseline is None:
                release = candidate["release"]
                if active is not None or release["parent"] is not None:
                    raise ValueError("只有尚未启用的任务可以发布首个版本。")
                if describe_release(self.snapshot(release["version"], conn)) != release:
                    raise ValueError("候选快照与已评分的版本不一致。")
                try:
                    conn.execute(state.insert().values(task_id=self.task_id, active_version=result["candidate"],
                                                      revision=revision + 1))
                except IntegrityError:
                    raise ValueError("该任务已有启用版本，请重新打开门禁页。") from None
            else:
                validate_promotion(baseline, candidate, active, lambda version: describe_release(self.snapshot(version, conn)))
                self.change_active(conn, active, result["candidate"], revision)
            conn.execute(publications.insert().values(
                id=uuid4().hex, task_id=self.task_id, previous=active, active=result["candidate"], created_at=utc_now(),
                baseline_run_id=baseline_id or None, candidate_run_id=candidate_id, report=result,
            ))
            record_audit(conn, self.actor, "version_published", self.task_id, previous=active, version=result["candidate"])
        return {**result, "active_revision": revision + 1}

    @staticmethod
    def check_release_revision(expected, actual):
        if expected is not None and expected != actual:
            raise ValueError("发布状态已变化，请刷新后重试。")

    def change_active(self, conn, expected, version, revision):
        updated = conn.execute(state.update().where(
            state.c.task_id == self.task_id, state.c.active_version == expected, state.c.revision == revision,
        ).values(active_version=version, revision=state.c.revision + 1))
        if updated.rowcount != 1:
            raise ValueError("当前启用版本已变化，请刷新后重试。")

    def rollback_targets(self, active, conn=None):
        if not active:
            return []
        if conn is None:
            with self.engine.connect() as connection:
                return self.rollback_targets(active, connection)
        query = select(publications.c.previous, publications.c.active).where(
            publications.c.task_id == self.task_id,
        ).order_by(publications.c.created_at.desc(), publications.c.id.desc())
        return list(dict.fromkeys(version for pair in conn.execute(query) for version in reversed(pair)
                                  if version and version != active))

    def rollback(self, expected_active, target, reason, *, expected_revision=None):
        reason = reason.strip()
        if not 1 <= len(reason) <= 500:
            raise ValueError("请填写回滚原因，最多 500 个字符。")
        validate_version(target)
        with self.engine.begin() as conn:
            active, revision = self.active_state(conn)
            self.check_release_revision(expected_revision, revision)
            if active is None or active != expected_active:
                raise ValueError("当前启用版本已变化，请刷新后重试。")
            if target not in self.rollback_targets(active, conn):
                raise ValueError("请选择此任务曾启用过的其他版本。")
            self.change_active(conn, active, target, revision)
            record = {"id": uuid4().hex, "task_id": self.task_id, "previous": active, "active": target,
                      "reason": reason, "created_at": utc_now()}
            conn.execute(rollbacks.insert().values(record))
            record_audit(conn, self.actor, "version_rolled_back", self.task_id, previous=active, version=target)
        return {**record, "active_revision": revision + 1}

    def publication(self, event_id):
        if not valid_record_id(event_id):
            raise LookupError("找不到发布记录。")
        with self.engine.connect() as conn:
            query = select(publications).where(publications.c.task_id == self.task_id, publications.c.id == event_id)
            record = conn.execute(query).mappings().one_or_none()
        if record is None:
            raise LookupError("找不到发布记录。")
        return record

    def history(self):
        with self.engine.connect() as conn:
            history = []
            for table, action in ((publications, "publication"), (rollbacks, "rollback")):
                query = select(table).where(table.c.task_id == self.task_id)
                history.extend(dict(record, action=action) for record in conn.execute(query).mappings())
        return sorted(history, key=lambda record: (record["created_at"], record["id"]), reverse=True)
