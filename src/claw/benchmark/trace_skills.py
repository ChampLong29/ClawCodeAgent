"""Induce a two-step, open-loop observation tool from archived source episodes."""

import hashlib
import json
import re
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from ..experiment.schemas import canonical_hash
from ..trajectory.recorder import TrajectoryRecorder
from ..trajectory.schema import Trajectory


SCHEMA = "claw.trace_skill.v1"
_FIELDS = {
    "list_dir": {"path": "string"},
    "read_file": {"path": "string", "limit": "integer", "offset": "integer"},
    "code_outline": {"path": "string", "query": "string", "includeDocstrings": "boolean"},
}
_TYPES = {"string": str, "integer": int, "boolean": bool}
_TURN = ["model_request", "model_response", "tool_call", "tool_result"]


def _arguments(raw):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    return raw if isinstance(raw, dict) else None


def _successful_observation(recorder, events):
    request, response, call, result = events
    if (response.parent_event_id != request.event_id
            or call.parent_event_id != request.event_id
            or result.parent_event_id != call.event_id):
        return None
    proposals = recorder.resolve_payload(response).get("tool_calls")
    if not isinstance(proposals, list) or len(proposals) != 1:
        return None
    proposed = proposals[0]
    if not isinstance(proposed, dict) or not isinstance(proposed.get("function"), dict):
        return None
    selected = recorder.resolve_payload(call)
    executed = recorder.resolve_payload(result)
    tool = selected.get("tool_name")
    call_id = selected.get("call_id")
    if (not isinstance(tool, str) or tool not in _FIELDS or not isinstance(call_id, str)
            or not call_id or proposed.get("id") != call_id
            or executed.get("call_id") != call_id or proposed["function"].get("name") != tool
            or executed.get("actual_tool_name") != tool or executed.get("requested_tool_name") != tool
            or executed.get("ok") is not True or executed.get("side_effect_possible") is not False
            or executed.get("rejected_before_dispatch") or executed.get("policy_blocked")
            or executed.get("policy_rejected") or executed.get("selection_valid") is False
            or executed.get("arguments_valid") is False
            or executed.get("dispatched") is False):
        return None
    args = _arguments(selected.get("arguments"))
    proposed_args = _arguments(proposed["function"].get("arguments"))
    if not args or "path" not in args or proposed_args is None or canonical_hash(proposed_args) != canonical_hash(args):
        return None
    if any(field not in _FIELDS[tool] or type(value) is not _TYPES[_FIELDS[tool][field]]
           for field, value in args.items()):
        return None
    return tool, args


def _recipe(first, second):
    # A shared path/field binds once; a different value of that same field
    # becomes a second input. No observed value is embedded in the recipe.
    slots = {}
    bindings_seen = {}
    steps = []
    for tool, args in (first, second):
        bindings = {}
        for field, value in sorted(args.items()):
            key = (field, value)
            if key not in bindings_seen:
                slot = field if field not in slots else field + "_2"
                bindings_seen[key] = slot
                slots[slot] = _FIELDS[tool][field]
            bindings[field] = bindings_seen[key]
        steps.append({"tool": tool, "bindings": bindings})
    return json.dumps({"steps": steps, "slots": slots}, sort_keys=True)


def _candidates(recorder):
    events = recorder.trajectory.events
    counts = Counter()
    previous = None
    previous_start = -5
    for i, event in enumerate(events):
        if event.event_type != "model_request":
            continue
        turn = events[i:i + 4]
        if [e.event_type for e in turn] != _TURN or any(e.phase_id != event.phase_id for e in turn):
            continue
        observation = _successful_observation(recorder, turn)
        if (observation is not None and previous is not None and previous_start + 4 == i
                and events[previous_start].phase_id == event.phase_id and previous != observation):
            counts[_recipe(previous, observation)] += 1
        previous, previous_start = observation, i
    return counts


def learn_skill(source_rows):
    """Fit once on declared source tasks. Record every inspected task, even with zero matches."""
    rows = list(source_rows)
    if len(rows) < 2 or any(not isinstance(row, Mapping) or row.get("role") != "source" for row in rows):
        raise ValueError("fit requires at least two source rows and accepts only source rows")
    keys = ("task_id", "repository", "model")
    if any(not isinstance(row.get(k), str) or not row[k].strip() for row in rows for k in keys):
        raise ValueError("source task, repository and model identity are required")
    if len({r["task_id"] for r in rows}) != len(rows) or len({r["model"] for r in rows}) != 1:
        raise ValueError("use distinct source tasks from a single source model")
    support = Counter()
    occurrences = Counter()
    sources = []
    for row in sorted(rows, key=lambda r: r["task_id"]):
        path = Path(row["trajectory_path"])
        raw = path.read_bytes()
        trajectory = Trajectory.from_dict(json.loads(raw))
        header = trajectory.header
        if (not header.termination or header.task_ref.split("@", 1)[0] != row["task_id"]
                or header.model_version != row["model"]):
            raise ValueError("source trajectory must be finished and match the declared task and model")
        counts = _candidates(TrajectoryRecorder(path, trajectory))
        support.update(counts.keys())
        occurrences.update(counts)
        source = {k: row[k] for k in keys}
        source.update(task_ref=header.task_ref, trajectory_sha256=hashlib.sha256(raw).hexdigest())
        sources.append((source, counts))
    eligible = [recipe for recipe in support if support[recipe] >= 2]
    if not eligible:
        raise ValueError("no eligible two-step observation shared by two source tasks")
    best = min(eligible, key=lambda r: (-support[r], -occurrences[r], r))
    skill = {"schema": SCHEMA, **json.loads(best),
             "sources": [dict(source, occurrences=counts[best]) for source, counts in sources]}
    skill["sha256"] = canonical_hash(skill)
    validate_skill(skill)
    return skill


def validate_skill(skill):
    """Reject malformed or modified artifacts before admitting a tool to the runtime."""
    fields = {"schema", "steps", "slots", "sources", "sha256"}
    if not isinstance(skill, dict) or set(skill) != fields or skill["schema"] != SCHEMA:
        raise ValueError("invalid trace skill schema")
    if canonical_hash({k: v for k, v in skill.items() if k != "sha256"}) != skill["sha256"]:
        raise ValueError("trace skill digest mismatch")
    steps, slots = skill["steps"], skill["slots"]
    if not isinstance(steps, list) or len(steps) != 2 or not isinstance(slots, dict):
        raise ValueError("expected two steps with caller-supplied slots")
    used = set()
    for step in steps:
        if not isinstance(step, dict) or set(step) != {"tool", "bindings"} or not isinstance(step["tool"], str):
            raise ValueError("invalid observation step")
        tool, bindings = step["tool"], step["bindings"]
        if tool not in _FIELDS or not isinstance(bindings, dict) or "path" not in bindings:
            raise ValueError("unsupported observation step")
        for field, slot in bindings.items():
            if (field not in _FIELDS[tool] or slot not in (field, field + "_2")
                    or slots.get(slot) != _FIELDS[tool][field]):
                raise ValueError("invalid observation slot binding")
            used.add(slot)
    if used != set(slots):
        raise ValueError("unbound observation slot")
    sources = skill["sources"]
    if not isinstance(sources, list) or len(sources) < 2:
        raise ValueError("missing source provenance")
    source_fields = {"task_id", "task_ref", "repository", "model", "trajectory_sha256", "occurrences"}
    for source in sources:
        if (not isinstance(source, dict) or set(source) != source_fields
                or any(not isinstance(source[k], str) or not source[k].strip()
                       for k in source_fields - {"occurrences"})
                or type(source["occurrences"]) is not int or source["occurrences"] < 0
                or source["task_ref"].split("@", 1)[0] != source["task_id"]
                or not re.fullmatch(r"[0-9a-f]{64}", source["trajectory_sha256"])):
            raise ValueError("invalid source provenance")
    if (len({s["task_id"] for s in sources}) != len(sources)
            or len({s["trajectory_sha256"] for s in sources}) != len(sources)
            or len({s["model"] for s in sources}) != 1
            or sum(s["occurrences"] > 0 for s in sources) < 2):
        raise ValueError("expected support from distinct source tasks for a single model")
