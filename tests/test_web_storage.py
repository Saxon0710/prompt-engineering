import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from io import BytesIO
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
from uuid import uuid4

from evaluation import evaluate_snapshot
from evaluation_jobs import jobs
from runtime import describe_release, load_snapshot, sha256
from storage import review_cases
from webapp import create_app


class WebStorageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.url = f"sqlite:///{(self.directory / 'workspace.sqlite3').as_posix()}"

    def open_workspace(self, allow_demo=False, adapter=None):
        if hasattr(self, "worker"):
            self.worker.close()
        app = create_app(self.url, allow_demo=allow_demo, adapter=adapter)
        app.testing = True
        self.store = app.extensions["prompt_store"]
        self.worker = app.extensions["evaluation_worker"]
        self.addCleanup(self.store.engine.dispose)
        self.addCleanup(self.worker.close)
        self.client = app.test_client()
        self.assertEqual(self.client.get("/").status_code, 200)

    def post(self, path, data=None):
        with self.client.session_transaction() as session:
            token = session["csrf"]
        target = urlsplit(path)
        if target.path in ("/publish", "/history/rollback"):
            task = parse_qs(target.query).get("task", [self.store.task_id])[0]
            revision = self.store.for_task(task).active_state()[1]
            data = {"expected_revision": revision, **(data or {})}
        return self.client.post(path, data={"csrf": token, **(data or {})})

    def test_draft_can_be_previewed_saved_and_frozen_with_consistent_assets(self):
        self.open_workspace()
        base = "v1.0.0"
        path = f"/versions/{base}/draft"
        snapshot = load_snapshot(base)
        self.assertEqual(self.store.snapshot(base), snapshot)
        form = {
            "version": "v1.2.0", "change": "调整客服规则", "model_name": "offline-demo", "timeout": "5",
            "parameters": '{"temperature": 0}', "system_prompt": "新的系统提示词",
            "user_prompt": snapshot["assets"]["user_prompt"], "ticket": "<script>工单</script>", "revision": "",
        }
        self.assertEqual(self.client.post(path, data=form).status_code, 400)
        preview = self.post(path, {**form, "intent": "preview"}).get_data(as_text=True)
        self.assertIn("系统消息", preview)
        self.assertIn("用户消息", preview)
        self.assertNotIn(form["ticket"], preview)
        self.assertIn("&lt;script&gt;工单&lt;/script&gt;", preview)
        self.assertEqual(self.post(path, {**form, "intent": "save"}).status_code, 303)

        self.open_workspace()
        settings, revision = self.store.draft(base)
        self.assertEqual(settings["system_prompt"], form["system_prompt"])
        self.assertEqual(self.post(path, {**form, "intent": "freeze"}).status_code, 422)
        frozen = self.post(path, {**form, "intent": "freeze", "revision": revision})
        self.assertEqual(frozen.location, "/versions/v1.2.0")
        self.assertIn(form["change"], self.client.get(frozen.location).get_data(as_text=True))
        candidate = self.store.snapshot(form["version"])
        self.assertEqual(candidate["assets"]["system_prompt"], form["system_prompt"])
        self.assertEqual(candidate["assets"]["suite"], snapshot["assets"]["suite"])
        self.assertEqual(self.store.draft(base)[1], "")
        self.assertEqual(self.post(path, {**form, "intent": "freeze"}).status_code, 422)
        self.assertEqual(self.store.snapshot(form["version"]), candidate)

    def evaluate(self, version, task=None):
        path = f"/versions/{version}/evaluate"
        response = self.post(f"{path}?task={task}" if task else path)
        self.assertTrue(response.location.startswith("/jobs/"), response.location)
        job_id = urlsplit(response.location).path.rsplit("/", 1)[-1]
        job = self.wait_for_job(job_id, task=task)
        self.assertEqual(job["status"], "succeeded", job["error"])
        return job["run_id"]

    def wait_for_job(self, job_id, task=None):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            job = self.worker.queue.read(task or self.store.task_id, job_id)
            if job["status"] in {"succeeded", "failed"}:
                return job
            sleep(0.01)
        self.fail(f"评测任务 {job_id} 未结束")

    def review(self, run_id, reviewer, default=2, overrides=None, task=None):
        store = self.store.for_task(task) if task else self.store
        entry = store.run(run_id)
        required = review_cases(entry)
        cases = [case for case in entry["packet"]["cases"] if case["id"] in required]
        data = {"reviewer": reviewer, "revision": entry["revision"]}
        for row, case in enumerate(cases):
            for column, _ in enumerate(entry["packet"]["rubric"]["dimensions"]):
                data[f"score-{row}-{column}"] = (overrides or {}).get(case["id"], default)
        path = f"/reviews/{run_id}"
        return self.post(f"{path}?task={task}" if task else path, data)

    def test_reviews_and_release_survive_restart_and_are_shared_with_cli(self):
        self.open_workspace()
        baseline = self.evaluate("v1.0.0")
        candidate = self.evaluate("v1.1.0")
        form = self.client.get(f"/reviews/{candidate}").get_data(as_text=True)
        self.assertIn("独立盲评", form)
        self.assertNotIn("v1.1.0", form)
        for reviewer in ("甲", "乙"):
            self.assertEqual(self.review(baseline, reviewer, overrides={"E07": 0}).status_code, 303)
        self.assertEqual(self.review(candidate, "甲", overrides={"E07": 1}).status_code, 303)
        self.assertEqual(self.review(candidate, "甲").status_code, 422)
        self.assertEqual(self.review(candidate, "乙").status_code, 303)
        self.assertEqual(review_cases(self.store.run(candidate)), {"E07"})
        self.assertEqual(self.review(candidate, "丙").status_code, 303)
        compare = f"/compare?baseline={baseline}&candidate={candidate}"
        self.assertIn("已通过", self.client.get(compare).get_data(as_text=True))
        publication = {"baseline": baseline, "candidate": candidate}
        self.assertEqual(self.post("/publish", publication).status_code, 303)
        self.assertEqual(self.store.active_version(), "v1.0.0")

        self.open_workspace(allow_demo=True)
        self.assertEqual(self.post("/publish", publication).location, "/history")
        self.assertEqual(self.post("/publish", publication).status_code, 303)
        self.assertEqual(len(self.store.history()), 1)

        self.open_workspace()
        self.assertEqual(self.store.active_version(), "v1.1.0")
        self.assertIn("查看门禁", self.client.get("/history").get_data(as_text=True))
        report = self.client.get(f"/runs/{candidate}/report.json").get_json()
        self.assertEqual(report["metrics"]["human_mean"], 4.0)
        result = subprocess.run(
            [sys.executable, "main.py", "infer", "--ticket", "验证码"],
            cwd=Path(__file__).resolve().parents[1], encoding="utf-8", capture_output=True, check=True,
            env={**os.environ, "PROMPT_DATABASE_URL": self.url, "PYTHONIOENCODING": "utf-8"},
        )
        self.assertEqual(json.loads(result.stdout)["version"], "v1.1.0")

    def test_non_ticket_task_can_publish_its_first_version_independently(self):
        adapter = self.directory / "adapter.py"
        adapter.write_text(
            'import json, sys\nrequest = json.load(sys.stdin)\n'
            'assert request["model"] == "test-summary"\n'
            'assert "九点开会" in request["messages"][1]["content"]\n'
            'print(json.dumps({"result": "九点开会"}))\n', encoding="utf-8",
        )
        self.open_workspace(adapter=adapter)
        task = "meeting-summary"
        task_form = {"id": task, "name": "会议纪要摘要", "description": "提取会议要点",
                     "input_label": "会议纪要", "input_variable": "meeting_notes"}
        legacy_active = self.store.active_version()
        response = self.post("/tasks/new", task_form)
        self.assertEqual(response.location, f"/draft?task={task}")
        self.assertEqual(self.post("/tasks/new", task_form).status_code, 422)
        self.assertIn(task_form["name"], self.client.get("/tasks").get_data(as_text=True))

        scoped = self.store.for_task(task)
        self.assertIsNone(scoped.active_version())
        defaults, revision = scoped.draft("")
        path = response.location
        form = {
            **{key: defaults[key] for key in ("schema", "rubric", "policy")},
            "revision": revision, "version": "v1.0.0", "change": "首个摘要测试版本", "model_name": "test-summary",
            "timeout": "10", "parameters": "{}", "system_prompt": "只提取会议要点。",
            "user_prompt": "请摘要 {{meeting_notes}}", "ticket": "九点开会", "suite": "",
        }
        self.assertIn("九点开会", self.post(path, {**form, "intent": "preview"}).get_data(as_text=True))
        self.assertEqual(self.post(path, {**form, "intent": "freeze"}).status_code, 422)
        self.assertEqual(self.post(path, {**form, "intent": "save", "model_name": ""}).status_code, 303)
        form["revision"] = scoped.draft("")[1]

        sample = {"id": "M01", "input": "九点开会", "expected": {"result": "九点开会"}, "tags": ["会议"],
                  "critical": True, "human_review": True, "basis": "应包含开会时间。"}
        failing = {**sample, "expected": {"result": "十点开会"}}
        bad_form = {**form, "version": "v0.9.0", "suite": json.dumps(failing), "intent": "freeze"}
        self.assertEqual(self.post(path, bad_form).status_code, 303)
        bad_run = self.evaluate("v0.9.0", task)
        for reviewer in ("甲", "乙"):
            self.assertEqual(self.review(bad_run, reviewer, default=0, task=task).status_code, 303)
        publish_url = f"/publish?task={task}"
        self.assertEqual(self.post(publish_url, {"candidate": bad_run}).status_code, 303)
        self.assertIsNone(scoped.active_version())
        self.assertEqual(scoped.history(), [])

        form.update(revision="", suite=json.dumps(sample, ensure_ascii=False), intent="freeze")
        response = self.post(path, form)
        self.assertEqual(response.location, f"/versions/v1.0.0?task={task}")
        release = describe_release(scoped.snapshot("v1.0.0"))
        self.assertEqual(release["input_variable"], "meeting_notes")
        self.assertIsNone(release["parent"])
        self.assertNotEqual(scoped.snapshot("v1.0.0"), self.store.snapshot("v1.0.0"))
        run_id = self.evaluate("v1.0.0", task)
        self.assertEqual(self.client.get(f"/runs/{run_id}").status_code, 404)
        self.assertEqual(self.post(f"/publish", {"candidate": run_id}).status_code, 303)
        for reviewer in ("甲", "乙"):
            self.assertEqual(self.review(run_id, reviewer, task=task).status_code, 303)
        gate = self.client.get(f"/compare?task={task}&candidate={run_id}").get_data(as_text=True)
        self.assertIn("已通过", gate)
        self.assertEqual(self.post(publish_url, {"candidate": run_id}).location, f"/history?task={task}")
        self.assertEqual(self.store.active_version(), legacy_active)
        self.assertEqual(scoped.active_version(), "v1.0.0")
        history = scoped.history()
        self.assertEqual(len(history), 1)
        self.assertIsNone(history[0]["previous"])
        self.assertNotEqual(self.post(publish_url, {"candidate": run_id}).location, f"/history?task={task}")
        self.assertEqual(len(scoped.history()), 1)

        result = subprocess.run(
            [sys.executable, "main.py", "--task", task, "infer", "--input", "九点开会", "--adapter", str(adapter)],
            cwd=Path(__file__).resolve().parents[1], encoding="utf-8", capture_output=True, check=True,
            env={**os.environ, "PROMPT_DATABASE_URL": self.url, "PYTHONIOENCODING": "utf-8"},
        )
        self.assertEqual(json.loads(result.stdout)["result"], {"result": "九点开会"})

    def test_migration_uses_paired_reports_and_updates_only_its_source_version(self):
        adapter = self.directory / "adapter.py"
        adapter.write_text(
            'import json, sys\nrequest = json.load(sys.stdin)\n'
            'assert request["model"] == "new-model"\n'
            'print(json.dumps({"status": "classified", "category": "account"}))\n', encoding="utf-8",
        )
        self.open_workspace(adapter=adapter)
        source = "v1.0.0"
        old_snapshot = self.store.snapshot(source)
        old_run = self.evaluate(source)
        for reviewer in ("甲", "乙"):
            self.assertEqual(self.review(old_run, reviewer).status_code, 303)

        path = f"/versions/{source}/migration"
        self.assertIn("迁移配置", self.client.get(f"/versions/{source}").get_data(as_text=True))
        self.assertEqual(self.client.get(path).status_code, 200)
        settings, _ = self.store.draft(source, migration=True)
        schema = json.loads(settings["schema"])
        schema["description"] = "待迁移的输出约束"
        sample = {"id": "M01", "ticket": "收不到验证码", "expected": {"status": "classified", "category": "account"},
                  "tags": ["账号"], "critical": True, "human_review": True, "basis": "应分到账号类。"}
        form = {
            **{key: settings[key] for key in ("user_prompt", "rubric", "policy")},
            "version": "v2.0.1", "baseline_version": "v2.0.0", "change": "切换模型",
            "system_prompt": "请准确识别账号验证问题。", "model_name": "new-model", "timeout": "5", "parameters": "{}",
            "schema": json.dumps(schema), "suite": json.dumps(sample, ensure_ascii=False), "revision": "",
        }
        self.assertEqual(self.post(path, {**form, "intent": "save"}).location, path)
        form["revision"] = self.store.draft(source, migration=True)[1]
        self.assertEqual(self.store.draft(source)[1], "")

        conflict = self.post(path, {**form, "version": "v1.1.0", "intent": "freeze"})
        self.assertEqual(conflict.status_code, 422)
        with self.assertRaises(LookupError):
            self.store.snapshot("v2.0.0")
        self.assertEqual(self.store.draft(source, migration=True)[1], form["revision"])

        response = self.post(path, {**form, "intent": "freeze"})
        self.assertEqual(response.location, "/versions/v2.0.1")
        self.assertEqual(self.store.active_version(), source)
        reference = self.store.snapshot("v2.0.0")
        candidate = self.store.snapshot("v2.0.1")
        self.assertEqual(reference["assets"]["system_prompt"], old_snapshot["assets"]["system_prompt"])
        self.assertEqual(candidate["assets"]["system_prompt"], form["system_prompt"])
        self.assertEqual(reference["assets"]["schema"], candidate["assets"]["schema"])

        baseline_run = self.evaluate("v2.0.0")
        candidate_run = self.evaluate("v2.0.1")
        for run_id in (baseline_run, candidate_run):
            for reviewer in ("甲", "乙"):
                self.assertEqual(self.review(run_id, reviewer).status_code, 303)

        gate = self.client.get(f"/compare?candidate={candidate_run}").get_data(as_text=True)
        self.assertIn("确认迁移并启用 v2.0.1", gate)
        with self.assertRaisesRegex(ValueError, "配对的迁移基线"):
            self.store.publish(old_run, candidate_run)
        with self.assertRaisesRegex(ValueError, "迁移基线放在基线一栏"):
            self.store.publish(candidate_run, baseline_run)
        self.assertEqual(self.store.active_version(), source)

        publication = {"baseline": baseline_run, "candidate": candidate_run}
        self.assertEqual(self.post("/publish", publication).location, "/history")
        self.assertEqual(self.store.active_version(), "v2.0.1")
        history = self.store.history()
        self.assertEqual(history[0]["previous"], source)
        self.assertEqual(history[0]["report"]["migration"]["baseline_version"], "v2.0.0")
        with self.assertRaisesRegex(ValueError, "启用版本已变化"):
            self.store.publish(baseline_run, candidate_run)
        self.assertEqual(len(self.store.history()), 1)

        next_draft, revision = self.store.draft("v2.0.1")
        self.store.freeze("v2.0.1", revision, {**next_draft, "version": "v2.0.2", "change": "常规更新"})
        next_release = describe_release(self.store.snapshot("v2.0.2"))
        self.assertNotIn("migration", next_release)
        self.assertEqual(next_release["sha256"]["schema"], describe_release(candidate)["sha256"]["schema"])

    def test_rollback_records_reason_and_history_displays_saved_gate(self):
        self.open_workspace(allow_demo=True)
        self.assertEqual(self.store.rollback_targets("v1.0.0"), [])
        baseline, candidate = self.evaluate("v1.0.0"), self.evaluate("v1.1.0")
        for run_id in (baseline, candidate):
            for reviewer in ("甲", "乙"):
                self.assertEqual(self.review(run_id, reviewer).status_code, 303)
        self.assertEqual(self.post("/publish", {"baseline": baseline, "candidate": candidate}).location, "/history")
        publication = self.store.history()[0]
        details_path = f"/history/{publication['id']}"
        history_response = self.client.get("/history").get_data(as_text=True)
        self.assertIn(details_path, history_response)
        self.assertIn("回滚版本", history_response)

        form = {"expected_active": "v1.1.0", "target": "v1.0.0", "reason": "恢复已验证版本"}
        draft, revision = self.store.draft("v1.1.0")
        self.store.freeze("v1.1.0", revision, {**draft, "version": "v1.2.0", "change": "未启用的候选"})
        for invalid in ({"target": "v1.2.0"}, {"reason": " "}, {"expected_active": "v1.0.0"}):
            self.assertEqual(self.post("/history/rollback", {**form, **invalid}).status_code, 422)
        self.assertEqual(self.store.active_version(), "v1.1.0")
        self.assertEqual(len(self.store.history()), 1)

        applied = self.post("/history/rollback", form)
        self.assertEqual(applied.location, "/history")
        self.assertEqual(self.store.active_version(), "v1.0.0")
        rollback, saved_publication = self.store.history()
        self.assertEqual((rollback["action"], rollback["previous"], rollback["active"], rollback["reason"]),
                         ("rollback", "v1.1.0", "v1.0.0", form["reason"]))
        self.assertEqual(saved_publication, publication)
        with patch("storage.comparison", side_effect=AssertionError("historical gate must use its saved snapshot")):
            page = self.client.get(details_path).get_data(as_text=True)
        self.assertIn("发布时的门禁", page)
        self.assertIn("100.0%", page)
        self.assertIn("已通过", page)

        command = [sys.executable, "main.py", "rollback", "v1.1.0", "--from", "v1.0.0", "--reason", "恢复发布版本"]
        cli = subprocess.run(command, cwd=Path(__file__).resolve().parents[1], encoding="utf-8", capture_output=True,
                             check=True, env={**os.environ, "PROMPT_DATABASE_URL": self.url, "PYTHONIOENCODING": "utf-8"})
        self.assertEqual(json.loads(cli.stdout)["active"], "v1.1.0")
        self.assertEqual(self.store.active_version(), "v1.1.0")
        self.assertEqual(len(self.store.history()), 3)

    def test_human_only_first_release_displays_no_automatic_accuracy(self):
        adapter = self.directory / "adapter.py"
        adapter.write_text('import sys\nsys.stdin.read()\nprint(\'{"result": "summary"}\')\n', encoding="utf-8")
        self.open_workspace(adapter=adapter)
        task_id = "summary"
        self.store.create_task({"id": task_id, "name": "摘要", "description": "", "input_label": "原文", "input_variable": "text"})
        scoped = self.store.for_task(task_id)
        settings, revision = scoped.draft("")
        sample = {"id": "S01", "input": "示例文本", "match": "human", "critical": True,
                  "human_review": True, "basis": "核对关键信息。", "tags": []}
        settings.update(
            system_prompt="生成摘要。",
            suite="\n".join(json.dumps({**sample, "id": f"S{index:02}", "critical": index == 1})
                            for index in range(1, 9)),
            model={"name": "test-summary", "parameters": {}, "timeout_seconds": 5, "adapter_sha256": sha256(adapter)},
        )
        with self.assertRaisesRegex(ValueError, "minimum_accuracy 设为 null"):
            scoped.freeze("", revision, settings)
        settings["policy"] = json.dumps({**json.loads(settings["policy"]), "minimum_accuracy": None})
        version = scoped.freeze("", revision, settings)
        low_run = self.evaluate(version, task_id)
        for reviewer in ("甲", "乙"):
            self.assertEqual(self.review(low_run, reviewer, overrides={"S01": 0}, task=task_id).status_code, 303)
        blocked = self.post(f"/publish?task={task_id}", {"candidate": low_run})
        self.assertEqual(blocked.status_code, 303)
        self.assertIsNone(scoped.active_version())
        failed_gate = self.client.get(blocked.location).get_data(as_text=True)
        self.assertIn("候选版本未通过发布门禁", failed_gate)
        self.assertIn("人工关键样本单条最低分 3.50", failed_gate)
        self.assertIn("S01 得分 0.00", failed_gate)

        run = self.evaluate(version, task_id)
        self.assertIn("0 条自动校验样本", self.client.get(f"/runs/{run}?task={task_id}").get_data(as_text=True))
        reports = self.client.get(f"/runs?task={task_id}")
        self.assertEqual(reports.status_code, 200)
        self.assertIn("—", reports.get_data(as_text=True))
        review = self.client.get(f"/reviews/{run}?task={task_id}").get_data(as_text=True)
        self.assertIn("核对关键信息。", review)
        self.assertNotIn("标准答案", review)
        for reviewer in ("甲", "乙"):
            self.assertEqual(self.review(run, reviewer, task=task_id).status_code, 303)
        gate = self.client.get(f"/compare?task={task_id}&candidate={run}").get_data(as_text=True)
        self.assertIn("未设置", gate)
        self.assertIn("已通过", gate)
        self.assertEqual(self.post(f"/publish?task={task_id}", {"candidate": run}).location, f"/history?task={task_id}")
        self.assertEqual(scoped.active_version(), version)

    def test_stale_publish_and_rollback_forms_are_rejected_after_version_cycles(self):
        self.open_workspace(allow_demo=True)
        baseline, candidate = self.evaluate("v1.0.0"), self.evaluate("v1.1.0")
        for run_id in (baseline, candidate):
            for reviewer in ("甲", "乙"):
                self.assertEqual(self.review(run_id, reviewer).status_code, 303)

        comparison = f"/compare?baseline={baseline}&candidate={candidate}"
        rollback = "/history/rollback"

        def revision(path):
            page = self.client.get(path).get_data(as_text=True)
            field = re.search(r'name="expected_revision" value="(\d+)"', page)
            self.assertIsNotNone(field)
            return int(field[1])

        publish_form = {"baseline": baseline, "candidate": candidate, "expected_revision": revision(comparison)}
        self.assertEqual(self.post("/publish", publish_form).location, "/history")
        rollback_form = {"expected_active": "v1.1.0", "target": "v1.0.0", "reason": "恢复原版本",
                         "expected_revision": revision(rollback)}
        self.assertEqual(self.post(rollback, rollback_form).location, "/history")

        rejected = self.post("/publish", publish_form)
        self.assertIn("发布状态已变化", self.client.get(rejected.location).get_data(as_text=True))
        self.assertEqual(self.store.active_state(), ("v1.0.0", 2))
        self.assertEqual(len(self.store.history()), 2)

        self.assertEqual(self.post("/publish", {**publish_form, "expected_revision": revision(comparison)}).location,
                         "/history")
        rejected = self.post(rollback, rollback_form)
        self.assertEqual(rejected.status_code, 422)
        self.assertIn("发布状态已变化", rejected.get_data(as_text=True))
        self.assertEqual(self.store.active_state(), ("v1.1.0", 3))
        self.assertEqual(len(self.store.history()), 3)

    def test_suite_import_checks_physical_lines_and_preserves_unsubmitted_draft(self):
        self.open_workspace()
        task_id = "import-suite"
        self.store.create_task({"id": task_id, "name": "导入测试", "description": "", "input_label": "原文", "input_variable": "text"})
        scoped = self.store.for_task(task_id)
        settings, _ = scoped.draft("")
        path = f"/draft?task={task_id}"
        form = {
            **{key: settings[key] for key in ("schema", "rubric", "policy", "user_prompt", "version", "change")},
            "system_prompt": "保留正在编辑的提示词。", "model_name": "", "timeout": "30", "parameters": "{}",
        }
        example = self.post(path, {**form, "intent": "example_suite"}).get_data(as_text=True)
        self.assertIn("已填入示例", example)
        sample = {"id": "S01", "input": "会议纪要内容", "expected": {"result": "确认交付"}, "tags": ["会议"],
                  "critical": False, "human_review": True, "basis": "按原文核对。"}
        line = json.dumps(sample, ensure_ascii=False)

        syntax = self.post(path, {**form, "intent": "check_suite", "suite": line + "\n\n{"})
        self.assertEqual(syntax.status_code, 422)
        self.assertIn("第 3 行第 2 列", syntax.get_data(as_text=True))
        duplicate = self.post(path, {**form, "intent": "check_suite", "suite": line + "\r\n\r\n" + line})
        self.assertEqual(duplicate.status_code, 422)
        self.assertIn("请检查评测集第 3 行", duplicate.get_data(as_text=True))
        self.assertIn("样本 ID 重复", duplicate.get_data(as_text=True))

        invalid_file = self.post(path, {**form, "intent": "import_suite", "suite_file": (BytesIO(b"\xff"), "bad.jsonl")})
        self.assertEqual(invalid_file.status_code, 422)
        self.assertIn("UTF-8", invalid_file.get_data(as_text=True))
        imported = self.post(path, {**form, "intent": "import_suite", "suite_file": (BytesIO(line.encode("utf-8-sig")), "suite.jsonl")})
        html = imported.get_data(as_text=True)
        self.assertEqual(imported.status_code, 200)
        self.assertIn("校验通过，共 1 条样本", html)
        self.assertIn(sample["input"], html)
        self.assertIn(form["system_prompt"], html)
        self.assertEqual(scoped.draft("")[0]["suite"], "")
        self.assertEqual(self.post(path, {**form, "intent": "save", "suite": line}).status_code, 303)
        self.assertEqual(scoped.draft("")[0]["suite"], line)

    def test_background_evaluation_exposes_progress_and_reruns_failed_job(self):
        self.open_workspace()
        started, unblock = Event(), Event()

        def simulated_failure(snapshot, adapter, *, progress):
            progress(1, 2)
            started.set()
            unblock.wait(5)
            raise ValueError("模拟评测失败")

        with patch("evaluation_jobs.evaluate_snapshot", side_effect=simulated_failure):
            response = self.post("/versions/v1.0.0/evaluate")
            self.assertEqual(response.status_code, 303)
            job_id = response.location.rsplit("/", 1)[-1]
            try:
                self.assertTrue(started.wait(3))
                progress = self.client.get(response.location).get_data(as_text=True)
                self.assertIn("已完成 1 / 2 条样本", progress)
                self.assertIn('http-equiv="refresh"', progress)
            finally:
                unblock.set()
            failed = self.wait_for_job(job_id)
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["error"], "模拟评测失败")
            self.assertEqual(self.store.list_runs(), [])

        retry_path = f"/jobs/{job_id}/retry"
        retry = self.post(retry_path)
        self.assertEqual(retry.status_code, 303)
        self.assertEqual(self.post(retry_path).location, retry.location)
        retry_job = self.wait_for_job(retry.location.rsplit("/", 1)[-1])
        self.assertEqual(retry_job["status"], "succeeded")
        self.assertEqual(retry_job["completed"], retry_job["total"])
        self.assertIn("查看评测报告", self.client.get(retry.location).get_data(as_text=True))
        self.assertEqual(len(self.store.list_runs()), 1)

    def test_worker_resumes_queued_jobs_and_marks_interrupted_jobs_failed(self):
        self.open_workspace()
        self.worker.close()
        queue = self.worker.queue
        interrupted = queue.enqueue(self.store.task_id, "v1.0.0", "offline-demo")
        pending = queue.enqueue(self.store.task_id, "v1.0.0", "offline-demo")
        with self.store.engine.begin() as connection:
            connection.execute(jobs.update().where(jobs.c.id == interrupted).values(
                status="running", lease_token=uuid4().hex, lease_until=0,
            ))
        self.open_workspace()
        self.assertEqual(self.wait_for_job(interrupted)["status"], "failed")
        self.assertEqual(self.wait_for_job(pending)["status"], "succeeded")
        self.assertEqual(len(self.store.list_runs()), 1)

    def test_in_memory_sqlite_shares_background_job_with_web(self):
        self.url = "sqlite:///:memory:"
        self.open_workspace()
        run_id = self.evaluate("v1.0.0")
        self.assertEqual(self.store.run(run_id)["version"], "v1.0.0")

    def test_report_list_paginates_without_loading_full_reports(self):
        self.open_workspace()
        run, packet, _ = evaluate_snapshot(self.store.snapshot("v1.0.0"))
        identifiers = [uuid4().hex for _ in range(21)]
        for index, identifier in enumerate(identifiers):
            self.store.save_run({**run, "packet_id": identifier, "evaluated_at_utc": f"2026-01-01T00:00:{index:02d}+00:00"},
                                {**packet, "packet_id": identifier})
        first, pagination = self.store.run_page(1)
        self.assertEqual(len(first), 20)
        self.assertEqual(pagination, {"number": 1, "pages": 2, "count": 21})
        self.assertNotIn("report", first[0])
        self.assertNotIn("packet", first[0])
        second = self.client.get("/runs?page=2").get_data(as_text=True)
        self.assertIn(identifiers[0], second)
        self.assertNotIn(identifiers[-1], second)
        self.assertIn("上一页", second)
        self.assertIn("下一页", self.client.get("/versions/v1.0.0").get_data(as_text=True))

    def test_team_permissions_bind_reviews_and_audit_releases(self):
        self.open_workspace(allow_demo=True)
        app = self.client.application
        team = app.extensions["team_accounts"]
        password = "test passphrase for team flow"
        team.create("owner", password, "admin")
        self.assertEqual(self.client.get("/").location, "/login")
        self.assertEqual(self.client.get("/runs").location, "/login")

        def login(username):
            self.client = app.test_client()
            self.assertEqual(self.client.get("/login").status_code, 200)
            response = self.post("/login", {"username": username, "password": password})
            self.assertEqual(response.status_code, 303)
            self.assertEqual(self.client.get(response.location).status_code, 200)
            return self.client

        admin = login("owner")
        for username, role in (("editor", "editor"), ("review-a", "reviewer"), ("review-b", "reviewer"), ("publisher", "publisher")):
            response = self.post("/admin/accounts", {"username": username, "password": password, "role": role})
            self.assertEqual(response.location, "/admin/accounts")

        login("editor")
        baseline, candidate = self.evaluate("v1.0.0"), self.evaluate("v1.1.0")
        decisions = {"baseline": baseline, "candidate": candidate}
        self.assertEqual(self.post("/publish", decisions).status_code, 403)
        self.assertEqual(self.client.get("/admin/audit").status_code, 403)
        self.assertEqual(self.client.get(f"/reviews/{candidate}").status_code, 403)

        login("review-a")
        queue = self.client.get("/reviews").get_data(as_text=True)
        self.assertIn(candidate[:8], queue)
        self.assertNotIn("v1.1.0", queue)
        self.assertEqual(self.client.get(f"/runs/{candidate}/report.json").status_code, 403)
        for run_id in (baseline, candidate):
            self.assertEqual(self.review(run_id, "spoofed-name").status_code, 303)
            self.assertEqual(self.review(run_id, "other-name").status_code, 303)
            self.assertEqual([sheet["reviewer"] for sheet in self.store.run(run_id)["reviews"]], ["review-a"])
        login("review-b")
        for run_id in (baseline, candidate):
            self.assertEqual(self.review(run_id, "spoofed-name").status_code, 303)

        publisher = login("publisher")
        self.assertEqual(self.post("/versions/v1.1.0/evaluate").status_code, 403)
        self.assertEqual(self.post("/publish", decisions).location, "/history")
        self.assertEqual(self.post("/history/rollback", {
            "expected_active": "v1.1.0", "target": "v1.0.0", "reason": "审计回滚",
        }).location, "/history")
        self.client = admin
        page = self.client.get("/admin/audit").get_data(as_text=True)
        for text in ("提交评分", "启用版本", "回滚版本", "review-a", "publisher"):
            self.assertIn(text, page)
        self.assertNotIn(password, page)
        self.assertEqual(self.post("/admin/accounts/publisher/status", {"active": "false"}).location, "/admin/accounts")
        self.assertEqual(publisher.get("/history").location, "/login")

        cli = subprocess.run([sys.executable, "main.py", "rollback", "v1.1.0", "--from", "v1.0.0", "--reason", "无账号"],
                             cwd=Path(__file__).resolve().parents[1], encoding="utf-8", capture_output=True,
                             env={**os.environ, "PROMPT_DATABASE_URL": self.url, "PYTHONIOENCODING": "utf-8"})
        self.assertEqual(cli.returncode, 2)
        self.assertIn("--user", cli.stderr)
        self.assertEqual(self.store.active_version(), "v1.0.0")

    def test_legacy_workspace_preserves_versions_drafts_reviews_and_history(self):
        first_run, second_run, event_id = "a" * 32, "b" * 32, "c" * 32
        draft = {"system_prompt": "旧草稿内容"}
        report = {"packet_id": second_run, "metrics": {"accuracy": 1.0}}
        reviews = [{"reviewer": "甲"}, {"reviewer": "乙"}]
        timestamp = "2026-01-01T00:00:00+00:00"
        with closing(sqlite3.connect(self.directory / "workspace.sqlite3")) as legacy:
            legacy.executescript("""
                CREATE TABLE prompt_versions (version TEXT PRIMARY KEY, snapshot JSON);
                CREATE TABLE prompt_drafts (base_version TEXT PRIMARY KEY, revision TEXT, settings JSON);
                CREATE TABLE prompt_runs (id TEXT PRIMARY KEY, version TEXT, report JSON, packet JSON,
                    reviews JSON, scored JSON, revision INTEGER, created_at TEXT);
                CREATE TABLE prompt_state (id INTEGER PRIMARY KEY, active_version TEXT);
                CREATE TABLE prompt_publications (id TEXT PRIMARY KEY, previous TEXT, active TEXT,
                    baseline_run_id TEXT, candidate_run_id TEXT, report JSON, created_at TEXT);
            """)
            for version in ("v1.0.0", "v1.1.0"):
                legacy.execute("INSERT INTO prompt_versions VALUES (?, ?)", (version, json.dumps(load_snapshot(version))))
            legacy.execute("INSERT INTO prompt_drafts VALUES ('v1.1.0', 'legacy-revision', ?)", (json.dumps(draft),))
            legacy.execute("INSERT INTO prompt_state VALUES (1, 'v1.1.0')")
            legacy.executemany("INSERT INTO prompt_runs VALUES (?, ?, ?, '{}', ?, ?, 2, ?)", [
                (first_run, "v1.0.0", "{}", "[]", None, timestamp),
                (second_run, "v1.1.0", json.dumps(report), json.dumps(reviews), json.dumps(report), timestamp),
            ])
            legacy.execute("INSERT INTO prompt_publications VALUES (?, 'v1.0.0', 'v1.1.0', ?, ?, '{}', ?)",
                           (event_id, first_run, second_run, timestamp))
            legacy.commit()

        self.open_workspace()
        self.assertEqual(self.store.active_version(), "v1.1.0")
        self.assertEqual(self.store.draft("v1.1.0"), (draft, "legacy-revision"))
        self.assertEqual(self.store.run(second_run)["scored"], report)
        self.assertEqual(self.store.run(second_run)["reviews"], reviews)
        self.assertEqual(self.store.history()[0]["candidate_run_id"], second_run)
        self.open_workspace()
        self.assertEqual(len(self.store.list_runs()), 2)
        self.assertEqual(len(self.store.history()), 1)
