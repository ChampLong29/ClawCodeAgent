import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from claw.benchmark.trace_skills import learn_skill, validate_skill
from claw.experiment.schemas import canonical_hash
from claw.trajectory.recorder import TrajectoryRecorder


class TraceSkillTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def source(self, task, *, extra=None, split_path=False, interrupted=False):
        path = self.root / task / "trajectory.json"
        recorder = TrajectoryRecorder.create(
            path, trajectory_id=task, episode_id=task, task_ref=task + "@v1",
            model_version="source-model", runtime_version="v1", prompt_version="v1",
            tool_version="v1", config_version="v1", max_inline_bytes=64,
        )
        private_path = f"sensitive-{task}.py"
        pair = [("code_outline", {"path": private_path}),
                ("read_file", {"path": "other/" + private_path if split_path else private_path, "limit": 41})]
        for i, (tool, args) in enumerate(pair):
            call_id = f"call-{i}"
            if i == 1 and extra == "interleaved":
                recorder.record("runtime_guidance", payload={"guidance_type": "constraint"})
            req = recorder.record("model_request", payload={"turn": i})
            proposal = {"id": call_id, "function": {"name": tool, "arguments": json.dumps(args)}}
            proposed = [proposal, proposal] if i == 1 and extra == "parallel" else [proposal]
            recorder.record("model_response", payload={"tool_calls": proposed}, parent_event_id=req.event_id)
            call = recorder.record("tool_call", parent_event_id=req.event_id,
                                   payload={"call_id": call_id, "tool_name": tool, "arguments": args})
            result = {"call_id": call_id, "actual_tool_name": tool, "requested_tool_name": tool,
                      "ok": True, "side_effect_possible": False, "result": {"content": "arbitrary source text"}}
            if i == 1 and extra:
                if extra == "rejected":
                    result["rejected_before_dispatch"] = True
                elif extra == "wrong_id":
                    result["call_id"] = "other"
                elif extra == "alias":
                    result["actual_tool_name"] = "write_file"
                elif extra == "failed":
                    result["ok"] = False
                elif extra == "missing":
                    continue
            recorder.record("tool_result", payload=result, parent_event_id=call.event_id)
        if not interrupted:
            recorder.terminate("completed")
        return {"role": "source", "task_id": task, "repository": "example/" + task,
                "model": "source-model", "trajectory_path": path}

    def test_sidecar_payloads_are_induced_deterministically_without_source_literals(self):
        rows = [self.source("a"), self.source("b"), self.source("unused", extra="parallel")]
        self.assertTrue(list((self.root / "a" / "artifacts").rglob("*")))
        skill = learn_skill(rows)
        self.assertEqual(skill, learn_skill(reversed(rows)))
        self.assertEqual(skill["slots"], {"path": "string", "limit": "integer"})
        self.assertEqual(skill["steps"], [
            {"tool": "code_outline", "bindings": {"path": "path"}},
            {"tool": "read_file", "bindings": {"path": "path", "limit": "limit"}},
        ])
        self.assertEqual([s["occurrences"] for s in skill["sources"]], [1, 1, 0])
        self.assertNotIn("sensitive-", json.dumps(skill))
        self.assertNotIn("arbitrary source text", json.dumps(skill))
        validate_skill(skill)
        recorder = TrajectoryRecorder.open(rows[0]["trajectory_path"])
        response = next(e for e in recorder.trajectory.events if e.event_type == "model_response")
        ref = response.artifact_refs[-1]
        sidecar = self.root / "a" / "artifacts" / "sha256" / ref.sha256[:2] / ref.sha256
        sidecar.write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "hash mismatch"):
            learn_skill(rows)

    def test_distinct_caller_supplied_paths_use_distinct_slots(self):
        rows = [self.source("a", split_path=True), self.source("b", split_path=True)]
        skill = learn_skill(rows)
        self.assertEqual(skill["slots"], {"path": "string", "path_2": "string", "limit": "integer"})
        self.assertEqual(skill["steps"][1]["bindings"]["path"], "path_2")

    def test_incomplete_ambiguous_or_blocked_turns_do_not_support_a_candidate(self):
        good = self.source("good")
        for case in ("interleaved", "parallel", "rejected", "wrong_id", "alias", "failed", "missing"):
            with self.subTest(case=case), self.assertRaisesRegex(ValueError, "no eligible"):
                learn_skill([good, self.source(case, extra=case)])

    def test_role_and_source_identity_are_bound_before_fitting(self):
        a, b = self.source("a"), self.source("b")
        for row in (dict(b, role="target", trajectory_path="unread"), dict(b, task_id="mistagged"),
                    dict(b, model="other"), a, self.source("open", interrupted=True)):
            with self.subTest(row=row["task_id"]), self.assertRaises(ValueError):
                learn_skill([a, row])

    def test_modified_artifact_requires_valid_recipe_even_after_rehashing(self):
        skill = learn_skill([self.source("a"), self.source("b")])
        unsafe = copy.deepcopy(skill)
        unsafe["steps"][0]["tool"] = "bash"
        with self.assertRaisesRegex(ValueError, "digest"):
            validate_skill(unsafe)
        unsafe["sha256"] = canonical_hash({k: v for k, v in unsafe.items() if k != "sha256"})
        with self.assertRaisesRegex(ValueError, "unsupported"):
            validate_skill(unsafe)
