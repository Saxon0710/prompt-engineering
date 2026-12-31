import json
import os
import subprocess
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path

from sqlalchemy import select

from data_archive import export_archive, import_archive, load_archive
from evaluation import evaluate_snapshot
from evaluation_jobs import EvaluationQueue
from storage import SCHEMA_MIGRATIONS, Store, schema_versions, utc_now
from team_access import TeamAccounts
from webapp import create_app


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def store(self, name, *, bootstrap=True):
        store = Store(f"sqlite:///{(self.directory / (name + '.sqlite3')).as_posix()}")
        self.addCleanup(store.engine.dispose)
        store.initialize(bootstrap=bootstrap)
        return store

    def test_workspace_archive_preserves_history_and_does_not_restart_interrupted_jobs(self):
        source, target = self.store("source"), self.store("target", bootstrap=False)
        run_ids = []
        for version in ("v1.0.0", "v1.1.0"):
            run, packet, template = evaluate_snapshot(source.snapshot(version))
            source.save_run(run, packet)
            scores = {case: {dimension: 2 for dimension in values} for case, values in template["scores"].items()}
            first = {**template, "reviewer": "A", "scores": scores}
            source.record_scores(run["packet_id"], first, {**first, "reviewer": "B"}, None)
            run_ids.append(run["packet_id"])
        self.assertTrue(source.publish(*run_ids, allow_demo=True)["passed"])
        source.rollback("v1.1.0", "v1.0.0", "恢复原版本")
        draft, revision = source.draft("v1.0.0", migration=True)
        source.save_draft("v1.0.0", revision, draft, migration=True)
        queue = EvaluationQueue(source)
        first_job = queue.enqueue(source.task_id, "v1.0.0", "offline-demo")
        queue.fail(queue.claim(["offline-demo"]), "失败示例")
        retry = queue.enqueue(source.task_id, "v1.0.0", "offline-demo", retry_of=first_job)

        archive = load_archive(json.dumps(export_archive(source), ensure_ascii=False).encode("utf-8"))
        self.assertEqual(import_archive(target, archive, "workspace"), [source.task_id])
        self.assertEqual(target.active_state(), ("v1.0.0", 2))
        self.assertEqual(target.active_state(), source.active_state())
        self.assertEqual(target.snapshot("v1.1.0"), source.snapshot("v1.1.0"))
        self.assertEqual(target.history(), source.history())
        self.assertEqual(target.draft("v1.0.0", migration=True), source.draft("v1.0.0", migration=True))
        self.assertEqual(target.run(run_ids[1])["scored"], source.run(run_ids[1])["scored"])
        restored_job = EvaluationQueue(target).read(target.task_id, retry)
        self.assertEqual((restored_job["status"], restored_job["retry_of"]), ("failed", first_job))
        self.assertEqual(queue.read(source.task_id, retry)["status"], "queued")
        with self.assertRaisesRegex(ValueError, "空数据库"):
            import_archive(target, archive, "workspace")
        self.assertEqual(target.history(), source.history())

    def test_task_import_is_scoped_and_cannot_replace_an_existing_task(self):
        source = self.store("source")
        task = {"id": "summary", "name": "摘要", "description": "", "input_label": "原文", "input_variable": "notes"}
        source.create_task(task)
        scoped = source.for_task(task["id"])
        settings, revision = scoped.draft("")
        scoped.save_draft("", revision, {**settings, "system_prompt": "请生成摘要。"})

        source_app = create_app(source.engine.url)
        self.addCleanup(source_app.extensions["prompt_store"].engine.dispose)
        self.addCleanup(source_app.extensions["evaluation_worker"].close)
        exported = source_app.test_client().get("/tasks/export?task=summary")
        self.assertEqual(exported.status_code, 200)
        self.assertIn("summary-archive.json", exported.headers["Content-Disposition"])
        archive = exported.get_json()
        self.assertEqual(archive["data"]["tasks"], [task])

        target = self.store("target")
        target_app = create_app(target.engine.url)
        self.addCleanup(target_app.extensions["prompt_store"].engine.dispose)
        self.addCleanup(target_app.extensions["evaluation_worker"].close)
        client = target_app.test_client()
        client.get("/tasks/import")
        with client.session_transaction() as session:
            token = session["csrf"]

        def submit(data):
            return client.post("/tasks/import", data={"csrf": token, "archive": (BytesIO(data), "task.json")})

        archive["data"]["drafts"][0]["task_id"] = "customer-support"
        self.assertEqual(submit(json.dumps(archive).encode()).status_code, 422)
        with self.assertRaises(LookupError):
            target.for_task(task["id"])

        self.assertEqual(submit(exported.data).location, "/?task=summary")
        self.assertEqual(target.for_task(task["id"]).draft(""), scoped.draft(""))
        self.assertEqual(submit(exported.data).status_code, 422)
        self.assertEqual(len(target.list_tasks()), 2)

    def test_schema_upgrade_tracks_order_and_rejects_newer_versions(self):
        store = self.store("ledger")
        with store.engine.connect() as connection:
            rows = connection.execute(select(schema_versions).order_by(schema_versions.c.version)).all()
        self.assertEqual([row.version for row in rows], list(range(1, len(SCHEMA_MIGRATIONS) + 1)))
        self.assertEqual(store.initialize(), len(SCHEMA_MIGRATIONS))
        with store.engine.begin() as connection:
            self.assertEqual(connection.execute(select(schema_versions).order_by(schema_versions.c.version)).all(), rows)
            connection.execute(schema_versions.insert().values(version=len(SCHEMA_MIGRATIONS) + 1, applied_at=utc_now()))
        with self.assertRaisesRegex(ValueError, "数据库结构版本"):
            store.initialize()

    def test_cli_restores_a_backup_into_a_fresh_database(self):
        source = self.store("source")
        target_url = f"sqlite:///{(self.directory / 'restored.sqlite3').as_posix()}"
        archive = self.directory / "workspace.json"

        def execute(command, url):
            result = subprocess.run(
                [sys.executable, "main.py", command, str(archive)], cwd=Path(__file__).resolve().parents[1],
                encoding="utf-8", capture_output=True, check=True,
                env={**os.environ, "PROMPT_DATABASE_URL": str(url), "PYTHONIOENCODING": "utf-8"},
            )
            return json.loads(result.stdout)

        self.assertEqual(execute("backup", source.engine.url)["scope"], "workspace")
        self.assertEqual(execute("restore", target_url)["tasks"], [source.task_id])
        restored = self.store("restored")
        self.assertEqual(restored.active_version(), source.active_version())

    def test_schema_upgrade_adds_release_revision_to_existing_state(self):
        store = self.store("before-release-revision")
        with store.engine.begin() as connection:
            connection.exec_driver_sql("ALTER TABLE prompt_task_state DROP COLUMN revision")
            connection.execute(schema_versions.delete().where(schema_versions.c.version == 6))
        self.assertEqual(store.initialize(), len(SCHEMA_MIGRATIONS))
        self.assertEqual(store.active_state(), ("v1.0.0", 0))
        self.assertEqual(store.initialize(), len(SCHEMA_MIGRATIONS))

    def test_workspace_archives_keep_accounts_while_task_archives_omit_them(self):
        source, target = self.store("source"), self.store("target", bootstrap=False)
        team = TeamAccounts(source)
        password = "backup test passphrase"
        team.create("owner", password, "admin")
        task_archive = export_archive(source, source.task_id)
        self.assertNotIn("accounts", task_archive["data"])
        self.assertNotIn("audit_events", task_archive["data"])
        archive = export_archive(source)
        self.assertNotIn(password, json.dumps(archive))
        import_archive(target, archive, "workspace")
        self.assertIsNotNone(TeamAccounts(target).authenticate("owner", password))
        self.assertEqual(TeamAccounts(target).audit_page(1)[0][0]["action"], "account_created")
        data = {**archive["data"], "state": [{key: value for key, value in row.items() if key != "revision"}
                                              for row in archive["data"]["state"]]}
        for version in (1, 2):
            with self.subTest(version=version):
                legacy = self.store(f"legacy-v{version}", bootstrap=False)
                legacy_data = ({key: rows for key, rows in data.items() if key not in {"accounts", "audit_events"}}
                               if version == 1 else data)
                import_archive(legacy, {**archive, "format_version": version, "data": legacy_data}, "workspace")
                self.assertEqual(TeamAccounts(legacy).enabled(), version == 2)
                self.assertEqual(legacy.active_state(), (source.active_version(), 0))
