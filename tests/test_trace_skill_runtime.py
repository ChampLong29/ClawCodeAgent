import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from claw.agent_runtime import LocalCodingAgent
from claw.agent_tools import default_tool_registry, execute_tool
from claw.benchmark.trace_skill_runtime import TOOL_NAME, install_trace_skill, install_trace_skill_hint
from claw.benchmark.trace_skills import SCHEMA
from claw.experiment.schemas import canonical_hash


def frozen_recipe():
    steps = [{"tool": name, "bindings": {"path": "path"}} for name in ("code_outline", "read_file")]
    sources = [{"task_id": n, "task_ref": n, "model": "source-model", "repository": "private-src",
                "trajectory_sha256": canonical_hash(n), "occurrences": 1} for n in ("a", "b")]
    packet = {"schema": SCHEMA, "steps": steps, "slots": {"path": "string"}, "sources": sources}
    packet["sha256"] = canonical_hash(packet)
    return packet


class TraceSkillRuntimeTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.agent = LocalCodingAgent(cwd=str(self.root), permissions={
            "allowed_tools": ["code_outline", "read_file"], "restrict_workspace": True
        })
        self.packet = frozen_recipe()
        self.path = self.root / "value.py"
        self.path.write_text("def value():\n    return 5\n")

    def execute(self, args):
        context = self.agent._tool_execution_context(self.agent.permissions)
        return execute_tool(TOOL_NAME, args, context)

    def test_model_can_discover_and_execute_in_one_call(self):
        install_trace_skill(self.agent, self.packet)
        client = Mock(model="script")
        client.complete.side_effect = [
            {"content": "", "tool_calls": [{"id": "s1", "function": {"name": TOOL_NAME,
                                                "arguments": '{"path":"value.py"}'}}], "usage": {}},
            {"content": "done", "usage": {}},
        ]
        self.agent.client = client
        result = self.agent.run("Inspect value.py", max_turns=2)
        self.assertEqual(result.stop_reason, "completed")
        offered = {t["function"]["name"]: t["function"] for t in client.complete.call_args_list[0].kwargs["tools"]}
        self.assertEqual(offered[TOOL_NAME]["parameters"]["required"], ["path"])
        self.assertNotIn("private-src", json.dumps(offered))
        messages = client.complete.call_args_list[1].kwargs["messages"]
        replies = [m for m in messages if m.get("role") == "tool"]
        self.assertEqual(len(replies), 1)
        body = json.loads(replies[0]["content"])
        self.assertEqual(body["primitive_dispatches"], 2)
        self.assertEqual([s["tool"] for s in body["steps"]], ["code_outline", "read_file"])
        self.assertIn("return 5", json.loads(body["steps"][1]["observation"])["content"])
        self.assertIsNone(default_tool_registry().get(TOOL_NAME))

    def test_hint_has_identical_recipe_and_no_extra_tool(self):
        treatment = LocalCodingAgent(cwd=str(self.root))
        install_trace_skill(treatment, self.packet)
        learned_prompt = treatment.event_bus.emit(
            "before_agent_start", {"system_prompt": "old"}
        ).event.payload["system_prompt"]
        install_trace_skill_hint(self.agent, self.packet)
        self.assertNotIn(TOOL_NAME, str(self.agent._get_toolspec()))
        payload = self.agent.event_bus.emit("before_agent_start", {"system_prompt": "old"}).event.payload
        self.assertEqual(payload["system_prompt"], learned_prompt)
        self.assertIn("code_outline(path=$path) then read_file(path=$path)", learned_prompt)
        self.assertNotIn("source-model", learned_prompt)

    def test_denied_paths_slots_and_runtime_policy(self):
        install_trace_skill(self.agent, self.packet)
        with tempfile.TemporaryDirectory() as external:
            secret = Path(external) / "external.py"
            secret.write_text("sensitive content")
            (self.root / "link.py").symlink_to(secret)
            for args in ({"path": str(secret)}, {"path": "link.py"}, {"path": 1},
                         {"path": "value.py", "command": "bad"}):
                with self.subTest(args=args):
                    result = self.execute(args)
                    self.assertFalse(result.ok)
                    self.assertEqual(result.result["primitive_dispatches"], 0)
                    self.assertNotIn("sensitive content", str(result))
        self.agent.add_blocked_tools(["read_file"])
        result = self.execute({"path": "value.py"})
        self.assertFalse(result.ok)
        self.assertEqual(result.result["primitive_dispatches"], 1)

    def test_primitive_hook_veto_and_bounded_observations(self):
        install_trace_skill(self.agent, self.packet)
        self.path.write_text("def f():\n    pass\n" + "#" * 8000)
        body = self.execute({"path": "value.py"}).result
        self.assertTrue(body["ok"])
        self.assertTrue(body["steps"][1]["truncated"])
        self.assertLess(len(body["steps"][1]["observation"]), body["steps"][1]["original_chars"])
        self.assertIn("[truncated ", body["steps"][1]["observation"])
        self.agent.event_bus.on(
            "tool_result", lambda event: {"payload_updates": {"result_text": "REDACTED"}}
        )
        redacted = self.execute({"path": "value.py"}).result
        self.assertEqual([s["observation"] for s in redacted["steps"]], ["REDACTED", "REDACTED"])
        self.agent.event_bus.on("before_tool_call", lambda event: {"cancel": True, "reason": "policy"})
        result = self.execute({"path": "value.py"})
        self.assertFalse(result.ok)
        self.assertEqual(result.result["primitive_dispatches"], 0)
