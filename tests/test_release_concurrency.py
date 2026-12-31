import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch

from evaluation import evaluate_snapshot
from storage import Store


class ReleaseConcurrencyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "workspace.sqlite3"
        self.store = Store(f"sqlite:///{path.as_posix()}")
        self.addCleanup(self.store.engine.dispose)
        self.store.initialize()
        self.baseline = self.score_version("v1.0.0")
        self.candidate = self.score_version("v1.1.0")

    def score_version(self, version):
        run, packet, template = evaluate_snapshot(self.store.snapshot(version))
        self.store.save_run(run, packet)
        scores = {case: dict.fromkeys(dimensions, 2) for case, dimensions in template["scores"].items()}
        first = {**template, "reviewer": "A", "scores": scores}
        self.store.record_scores(run["packet_id"], first, {**first, "reviewer": "B"}, None)
        return run["packet_id"]

    def next_candidate(self, parent):
        draft, revision = self.store.draft(parent)
        self.store.freeze(parent, revision, {
            **draft,
            "version": "v1.2.0",
            "change": "评测同一基线上的另一个候选",
            "system_prompt": self.store.snapshot("v1.1.0")["assets"]["system_prompt"],
        })
        return self.score_version("v1.2.0")

    def compete(self, operations, expected_active):
        barrier = Barrier(len(operations), timeout=10)
        change_active = self.store.change_active

        def synchronize_write(conn, expected, target, revision):
            self.assertEqual(expected, expected_active)
            # Both transactions must reach the guarded UPDATE after validating the same active version.
            barrier.wait()
            return change_active(conn, expected, target, revision)

        with patch.object(self.store, "change_active", side_effect=synchronize_write):
            with ThreadPoolExecutor(max_workers=len(operations)) as executor:
                futures = {name: executor.submit(operation) for name, operation in operations.items()}
                winners = []
                for name, future in futures.items():
                    try:
                        future.result(timeout=15)
                    except ValueError as error:
                        self.assertIn("当前启用版本已变化", str(error))
                    else:
                        winners.append(name)
        self.assertEqual(len(winners), 1)
        return winners[0]

    def test_concurrent_publications_commit_one_version_and_one_record(self):
        other_candidate = self.next_candidate("v1.0.0")
        winner = self.compete({
            "v1.1.0": partial(self.store.publish, self.baseline, self.candidate, allow_demo=True),
            "v1.2.0": partial(self.store.publish, self.baseline, other_candidate, allow_demo=True),
        }, expected_active="v1.0.0")

        self.assertEqual(self.store.active_version(), winner)
        record, = self.store.history()
        self.assertEqual((record["action"], record["previous"], record["active"]),
                         ("publication", "v1.0.0", winner))
        self.assertTrue(record["report"]["passed"])

    def test_concurrent_publication_and_rollback_commit_one_transition(self):
        self.assertTrue(self.store.publish(self.baseline, self.candidate, allow_demo=True)["passed"])
        original_record, = self.store.history()
        next_candidate = self.next_candidate("v1.1.0")

        winner = self.compete({
            "publication": partial(self.store.publish, self.candidate, next_candidate, allow_demo=True),
            "rollback": partial(self.store.rollback, "v1.1.0", "v1.0.0", "恢复原版本"),
        }, expected_active="v1.1.0")

        target = {"publication": "v1.2.0", "rollback": "v1.0.0"}[winner]
        self.assertEqual(self.store.active_version(), target)
        record, prior = self.store.history()
        self.assertEqual(prior, original_record)
        self.assertEqual((record["action"], record["previous"], record["active"]),
                         (winner, "v1.1.0", target))

    def test_pending_publication_cannot_commit_after_publish_and_rollback(self):
        store = self.store.for_task(self.store.task_id)
        original_change = store.change_active
        ready, resume = Event(), Event()

        def delay_write(conn, expected, target, revision):
            ready.set()
            self.assertTrue(resume.wait(10))
            return original_change(conn, expected, target, revision)

        start = store.active_state()
        with patch.object(store, "change_active", side_effect=delay_write):
            with ThreadPoolExecutor(max_workers=1) as executor:
                delayed = executor.submit(store.publish, self.baseline, self.candidate, True)
                try:
                    self.assertTrue(ready.wait(10))
                    self.assertTrue(self.store.publish(self.baseline, self.candidate, allow_demo=True)["passed"])
                    self.store.rollback("v1.1.0", start[0], "恢复原版本")
                finally:
                    resume.set()
                with self.assertRaisesRegex(ValueError, "当前启用版本已变化"):
                    delayed.result(timeout=10)
        self.assertEqual(store.active_state(), (start[0], start[1] + 2))
        self.assertEqual([record["action"] for record in store.history()], ["rollback", "publication"])
