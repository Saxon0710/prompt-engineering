"""Persistent evaluation queue and local background worker."""

import logging
from threading import Event, Thread
from time import time
from uuid import uuid4

from jsonschema.exceptions import SchemaError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from evaluation import evaluate_snapshot
from runtime import backend_id, describe_release, sha256
from storage import jobs, record_audit, utc_now, valid_record_id
LEASE_SECONDS = 60
logger = logging.getLogger(__name__)


class EvaluationQueue:
    def __init__(self, catalog):
        self.catalog = catalog
        self.engine = catalog.engine

    def enqueue(self, task_id, version, backend_key, retry_of=None, *, actor=None):
        job_id = uuid4().hex
        try:
            with self.engine.begin() as conn:
                conn.execute(jobs.insert().values(
                    id=job_id, task_id=task_id, version=version, backend_key=backend_key, status="queued",
                    completed=0, retry_of=retry_of, created_at=utc_now(),
                ))
                record_audit(conn, actor, "evaluation_queued", task_id, version=version, job_id=job_id, retry_of=retry_of)
        except IntegrityError:
            if retry_of:
                with self.engine.connect() as conn:
                    existing = conn.scalar(select(jobs.c.id).where(jobs.c.task_id == task_id, jobs.c.retry_of == retry_of))
                if existing:
                    return existing
            raise
        return job_id

    def read(self, task_id, job_id):
        if not valid_record_id(job_id):
            raise LookupError("找不到评测任务。")
        query = select(jobs).where(jobs.c.task_id == task_id, jobs.c.id == job_id)
        with self.engine.begin() as conn:
            job = conn.execute(query).mappings().one_or_none()
            if job is not None and job["status"] == "running" and job["lease_until"] <= int(time()):
                conn.execute(self.expire(int(time())).where(jobs.c.task_id == task_id, jobs.c.id == job_id))
                job = conn.execute(query).mappings().one()
        if job is None:
            raise LookupError("找不到评测任务。")
        return job

    def list_page(self, store, page):
        query = select(jobs).where(jobs.c.task_id == store.task_id).order_by(jobs.c.created_at.desc(), jobs.c.id.desc())
        return store.page(query, page)

    def expire(self, now):
        return jobs.update().where(jobs.c.status == "running", jobs.c.lease_until <= now).values(
            status="failed", error="评测进程中断，可以重试。", finished_at=utc_now(), lease_token=None, lease_until=None,
        )

    def claim(self, backend_keys):
        now = int(time())
        with self.engine.begin() as conn:
            conn.execute(self.expire(now))
            candidate = conn.execute(select(jobs).where(
                jobs.c.status == "queued", jobs.c.backend_key.in_(backend_keys),
            ).order_by(jobs.c.created_at, jobs.c.id).limit(1)).mappings().one_or_none()
            if candidate is None:
                return None
            token = uuid4().hex
            updated = conn.execute(jobs.update().where(jobs.c.id == candidate["id"], jobs.c.status == "queued").values(
                status="running", lease_token=token, lease_until=now + LEASE_SECONDS,
            ))
            if updated.rowcount == 1:
                return dict(candidate, lease_token=token)
        return None

    def update_claimed(self, job):
        return jobs.update().where(jobs.c.id == job["id"], jobs.c.status == "running",
                                   jobs.c.lease_token == job["lease_token"], jobs.c.lease_until > int(time()))

    def renew(self, job, **values):
        with self.engine.begin() as conn:
            updated = conn.execute(self.update_claimed(job).values(lease_until=int(time()) + LEASE_SECONDS, **values))
            return updated.rowcount == 1

    def complete(self, job, store, run, packet):
        with self.engine.begin() as conn:
            store.save_run(run, packet, conn)
            updated = conn.execute(self.update_claimed(job).values(
                status="succeeded", run_id=run["packet_id"], finished_at=utc_now(), lease_token=None, lease_until=None,
            ))
            if updated.rowcount != 1:
                raise ValueError("评测执行已中断，请重试。")

    def fail(self, job, message):
        with self.engine.begin() as conn:
            conn.execute(self.update_claimed(job).values(
                status="failed", error=message, finished_at=utc_now(), lease_token=None, lease_until=None,
            ))


class EvaluationWorker:
    def __init__(self, catalog, adapter):
        self.catalog = catalog
        self.queue = EvaluationQueue(catalog)
        self.adapter = adapter
        self.backend_keys = ["offline-demo"]
        if adapter is not None:
            self.backend_keys.append(sha256(adapter))
        self.stopped = Event()
        self.ready = Event()
        self.thread = Thread(target=self.work, name="prompt-evaluation", daemon=True)

    def start(self):
        self.thread.start()

    def close(self):
        self.stopped.set()
        self.ready.set()
        self.thread.join(timeout=5)

    def submit(self, store, version, retry_of=None):
        release = describe_release(store.snapshot(version))
        model_adapter = None if release["model"]["name"] == "offline-demo" else self.adapter
        backend = backend_id(release, model_adapter)
        key = "offline-demo" if model_adapter is None else backend["sha256"]
        if model_adapter is not None:
            self.backend_keys = ["offline-demo", key]
        job_id = self.queue.enqueue(store.task_id, version, key, retry_of, actor=store.actor)
        self.ready.set()
        return job_id

    def work(self):
        while not self.stopped.is_set():
            try:
                job = self.queue.claim(self.backend_keys)
                if job is not None:
                    self.execute(job)
                    continue
            except SQLAlchemyError as error:
                logger.error("Evaluation queue operation failed: %s", type(error).__name__)
            self.ready.wait(1)
            self.ready.clear()

    def execute(self, job):
        finished = Event()
        heartbeat = Thread(target=self.maintain_lease, args=(job, finished), daemon=True)
        heartbeat.start()

        def progress(completed, total):
            if not self.queue.renew(job, completed=completed, total=total):
                raise ValueError("评测执行已中断，请重试。")

        try:
            store = self.catalog.for_task(job["task_id"])
            adapter = None if job["backend_key"] == "offline-demo" else self.adapter
            run, packet, _ = evaluate_snapshot(store.snapshot(job["version"]), adapter, progress=progress)
            self.queue.complete(job, store, run, packet)
        except SchemaError as error:
            self.queue.fail(job, f"输出约束无效。{error.message}")
        except (ValueError, LookupError, OSError) as error:
            self.queue.fail(job, str(error))
        except Exception as error:
            logger.error("Evaluation worker failed: %s", type(error).__name__)
            self.queue.fail(job, "后台评测失败，请重试。")
        finally:
            finished.set()
            heartbeat.join(timeout=5)

    def maintain_lease(self, job, finished):
        while not finished.wait(5):
            try:
                if not self.queue.renew(job):
                    return
            except SQLAlchemyError as error:
                logger.error("Evaluation lease update failed: %s", type(error).__name__)
