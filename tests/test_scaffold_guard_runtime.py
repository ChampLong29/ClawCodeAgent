"""Scripted-model contract for the actual scaffold experiment profiles."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from claw.agent_runtime import LocalCodingAgent
from claw.agent_tools import execute_tool
from claw.agent_types import ModelConfig
from claw.data_pipeline.scaffold_cell import resolve_scaffold_profile


def tool_response(call_id, name, **arguments):
    return {"content": "", "tool_calls": [
        {"id": call_id, "function": {"name": name, "arguments": json.dumps(arguments)}}
    ], "usage": {}}


class TestScaffoldGuardRuntime(unittest.TestCase):
    def test_repeated_read_before_correct_edit(self):
        # Use the same read/read/edit/final script, with independent workspaces.
        for arm in ("base", "guard"):
            with self.subTest(arm=arm), tempfile.TemporaryDirectory() as workspace:
                target = Path(workspace, "value.py")
                target.write_text("VALUE = 0\n")
                client = Mock(model="offline-script")
                client.complete.side_effect = [
                    tool_response("one", "read_file", path="value.py"),
                    tool_response("two", "read_file", path="value.py"),
                    tool_response("three", "write_file", path="value.py", content="VALUE = 1\n"),
                    {"content": "done", "usage": {}},
                ]
                agent = LocalCodingAgent(
                    cwd=workspace, model_config=ModelConfig(name=client.model),
                    permissions={"allow_write": True},
                    **resolve_scaffold_profile(arm),
                )
                agent.client = client
                with patch("claw.agent_runtime.execute_tool", wraps=execute_tool) as dispatch:
                    result = agent.run(prompt="Set VALUE to 1.", max_turns=4)
                tools_run = [call.args[0] for call in dispatch.call_args_list]
                if arm == "base":
                    self.assertEqual(tools_run, ["read_file", "read_file", "write_file"])
                    self.assertEqual(result.stop_reason, "completed")
                    self.assertEqual(target.read_text(), "VALUE = 1\n")
                else:
                    self.assertEqual(tools_run, ["read_file"])
                    self.assertEqual(client.complete.call_count, 2)
                    self.assertEqual(result.stop_reason, "stopped")
                    self.assertIn("repeated a successful read-only action", result.error)
                    self.assertEqual(target.read_text(), "VALUE = 0\n")
