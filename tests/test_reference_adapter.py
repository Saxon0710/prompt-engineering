import json
import os
import subprocess
import sys
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from runtime import sha256
from storage import Store


ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / "examples" / "chat_completions_adapter.py"
EXAMPLE_INPUT = ROOT / "examples" / "chat_request.json"


class ReferenceAdapterTests(unittest.TestCase):
    def setUp(self):
        self.received = []
        self.reply = {"choices": [{"finish_reason": "stop", "message": {"content": '{"result":"Friday"}'}}]}
        self.status = 200
        self.redirect_to = None
        fixture = self

        class Endpoint(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                fixture.received.append((self.path, self.headers.get("Authorization"), json.loads(body)))
                self.send_response(fixture.status)
                self.send_header("Content-Type", "application/json")
                if fixture.redirect_to is not None:
                    self.send_header("Location", fixture.redirect_to)
                self.end_headers()
                self.wfile.write(json.dumps(fixture.reply).encode("utf-8"))

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.endpoint = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
        self.env = {**os.environ, "PROMPT_MODEL_CHAT_URL": self.endpoint,
                    "PROMPT_MODEL_API_KEY": "test-only-key", "PYTHONIOENCODING": "utf-8",
                    "NO_PROXY": "127.0.0.1"}
        self.input = json.loads(EXAMPLE_INPUT.read_text(encoding="utf-8"))

    def call(self):
        return subprocess.run(
            [sys.executable, str(ADAPTER)], input=json.dumps(self.input), cwd=ROOT,
            env=self.env, capture_output=True, encoding="utf-8", timeout=10,
        )

    def test_preserves_messages_and_sends_schema_when_enabled(self):
        self.input["parameters"] = {"output_mode": "json_schema", "temperature": 0}
        self.reply["choices"][0]["message"]["content"] = '  {"result":"周五"}\n'
        result = self.call()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '  {"result":"周五"}\n')
        self.assertEqual(result.stderr, "")
        path, auth, body = self.received[0]
        self.assertEqual((path, auth), ("/v1/chat/completions", "Bearer test-only-key"))
        self.assertEqual(body["model"], self.input["model"])
        self.assertEqual(body["messages"], self.input["messages"])
        self.assertEqual(body["temperature"], 0)
        self.assertIs(body["stream"], False)
        self.assertNotIn("output_mode", body)
        self.assertEqual(body["response_format"]["json_schema"]["schema"], self.input["response_schema"])

    def test_adapter_error_keeps_credentials_and_provider_body_out_of_output(self):
        self.status = 401
        self.reply = {"error": "provider debug body with test-only-key"}
        result = self.call()
        self.assertEqual(result.returncode, 4)
        self.assertEqual(result.stdout, "")
        self.assertIn("HTTP 401", result.stderr)
        self.assertNotIn("test-only-key", result.stderr)
        self.assertNotIn("provider debug body", result.stderr)
        self.status = 307
        self.redirect_to = self.endpoint + "/unexpected"
        self.assertEqual(self.call().returncode, 4)
        self.assertEqual([call[0] for call in self.received], ["/v1/chat/completions"] * 2)

    def test_refused_or_truncated_completion_is_reported_as_failure(self):
        for choice in (
            {"finish_reason": "length", "message": {"content": '{"result":'}},
            {"finish_reason": "stop", "message": {"refusal": "example", "content": None}},
        ):
            with self.subTest(choice=choice):
                self.reply = {"choices": [choice]}
                result = self.call()
                self.assertEqual(result.returncode, 5)
                self.assertEqual(result.stdout, "")

    def test_cli_evaluation_uses_reference_adapter_and_validates_output(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            url = f"sqlite:///{(base / 'workspace.sqlite3').as_posix()}"
            store = Store(url)
            try:
                store.initialize()
                store.create_task({
                    "id": "delivery-summary", "name": "交付日期", "description": "",
                    "input_label": "原文", "input_variable": "delivery_note",
                })
                task = store.for_task("delivery-summary")
                settings, revision = task.draft("")
                sample = {
                    "id": "D01", "input": "The delivery is confirmed for Friday.",
                    "expected": {"result": "Friday"}, "tags": [], "critical": True,
                    "human_review": True, "basis": "Extract the confirmed delivery date.",
                }
                settings.update(
                    version="v1.0.0", change="Initial delivery date extraction",
                    system_prompt=self.input["messages"][0]["content"],
                    suite=json.dumps(sample),
                    model={"name": self.input["model"], "parameters": self.input["parameters"],
                           "adapter_sha256": sha256(ADAPTER), "timeout_seconds": 10},
                )
                task.freeze("", revision, settings)
                output = base / "evaluated"
                result = subprocess.run(
                    [sys.executable, "main.py", "--task", task.task_id, "evaluate", "v1.0.0",
                     "--adapter", str(ADAPTER), "--out", str(output)],
                    cwd=ROOT, env={**self.env, "PROMPT_DATABASE_URL": url},
                    capture_output=True, encoding="utf-8", timeout=15,
                )
            finally:
                store.engine.dispose()
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads((output / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(report["metrics"]["accuracy"], 1)
            self.assertEqual(report["metrics"]["format_compliance"], 1)
            self.assertEqual(report["backend"]["kind"], "python-adapter")
            self.assertEqual(self.received[0][2]["response_format"], {"type": "json_object"})
