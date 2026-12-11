"""Expose a frozen observation recipe as advice or one model-visible tool."""

from copy import deepcopy
import json
from pathlib import Path
from uuid import uuid4

from ..agent_tools import (
    AgentTool, ToolRegistry, _code_outline, _list_dir, _read_file,
    default_tool_registry, execute_tool,
)
from ..microcompact import truncate_tool_result
from .trace_skills import validate_skill


TOOL_NAME = "trace_observe"
# Each primitive executes the original read-only handler. Avoid giving a
# workspace plugin or a tool alias the authority of a validated primitive.
_HANDLERS = {"read_file": _read_file, "code_outline": _code_outline, "list_dir": _list_dir}
_TYPES = {"string": str, "integer": int, "boolean": bool}
_CONTEXT_KEYS = {"_cwd", "permissions", "_command_runner", "_sandbox_backend", "_sandbox_handle"}
# Two 2,000-character primitive results plus JSON escaping and step metadata.
# A larger outer envelope preserves the same primitive views as separate calls.
_MAX_ENVELOPE_CHARS = 32000


def _recipe_text(steps):
    calls = []
    for step in steps:
        args = ", ".join(f"{key}=${slot}" for key, slot in sorted(step["bindings"].items()))
        calls.append(f"{step['tool']}({args})")
    return ("When these observations are useful together and all inputs are known, "
            "use this ordered recipe: " + " then ".join(calls) + ".")


def install_trace_skill_hint(agent, packet):
    """Add the frozen recipe to this agent's prompt without adding a tool."""
    validate_skill(packet)
    _install_hint(agent, packet["steps"])


def _install_hint(agent, steps):
    text = _recipe_text(steps)

    def add_recipe(event):
        return {"payload_updates": {"system_prompt": event.payload["system_prompt"] + "\n\n" + text}}

    agent.event_bus.on("before_agent_start", add_recipe, name="trace_skill_hint")


def _available(agent, registry, name):
    tool = registry.get(name)
    return (name in _HANDLERS and tool is not None and tool.handler is _HANDLERS[name]
            and not agent._tool_is_blocked(name) and name not in agent._tool_aliases)


def _check_path(cwd, name, path):
    root = Path(cwd).resolve()
    target = (root / path).resolve(strict=True)
    if not target.is_relative_to(root):
        raise ValueError("observation path leaves the workspace")
    if name == "list_dir":
        if not target.is_dir():
            raise ValueError("list_dir requires a directory")
        # The built-in list_dir stats each entry, including symlinks.
        if any(entry.is_symlink() and not entry.resolve().is_relative_to(root)
               for entry in target.iterdir()):
            raise ValueError("directory contains an external symlink")
    elif not target.is_file():
        raise ValueError("observation requires a regular file")


def install_trace_skill(agent, packet):
    """Install one read-only tool on this agent. No default registry mutation."""
    packet = deepcopy(packet)
    validate_skill(packet)
    steps, slots = packet["steps"], packet["slots"]
    parent = agent.tool_registry or default_tool_registry()
    registry = ToolRegistry(tools=dict(parent.tools))
    if registry.get(TOOL_NAME) is not None or TOOL_NAME in agent._tool_aliases:
        raise ValueError(f"tool name already in use: {TOOL_NAME}")
    if any(not _available(agent, registry, step["tool"]) for step in steps):
        raise ValueError("recipe requires an unavailable or replaced primitive")

    def observe(**kwargs):
        supplied = {k: v for k, v in kwargs.items() if k not in _CONTEXT_KEYS}
        result = {"ok": True, "steps": [], "primitive_dispatches": 0}
        try:
            if set(supplied) != set(slots) or any(
                type(supplied[k]) is not _TYPES[t] for k, t in slots.items()
            ):
                raise ValueError("supply exactly the declared input slots and types")
            permissions = {**(agent.permissions or {}), "restrict_workspace": True}
            context = agent._tool_execution_context(permissions)
            for step in steps:
                name = step["tool"]
                if not _available(agent, registry, name):
                    raise ValueError(f"unavailable observation primitive: {name}")
                args = {key: supplied[slot] for key, slot in step["bindings"].items()}
                call = {"call_id": uuid4().hex, "tool_name": name, "actual_tool_name": name,
                        "parent_tool": TOOL_NAME, "arguments": args}
                before = agent._emit_runtime_event("before_tool_call", call)
                if before.cancelled:
                    raise ValueError(before.reason or "primitive cancelled by policy")
                args = before.event.payload["arguments"]
                # Hooks may update arguments. Validate again so overrides never
                # become reserved handler/context kwargs or bypass the workspace.
                if not isinstance(args, dict) or set(args) != set(step["bindings"]) or any(
                    type(args[k]) is not _TYPES[slots[v]] for k, v in step["bindings"].items()
                ):
                    raise ValueError("primitive arguments differ from the frozen recipe schema")
                _check_path(context.cwd, name, args["path"])
                result["primitive_dispatches"] += 1
                child = execute_tool(name, args, context=context)
                body = json.dumps(child.result) if child.ok else f"Error: {child.error}"
                event = agent._emit_runtime_event(
                    "tool_result", {**call, **child.to_dict(), "result_text": body}
                )
                body = str(event.event.payload.get("result_text", body))
                observation = truncate_tool_result(body)
                result["steps"].append({"tool": name, "ok": child.ok,
                                        "observation": observation, "original_chars": len(body),
                                        "truncated": observation != body})
                if not child.ok:
                    raise ValueError(f"{name}: {observation[:300]}")
        except (OSError, RuntimeError, ValueError) as exc:
            result.update(ok=False, error=str(exc)[:300])
        return result

    parameters = {"type": "object", "properties": {k: {"type": t} for k, t in slots.items()},
                  "required": sorted(slots), "additionalProperties": False}
    registry.register(AgentTool(
        TOOL_NAME, "Execute the observation recipe from the system prompt in one call.",
        parameters, observe, max_result_chars=_MAX_ENVELOPE_CHARS,
    ))
    _install_hint(agent, steps)
    agent.tool_registry = registry
    permissions = dict(agent.permissions or {})
    if permissions.get("allowed_tools") is not None:
        permissions["allowed_tools"] = [*permissions["allowed_tools"], TOOL_NAME]
    agent.permissions = permissions
