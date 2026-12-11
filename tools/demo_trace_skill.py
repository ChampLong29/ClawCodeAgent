"""Run the trace-to-tool experiment offline with a deterministic fixture policy."""

import argparse
import json
import re
import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from claw.agent_runtime import LocalCodingAgent
from claw.agent_types import ModelConfig
from claw.benchmark.trace_skill_runtime import TOOL_NAME, install_trace_skill
from claw.benchmark.trace_skills import learn_skill
from claw.data_pipeline.scaffold_cell import resolve_scaffold_profile
from claw.trajectory.recorder import TrajectoryRecorder


class Observer:
    """Connect LocalCodingAgent's observer callbacks to a real V2 recorder."""

    def __init__(self, recorder):
        self.recorder = recorder

    def on_run_start(self, agent, *, prompt, phase_id):
        self.record("episode_started", phase_id=phase_id, payload={"prompt": prompt})

    def record(self, event_type, **event):
        return self.recorder.record(event_type, **event).event_id

    def on_run_finish(self, result, *, phase_id):
        self.recorder.terminate("completed" if result.stop_reason == "completed" else "failed",
                                detail=result.error or "", phase_id=phase_id)


class FixtureClient:
    """Simple fixed policy. Only function schemas and tool observations are visible."""

    def __init__(self, model, filename, outline_only):
        self.model = model
        self.filename = filename
        self.outline_only = outline_only
        self.calls = 0

    def complete(self, *, messages, tools, **kwargs):
        self.calls += 1

        def call(name, **arguments):
            return {"role": "assistant", "content": "", "tool_calls": [{
                "id": f"call-{self.calls}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }]}

        result_messages = [m for m in messages if m.get("role") == "tool"]
        if not result_messages:
            exposed = {tool["function"]["name"] for tool in tools}
            return call(TOOL_NAME if TOOL_NAME in exposed else "code_outline", path=self.filename)

        observations = []
        for message in result_messages:
            result = json.loads(message["content"])
            if "steps" in result:
                observations.extend(json.loads(step["observation"]) for step in result["steps"])
            else:
                observations.append(result)
        outline = observations[0]["outline"]
        symbol = re.search(r"def (\w+)\(", outline).group(1)
        if self.outline_only:
            return {"role": "assistant", "content": symbol}
        if len(observations) == 1:
            return call("read_file", path=self.filename)
        if len(observations) == 2:
            # Derive the patch from the actual observed expression at this path.
            line = re.search(r"return value \* (\d+)", observations[1]["content"])
            return call("edit_file", path=self.filename, old_string=line.group(0),
                        new_string=f"return value * {int(line.group(1)) + 1}")
        return {"role": "assistant", "content": f"Updated {symbol}."}


def run_episode(root, task_id, filename, symbol, factor, model, *, skill=None, outline_only=False):
    workspace = root / "workspace"
    workspace.mkdir(parents=True)
    path = workspace / filename
    original = f"def {symbol}(value):\n    return value * {factor} + 3\n"
    path.write_text(original, encoding="utf-8")
    recorder = TrajectoryRecorder.create(
        root / "trajectory.json", trajectory_id=f"{task_id}-{root.name}", episode_id=root.name,
        task_ref=task_id, model_version=model, runtime_version="offline-demo.v1",
        tool_version="builtin", config_version="trace-skill-demo.v1", prompt_version="fixture.v1",
    )
    client = FixtureClient(model, filename, outline_only)
    agent = LocalCodingAgent(
        cwd=str(workspace), model_config=ModelConfig(name=model),
        permissions={"allow_write": True, "allow_shell": False, "restrict_workspace": True,
                     "allowed_tools": ["code_outline", "read_file", "edit_file"]},
        runtime_observer=Observer(recorder), **resolve_scaffold_profile("base"),
    )
    agent.client = client
    if skill is not None:
        install_trace_skill(agent, skill)
    prompt = (f"Give the function name in {filename}." if outline_only else
              f"In {filename}, increase the multiplier by one and preserve the offset.")
    result = agent.run(prompt, max_turns=6)
    if result.stop_reason != "completed":
        raise RuntimeError(f"{task_id}: {result.stop_reason}: {result.error}")

    if outline_only:
        verified = result.final_message == symbol and path.read_text(encoding="utf-8") == original
    else:
        function = runpy.run_path(str(path))[symbol]
        verified = all(function(x) == x * (factor + 1) + 3 for x in (-2, 0, 7))
    primitive_calls = 0
    skill_calls = 0
    actual_tools = []
    for event in recorder.trajectory.events:
        if event.event_type != "tool_result":
            continue
        item = recorder.resolve_payload(event)
        if not item["ok"]:
            raise RuntimeError(f"fixture tool failure in {task_id}: {item.get('error')}")
        actual_tools.append(item["actual_tool_name"])
        if actual_tools[-1] == TOOL_NAME:
            skill_calls += 1
            primitive_calls += item["result"]["primitive_dispatches"]
        else:
            primitive_calls += 1
    if not verified:
        raise RuntimeError(f"independent verifier failed for {task_id}")
    return {"verified": verified, "model_calls": client.calls, "tools": actual_tools,
            "primitive_calls": primitive_calls, "skill_calls": skill_calls}


def save(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def demo(root):
    root.mkdir(parents=True, exist_ok=False)
    source = []
    for task_id, filename, symbol, factor in (
        ("fixture-meters", "meters.py", "distance", 2),
        ("fixture-quotes", "quotes.py", "quote", 7),
    ):
        archive = root / task_id
        run_episode(archive, task_id, filename, symbol, factor, "scripted-source")
        source.append({"role": "source", "task_id": task_id,
                       "repository": f"fixtures/{task_id}", "model": "scripted-source",
                       "trajectory_path": archive / "trajectory.json"})
    skill = learn_skill(source)
    skill_path = root / "skill.json"
    save(skill_path, skill)
    frozen = json.loads(skill_path.read_text(encoding="utf-8"))
    trials = {}
    for case in ("change_multiplier", "identify_function"):
        trials[case] = {}
        for arm in ("base", "learned"):
            trials[case][arm] = run_episode(
                root / case / arm, f"fixture-shipping-{case}", "tariffs.py", "freight", 11,
                "scripted-target", skill=frozen if arm == "learned" else None,
                outline_only=case == "identify_function",
            )
        if trials[case]["learned"]["skill_calls"] != 1:
            raise RuntimeError(f"scripted policy could not invoke the frozen tool for {case}")
    summary = {"kind": "offline_scripted_mechanism_demo", "skill_sha256": frozen["sha256"],
               "policy": "identical scripted policy under source and target labels; adopts tool whenever offered",
               "target_repository": "fixtures/shipping", "trials": trials}
    save(root / "summary.json", summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="new output directory")
    args = parser.parse_args()
    print(json.dumps(demo(args.output.resolve()), indent=2))
