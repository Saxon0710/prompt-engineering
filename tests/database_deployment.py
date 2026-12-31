"""Run against two disposable empty databases provided by CI."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from sqlalchemy import inspect

from evaluation import evaluate_snapshot, write_json
from storage import SCHEMA_MIGRATIONS, Store
from webapp import create_app


ROOT = Path(__file__).resolve().parents[1]
SCHEMA_5_FIXTURE = Path(__file__).with_name("fixtures") / "schema-5.zip"


class DatabaseDeploymentTests(unittest.TestCase):
    def cli(self, url, *arguments, cwd=ROOT):
        result = subprocess.run(
            [sys.executable, "main.py", *map(str, arguments)], cwd=cwd, timeout=30,
            env={**os.environ, "PROMPT_DATABASE_URL": url, "PYTHONIOENCODING": "utf-8"},
            capture_output=True, encoding="utf-8",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_legacy_upgrade_and_workspace_round_trip(self):
        source_url = os.environ["PROMPT_CI_DATABASE_SOURCE"]
        target_url = os.environ["PROMPT_CI_DATABASE_RESTORE"]
        source, target = Store(source_url), Store(target_url)
        self.addCleanup(source.engine.dispose)
        self.addCleanup(target.engine.dispose)
        self.assertNotEqual(source.engine.url, target.engine.url)
        for store in (source, target):
            self.assertFalse(inspect(store.engine).get_table_names(), "Use an empty test database.")

        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            legacy = work / "legacy"
            with ZipFile(SCHEMA_5_FIXTURE) as previous:
                previous.extractall(legacy)
            self.assertEqual(self.cli(source_url, "db-upgrade", cwd=legacy)["schema_version"], 5)
            self.assertEqual(self.cli(source_url, "db-upgrade")["schema_version"], len(SCHEMA_MIGRATIONS))
            self.assertEqual(source.active_state(), ("v1.0.0", 0))

            report_paths = []
            for version in ("v1.0.0", "v1.1.0"):
                run, packet, template = evaluate_snapshot(source.snapshot(version))
                source.save_run(run, packet)
                first = {**template, "reviewer": "A", "scores": {
                    case_id: dict.fromkeys(dimensions, 2) for case_id, dimensions in template["scores"].items()
                }}
                scored = source.record_scores(run["packet_id"], first, {**first, "reviewer": "B"}, None)
                path = work / f"{version}.json"
                write_json(path, scored)
                report_paths.append(path)

            comparison = self.cli(source_url, "compare", *report_paths)
            self.assertTrue(comparison["passed"])
            publication = self.cli(source_url, "promote", *report_paths, "--allow-demo",
                                   "--expected-revision", comparison["active_revision"])
            self.assertEqual(publication["active_revision"], 1)

            backup, restored = work / "source.json", work / "restored.json"
            self.assertEqual(self.cli(source_url, "backup", backup)["scope"], "workspace")
            self.assertEqual(self.cli(target_url, "restore", backup)["tasks"], [source.task_id])
            self.assertEqual(self.cli(target_url, "backup", restored)["scope"], "workspace")
            self.assertEqual(json.loads(backup.read_text(encoding="utf-8"))["data"],
                             json.loads(restored.read_text(encoding="utf-8"))["data"])
            self.assertEqual(target.active_state(), ("v1.1.0", 1))
            self.assertEqual(self.cli(target_url, "infer", "--input", "收到验证码")["version"], "v1.1.0")

            app = create_app(target_url)
            self.addCleanup(app.extensions["prompt_store"].engine.dispose)
            self.addCleanup(app.extensions["evaluation_worker"].close)
            self.assertEqual(app.test_client().get("/tasks").status_code, 200)
