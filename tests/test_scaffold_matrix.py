import tempfile
import threading
import unittest
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from tools import scaffold_matrix as matrix


SOURCE_TASK = "pydicom__pydicom-1413"
TRANSFER_TASK = "pylint-dev__astroid-1196"
COMMIT = "1" * 40


class ScaffoldMatrixTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "matrix"
        self.plan_args = Namespace(
            root=self.root,
            source_model=("model-a", "a-v1"),
            transfer_model=[("model-b", "b-v2")],
            source_task=[SOURCE_TASK],
            transfer_task=[TRANSFER_TASK],
        )
        self.run_args = Namespace(root=self.root, model="model-a", api_config_root=self.root)
        revision = patch.object(matrix, "revision", return_value=COMMIT)
        self.revision = revision.start()
        self.addCleanup(revision.stop)

    def test_freeze_real_catalog_and_report_complete_missing_matrix(self):
        frozen = matrix.freeze(self.plan_args)
        plan = matrix.load_plan(self.root)
        self.assertEqual(plan["generation_commit"], COMMIT)
        self.assertEqual(frozen["plan_sha256"], matrix.digest(plan))
        self.assertEqual(len(frozen["cells"]), 8)
        self.assertEqual(
            [(t["repository"], t["role"]) for t in plan["tasks"]],
            [("pydicom/pydicom", "source"), ("pylint-dev/astroid", "transfer")],
        )
        for task in plan["tasks"]:
            self.assertRegex(task["base_commit"], "^[0-9a-f]{40}$")
            self.assertIn("@sha256:", task["environment"]["image"])
        report = matrix.report(self.root)
        self.assertEqual(len(report["rows"]), 8)
        self.assertEqual({row["status"] for row in report["rows"]}, {"missing"})
        self.assertEqual(len(report["groups"]), 4)
        self.assertEqual(
            {(g["model_role"], g["repository_role"]) for g in report["groups"]},
            {(m, r) for m in ("source", "transfer") for r in ("source", "transfer")},
        )
        self.assertTrue(all(g["complete_pairs"] == 0 for g in report["groups"]))

    def test_reject_overlapping_repositories_even_with_distinct_tasks(self):
        self.plan_args.transfer_task = ["pydicom__pydicom-1139"]
        with self.assertRaisesRegex(ValueError, "disjoint"):
            matrix.freeze(self.plan_args)
        self.assertFalse(self.root.exists())

    def test_completed_cells_with_different_controls_are_ineligible(self):
        frozen = matrix.freeze(self.plan_args)
        for cell in frozen["cells"]:
            if cell["model"] != "model-a" or cell["task_id"] != SOURCE_TASK:
                continue
            folder = matrix.cell_dir(self.root, cell)
            folder.mkdir(parents=True)
            packet = {
                "plan_sha256": frozen["plan_sha256"],
                "cell": cell,
                "result": {
                    "comparison_fingerprint": matrix.digest(cell["arm"]),
                    "status": "completed",
                    "success": True,
                    "tokens": 7,
                    "tool_calls": 1,
                },
            }
            matrix.write_json(folder / "result.json", packet)
        report = matrix.report(self.root)
        statuses = [row["status"] for row in report["rows"]]
        self.assertEqual(statuses.count("invalid"), 2)
        self.assertEqual(statuses.count("missing"), 6)
        self.assertTrue(all(g["complete_pairs"] == 0 for g in report["groups"]))

    def test_concurrent_simulated_runs_cannot_replace_a_first_attempt(self):
        matrix.freeze(self.plan_args)
        first_claimed = threading.Event()
        release = threading.Event()

        def simulated_cell(**kwargs):
            if kwargs["task_id"] == SOURCE_TASK and kwargs["arm"] == "base":
                first_claimed.set()
                if not release.wait(timeout=10):
                    raise AssertionError("second worker did not finish in time")
            return {
                "status": "completed",
                "comparison_fingerprint": matrix.digest(kwargs["task_id"]),
                "success": kwargs["arm"] == "guard",
                "tokens": 7,
                "tool_calls": 1,
            }

        with patch("claw.data_pipeline.scaffold_cell.run_cell", side_effect=simulated_cell) as cell:
            with ThreadPoolExecutor(max_workers=1) as pool:
                first = pool.submit(matrix.execute, self.run_args)
                try:
                    self.assertTrue(first_claimed.wait(timeout=10))
                    second = matrix.execute(self.run_args)
                finally:
                    release.set()
                attempts = first.result()["attempts"] + second["attempts"]
            self.assertEqual(len(attempts), 4)
            self.assertEqual(matrix.execute(self.run_args)["attempts"], [])
            self.assertEqual(cell.call_count, 4)
            for call in cell.call_args_list:
                self.assertEqual(call.kwargs["backend_version"], "a-v1")
                self.assertEqual(call.kwargs["generation_commit"], COMMIT)
        report = matrix.report(self.root)
        self.assertEqual(sum(g["guard_wins"] for g in report["groups"]), 2)
        self.assertEqual(sum(row["status"] == "missing" for row in report["rows"]), 4)

    def test_reject_commit_drift_before_claim(self):
        matrix.freeze(self.plan_args)
        self.revision.return_value = "2" * 40
        with self.assertRaisesRegex(ValueError, "checkout"):
            matrix.execute(self.run_args)
        self.assertFalse((self.root / "cells").exists())
