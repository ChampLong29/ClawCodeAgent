import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from claw.api_config import APIConfig
from claw.benchmark.runner import BenchmarkError
from claw.data_pipeline import scaffold_cell
from claw.trajectory.recorder import TrajectoryRecorder


def record_episode(
    path, *, response_model="served-model", reason="completed", tool_result=None
):
    recorder = TrajectoryRecorder.create(
        path,
        trajectory_id="t",
        episode_id="e",
        task_ref="task",
        model_version="alias",
        runtime_version="r",
        prompt_version="p",
        tool_version="v",
        config_version="c",
        max_inline_bytes=64,
    )
    recorder.record(
        "model_response",
        payload={
            "provider_metadata": {
                "protocol": "openai_chat_completions",
                "response_model": response_model,
            },
            "usage": {"input_tokens": 23, "output_tokens": 5},
        },
    )
    if tool_result:
        recorder.record("tool_result", payload=tool_result)
    recorder.record(
        "test_result",
        payload={
            "test_result": {
                "commands": [
                    {
                        "evaluation_prepared": True,
                        "tests_executed": True,
                        "returncode": 1,
                    },
                ]
            }
        },
    )
    if reason == "cancelled":
        recorder.record("runtime_stop", payload={"reason": "repeated_readonly_action"})
    recorder.terminate(reason)


class ScaffoldCellTests(unittest.TestCase):
    def test_cell_collects_same_controls_for_both_arms_and_preserves_failed_task(self):
        calls = []
        config = APIConfig(
            model="alias",
            api_key="unused-secret",
            base_url="https://user:secret@domain.example/api?token=credential",
        )

        def collect(**kwargs):
            calls.append(kwargs)
            root = kwargs["output_root"]
            root.mkdir()
            trajectory = root / "trajectory.json"
            verification = root / "verification.json"
            verification.write_text("{}", encoding="utf-8")
            # A guard stop is recorded as 'cancelled' by the existing adapter.
            record_episode(
                trajectory,
                reason="cancelled"
                if kwargs["reject_repeated_readonly_actions"]
                else "completed",
            )
            (root / "environment-contract.json").write_text(
                json.dumps(
                    {
                        "status": "passed",
                        "image_identity": "immutable-id",
                        "agent_shell_workspace": {"status": "passed"},
                        "image_reference": kwargs["sandbox_image"],
                    }
                ),
                encoding="utf-8",
            )
            (root / "evaluator-fingerprint.json").write_text('{"evaluator":"frozen"}')
            episode = SimpleNamespace(
                trajectory_ref=str(trajectory),
                verification_ref=str(verification),
                success=False,
                tests_executed=True,
                evaluation_prepared=True,
                behavior_diagnostics={"tool_calls": 3},
            )
            return SimpleNamespace(
                episodes=[episode],
                manifest_path=root / "collection-manifest.json",
                manifest=SimpleNamespace(
                    runtime_version="r",
                    tool_version="t",
                    prompt_version="p",
                    verifier_version="v",
                ),
            )

        with (
            tempfile.TemporaryDirectory() as temporary,
            patch.object(scaffold_cell, "OCIContainerRunner") as runner,
            patch.object(scaffold_cell, "APIConfigRuntime") as active,
            patch.object(scaffold_cell, "collect_swe_bench_lite_dev_episode", collect),
        ):
            active.return_value.get_config.return_value = config
            root = Path(temporary)
            results = [
                scaffold_cell.run_cell(
                    model="alias",
                    backend_version="immutable",
                    task_id="pydicom__pydicom-1413",
                    arm=arm,
                    benchmark_root=root,
                    api_config_root=root,
                    output_root=root / arm,
                    generation_commit="commit",
                )
                for arm in ("base", "guard")
            ]
            self.assertEqual(
                runner.return_value.verify_disposable_workspace_contract.call_count, 2
            )
        self.assertEqual([r["status"] for r in results], ["completed", "completed"])
        self.assertEqual(
            results[0]["comparison_fingerprint"], results[1]["comparison_fingerprint"]
        )
        self.assertEqual(results[0]["tokens"], 28)
        self.assertEqual(results[1]["tool_calls"], 3)
        self.assertFalse(results[1]["success"])
        self.assertNotIn("credential", json.dumps(results))
        self.assertNotIn("secret", json.dumps(results))
        self.assertIs(calls[0]["agent_command_runner"], runner.return_value)
        self.assertTrue(all(k["require_initial_test_evidence"] for k in calls))
        self.assertEqual(
            [k["reject_repeated_readonly_actions"] for k in calls], [False, True]
        )

    def test_missing_model_identity_and_shell_breakage_invalidate_trace(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            record_episode(root / "missing.json", response_model=None)
            with self.assertRaisesRegex(BenchmarkError, "identity"):
                scaffold_cell._trace_facts(root / "missing.json")
            record_episode(
                root / "shell.json",
                tool_result={
                    "ok": True,
                    "actual_tool_name": "bash",
                    "result": {
                        "execution_backend": "oci-container",
                        "failure_stage": "container_create",
                    },
                },
            )
            with self.assertRaisesRegex(BenchmarkError, "OCI shell"):
                scaffold_cell._trace_facts(root / "shell.json")

    def test_active_model_mismatch_spends_no_calls(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(scaffold_cell, "APIConfigRuntime") as active,
            patch.object(scaffold_cell, "OCIContainerRunner") as runner,
        ):
            active.return_value.get_config.return_value = APIConfig(model="other")
            root = Path(temp)
            packet = scaffold_cell.run_cell(
                model="alias",
                backend_version="version",
                task_id="pydicom__pydicom-1413",
                arm="base",
                benchmark_root=root,
                api_config_root=root,
                output_root=root / "out",
                generation_commit="commit",
            )
            runner.assert_not_called()
            self.assertEqual(packet["status"], "invalid")
            self.assertIsNone(packet["success"])
