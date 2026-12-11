import json
from argparse import Namespace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from claw.trajectory.recorder import TrajectoryRecorder
from tools import trace_skill_experiment as experiment


class TraceSkillExperimentTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.revision, self.tasks = experiment.catalog()
        self.sources = ["pydicom__pydicom-1139", "pydicom__pydicom-1413"]
        self.packet = self.root / "frozen.json"
        self.args = Namespace(skill=self.packet, target_task="pylint-dev__astroid-1196",
                              model="new-model", backend_version="deployment-v1",
                              api_config_root=self.root, output=self.root / "attempt", plan_only=False)
        self.revision_patch = patch.object(experiment, "revision", return_value="a" * 40)
        self.revision_patch.start()
        self.addCleanup(self.revision_patch.stop)

    def archive(self, task_id):
        folder = self.root / task_id
        episode = folder / "episodes" / "example"
        episode.mkdir(parents=True)
        spec = {"task_id": task_id, "task_version": "v1",
                "family_id": "swe-bench-lite:" + self.tasks[task_id]["repo"]}
        experiment.write_json(folder / "task-spec.json", spec)
        manifest = {"suite_id": "swe-bench-lite-dev-pilot", "split": "dev", "suite_version": self.revision,
                    "task_ids": [task_id], "model_ref": "source", "trajectory_refs": [
                        r"C:\other-machine\archives\episodes\example\trajectory.json"]}
        experiment.write_json(folder / "collection-manifest.json", manifest)
        experiment.write_json(episode / "episode.json", {"episode_id": "example", "task_ref": task_id + "@v1",
                                                       "current_state": "ARCHIVED"})
        recorder = TrajectoryRecorder.create(episode / "trajectory.json", trajectory_id=task_id,
                       episode_id="example", task_ref=task_id + "@v1", runtime_version="v1",
                       model_version="source", tool_version="v1", prompt_version="v1", config_version="v1")
        for tool in ("code_outline", "read_file"):
            args = {"path": "source.py"}
            req = recorder.record("model_request", payload={})
            recorder.record("model_response", parent_event_id=req.event_id, payload={"tool_calls": [
                {"id": tool, "function": {"name": tool, "arguments": json.dumps(args)}}]})
            call = recorder.record("tool_call", parent_event_id=req.event_id, payload={
                "call_id": tool, "tool_name": tool, "arguments": args})
            recorder.record("tool_result", parent_event_id=call.event_id, payload={
                "ok": True, "side_effect_possible": False, "call_id": tool,
                "actual_tool_name": tool, "requested_tool_name": tool})
        recorder.terminate("completed")
        return folder

    def test_fit_relocated_archives_transfer_and_track_primitive_work(self):
        artifact = experiment.fit([self.archive(task) for task in self.sources], self.packet)
        self.assertEqual(artifact["sources"], 2)
        self.args.plan_only = True
        plan = experiment.transfer(self.args)["protocol"]
        self.assertEqual(plan["source_repositories"], ["pydicom/pydicom"])
        self.assertTrue(plan["declared_model_transfer"])
        self.assertFalse(self.args.output.exists())
        self.args.plan_only = False

        def run(**kwargs):
            composite = kwargs["arm"] == "learned"
            skill = kwargs["trace_skill"]
            self.assertEqual(skill is None, kwargs["arm"] == "base")
            if skill:
                self.assertEqual(skill["sha256"], artifact["sha256"])
            return {"status": "completed", "success": True, "comparison_fingerprint": "fixture",
                    "tool_calls": 1 if composite else 2, "model_calls": 2 if composite else 3,
                    "tokens": None, "trace_skill_calls": int(composite),
                    "nested_primitive_dispatches": 2 if composite else 0}

        with patch.object(experiment, "run_cell", side_effect=run) as runner:
            report = experiment.transfer(self.args)
            with self.assertRaises(FileExistsError):
                experiment.transfer(self.args)
            self.assertEqual(runner.call_count, 3)
        delta = report["comparisons"]["learned_minus_hint"]
        self.assertEqual(delta["status"], "paired")
        self.assertEqual(delta["model_calls_delta"], -1)
        self.assertEqual(delta["total_primitive_dispatches_delta"], 0)
        self.assertIsNone(delta["tokens_delta"])

    def test_leakage_is_rejected_before_model_or_output(self):
        experiment.fit([self.archive(task) for task in self.sources], self.packet)
        self.args.target_task = self.sources[0]
        with patch.object(experiment, "run_cell") as runner, self.assertRaisesRegex(ValueError, "disjoint"):
            experiment.transfer(self.args)
        runner.assert_not_called()
        self.assertFalse(self.args.output.exists())

    def test_control_drift_or_missing_result_produces_no_score(self):
        a = {"status": "completed", "comparison_fingerprint": "first"}
        b = {"status": "completed", "comparison_fingerprint": "second"}
        contrasts = experiment.summarize({"hint": a, "learned": b})
        self.assertEqual(contrasts["learned_minus_hint"]["status"], "invalid")
        self.assertEqual(contrasts["hint_minus_base"]["status"], "incomplete")
