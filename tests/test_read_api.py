import json
import tempfile
import unittest
from pathlib import Path

from evaluation import evaluate_snapshot
from runtime import sha256
from webapp import create_app


TASKS = "/v1/tasks"
SUPPORT = f"{TASKS}/customer-support"
VERSIONS = f"{SUPPORT}/promptVersions"
RUNS = f"{VERSIONS}/v1-1-0/evaluationRuns"
PASSWORD = "read API test passphrase"


class ReadApiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        database = self.directory / "read-api.sqlite3"
        self.app = create_app(f"sqlite:///{database.as_posix()}")
        self.app.testing = True
        self.store = self.app.extensions["prompt_store"]
        self.team = self.app.extensions["team_accounts"]
        self.addCleanup(self.store.engine.dispose)
        self.addCleanup(self.app.extensions["evaluation_worker"].close)
        self.team.create("api-admin", PASSWORD, "admin")
        self.client = self.login("api-admin")

    def login(self, username):
        client = self.app.test_client()
        self.assertEqual(client.get("/login").status_code, 200)
        with client.session_transaction() as session:
            csrf = session["csrf"]
        response = client.post("/login", data={"username": username, "password": PASSWORD, "csrf": csrf})
        self.assertEqual(response.status_code, 303)
        return client

    def assert_api_error(self, response, code, status, reason):
        self.assertEqual(response.status_code, code)
        error = response.get_json()["error"]
        self.assertEqual((error["code"], error["status"], error["details"][0]["reason"]), (code, status, reason))
        self.assertEqual(error["details"][0]["@type"], "type.googleapis.com/google.rpc.ErrorInfo")

    def save_run(self, store, version, *, adapter=None, create_time=None):
        run, packet, template = evaluate_snapshot(store.snapshot(version), adapter)
        if create_time is not None:
            run["evaluated_at_utc"] = create_time
        store.save_run(run, packet)
        first = {**template, "reviewer": "A",
                 "scores": {case: dict.fromkeys(dimensions, 0) for case, dimensions in template["scores"].items()}}
        return run["packet_id"], first

    def new_task(self):
        self.store.create_task({
            "id": "summary", "name": "摘要", "description": "", "input_label": "原文", "input_variable": "text",
        })
        return self.store.for_task("summary")

    def test_tasks_and_prompt_versions_get_and_list_with_pagination(self):
        self.new_task()
        draft, revision = self.store.draft("v1.1.0")
        self.store.freeze("v1.1.0", revision, {**draft, "version": "v1.10.0", "change": "数字顺序"})
        task_page = self.client.get(TASKS, query_string={"pageSize": 1}).get_json()
        self.assertEqual(task_page["tasks"], [self.client.get(SUPPORT).get_json()])
        self.assertEqual(task_page["tasks"][0]["activePromptVersion"], "tasks/customer-support/promptVersions/v1-0-0")
        self.assertEqual(task_page["tasks"][0]["releaseRevision"], "0")
        second_page = self.client.get(TASKS, query_string={"pageToken": task_page["nextPageToken"]}).get_json()
        self.assertEqual(second_page, {"tasks": [self.client.get(f"{TASKS}/summary").get_json()]})
        self.assertNotIn("activePromptVersion", second_page["tasks"][0])
        self.assertEqual(self.client.get(f"{TASKS}/summary/promptVersions").get_json(), {"promptVersions": []})

        page = self.client.get(VERSIONS, query_string={"pageSize": 1}).get_json()
        version = self.client.get(f"{VERSIONS}/v1-10-0").get_json()
        self.assertEqual(page["promptVersions"], [version])
        self.assertEqual(version, {
            "name": "tasks/customer-support/promptVersions/v1-10-0", "versionLabel": "v1.10.0",
            "basePromptVersion": "tasks/customer-support/promptVersions/v1-1-0", "changeDescription": "数字顺序",
        })
        rest = self.client.get(VERSIONS, query_string={"pageSize": 2, "pageToken": page["nextPageToken"]}).get_json()
        self.assertEqual([row["versionLabel"] for row in rest["promptVersions"]], ["v1.1.0", "v1.0.0"])
        self.assertNotIn("nextPageToken", rest)
        response = self.client.get(f"{TASKS}/summary/promptVersions", query_string={"pageToken": page["nextPageToken"]})
        self.assert_api_error(response, 400, "INVALID_ARGUMENT", "INVALID_PAGE_TOKEN")

    def test_evaluation_run_summary_and_pagination_preserve_scoring_states(self):
        same_time = "2026-12-01T01:02:03+00:00"
        scored, first = self.save_run(self.store, "v1.1.0", create_time=same_time)
        self.store.record_scores(scored, first, {**first, "reviewer": "B"}, None)
        pending, first_pending = self.save_run(self.store, "v1.1.0", create_time=same_time)
        second = {**first_pending, "reviewer": "B",
                  "scores": {case: dict.fromkeys(dimensions, 2) for case, dimensions in first_pending["scores"].items()}}
        self.store.submit_review(pending, 0, first_pending)
        self.store.submit_review(pending, 1, second)

        first_page = self.client.get(RUNS, query_string={"pageSize": 1}).get_json()
        second_page = self.client.get(RUNS, query_string={"pageToken": first_page["nextPageToken"]}).get_json()
        self.assertNotIn("nextPageToken", second_page)
        summaries = first_page["evaluationRuns"] + second_page["evaluationRuns"]
        self.assertEqual([row["name"].rsplit("/", 1)[-1] for row in summaries],
                         [f"r-{identifier}" for identifier in sorted([scored, pending], reverse=True)])
        scored_summary = self.client.get(f"{RUNS}/r-{scored}").get_json()
        self.assertEqual(scored_summary["backendType"], "OFFLINE_DEMO")
        self.assertEqual(scored_summary["scoreSource"], "HUMAN")
        self.assertEqual(scored_summary["reviewState"], "SCORED")
        self.assertEqual(scored_summary["createTime"], "2026-12-01T01:02:03Z")
        self.assertEqual(scored_summary["metrics"], {
            "sampleCount": 8, "accuracySampleCount": 8, "accuracy": 1, "formatCompliance": 1,
            "humanMean": 0, "humanSampleCount": 4, "humanMaxScore": 4,
        })
        self.assertEqual(set(scored_summary), {"name", "createTime", "backendType", "reviewState", "scoreSource", "metrics"})
        pending_summary = self.client.get(f"{RUNS}/r-{pending}").get_json()
        self.assertEqual(pending_summary["reviewState"], "PENDING_ADJUDICATION")
        self.assertNotIn("scoreSource", pending_summary)
        self.assertNotIn("humanMean", pending_summary["metrics"])
        self.assertEqual(self.client.get(f"/v1/{pending_summary['name']}").get_json(), pending_summary)
        self.assertEqual(self.client.get(f"{VERSIONS}/v1-0-0/evaluationRuns").get_json(), {"evaluationRuns": []})
        response = self.client.get(f"{VERSIONS}/v1-0-0/evaluationRuns/r-{scored}")
        self.assert_api_error(response, 404, "NOT_FOUND", "RESOURCE_NOT_FOUND")

    def test_human_only_run_keeps_zero_format_rate_and_omits_accuracy(self):
        store = self.new_task()
        adapter = self.directory / "summary.py"
        adapter.write_text("print('invalid JSON')\n", encoding="utf-8")
        draft, revision = store.draft("")
        draft.update(
            version="v1.0.0", change="首发", system_prompt="生成摘要",
            suite=json.dumps({"id": "A", "input": "示例", "match": "human", "critical": True,
                              "human_review": True, "basis": "检查", "tags": []}),
            policy=json.dumps({**json.loads(draft["policy"]), "minimum_accuracy": None}),
            model={"name": "summary", "parameters": {}, "timeout_seconds": 5, "adapter_sha256": sha256(adapter)},
        )
        store.freeze("", revision, draft)
        run, _ = self.save_run(store, "v1.0.0", adapter=adapter)
        summary_url = f"{TASKS}/summary/promptVersions/v1-0-0/evaluationRuns/r-{run}"
        report = self.client.get(summary_url).get_json()
        self.assertEqual(report["backendType"], "PYTHON_ADAPTER")
        self.assertEqual(report["reviewState"], "PENDING_REVIEW")
        self.assertEqual(report["metrics"], {"sampleCount": 1, "accuracySampleCount": 0, "formatCompliance": 0})
        self.assert_api_error(self.client.get(f"{VERSIONS}/v1-0-0/evaluationRuns/r-{run}"),
                              404, "NOT_FOUND", "RESOURCE_NOT_FOUND")

    def test_permissions_are_rechecked_before_lookup_and_on_each_page(self):
        self.team.create("api-editor", PASSWORD, "editor", actor="api-admin")
        self.team.create("api-reviewer", PASSWORD, "reviewer", actor="api-admin")
        self.new_task()
        editor = self.login("api-editor")
        reviewer = self.login("api-reviewer")
        anonymous = self.app.test_client()
        self.assert_api_error(anonymous.get(SUPPORT), 401, "UNAUTHENTICATED", "AUTHENTICATION_REQUIRED")
        self.assert_api_error(reviewer.get(f"{TASKS}/missing"), 403, "PERMISSION_DENIED", "READ_ACCESS_REQUIRED")
        response = editor.get(TASKS, query_string={"pageSize": 1})
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        query = {"pageToken": response.get_json()["nextPageToken"]}
        self.assert_api_error(reviewer.get(TASKS, query_string=query), 403, "PERMISSION_DENIED", "READ_ACCESS_REQUIRED")
        self.team.set_active("api-editor", False, "api-admin")
        self.assert_api_error(editor.get(TASKS, query_string=query), 401, "UNAUTHENTICATED", "AUTHENTICATION_REQUIRED")
        self.assertEqual(anonymous.get("/tasks").location, "/login")

    def test_invalid_inputs_missing_resources_and_unsupported_methods_return_json(self):
        for query in ({"pageSize": "-1"}, {"pageSize": "1e2"}):
            self.assert_api_error(self.client.get(TASKS, query_string=query), 400, "INVALID_ARGUMENT", "INVALID_PAGE_SIZE")
        self.assert_api_error(self.client.get(TASKS, query_string={"pageToken": "bad"}),
                              400, "INVALID_ARGUMENT", "INVALID_PAGE_TOKEN")
        page = self.client.get(VERSIONS, query_string={"pageSize": 1}).get_json()
        token = page["nextPageToken"]
        self.assert_api_error(self.client.get(TASKS, query_string={"pageToken": token}),
                              400, "INVALID_ARGUMENT", "INVALID_PAGE_TOKEN")
        self.assert_api_error(self.client.get(f"{TASKS}?pageSize=1&pageSize=2"), 400, "INVALID_ARGUMENT", "INVALID_QUERY")
        self.assert_api_error(self.client.get(f"{VERSIONS}/v1.1.0"), 400, "INVALID_ARGUMENT", "INVALID_RESOURCE_NAME")
        for missing in (f"{TASKS}/missing", f"{TASKS}/missing/promptVersions", f"{VERSIONS}/v2-1-0/evaluationRuns"):
            self.assert_api_error(self.client.get(missing), 404, "NOT_FOUND", "RESOURCE_NOT_FOUND")
        response = self.client.post(TASKS)
        self.assert_api_error(response, 405, "UNIMPLEMENTED", "METHOD_NOT_ALLOWED")
        self.assertIn("GET", response.headers["Allow"])
