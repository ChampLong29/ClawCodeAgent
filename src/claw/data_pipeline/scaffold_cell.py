"""Execute one fresh, single-variable SWE-bench Lite scaffold experiment."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from ..api_config import APIConfigRuntime, APIProvider
from ..benchmark.runner import BenchmarkError
from ..container_runtime import OCIContainerConfig, OCIContainerRunner
from ..experiment.schemas import canonical_hash
from ..openai_compat import OpenAICompatClient
from ..trajectory.recorder import TrajectoryRecorder
from .swe_bench_collection import collect_swe_bench_lite_dev_episode
from .swe_bench_runtime_comparison import resolve_claw_ablation_profile


_ROOT = Path(__file__).resolve().parents[3]
_ENVIRONMENTS = (
    _ROOT / "configs/integrations/swe-bench-lite-runtime-environments-v1.json"
)
_EVALUATOR = _ROOT / "tools/evaluate_swe_bench_lite_candidate.py"


def _read(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def resolve_scaffold_profile(arm: str) -> Dict[str, Any]:
    """Return an independent profile with the experiment's only treatment."""
    if arm not in {"base", "guard"}:
        raise BenchmarkError("unknown scaffold arm")
    profile = resolve_claw_ablation_profile("base")
    profile["reject_repeated_readonly_actions"] = arm == "guard"
    return profile


def _trace_facts(path: Path) -> Dict[str, Any]:
    recorder = TrajectoryRecorder.open(path)
    trajectory = recorder.trajectory
    termination = trajectory.header.termination
    if termination is None or termination.reason in {"failed", "timeout"}:
        raise BenchmarkError("runtime did not finish a valid model episode")
    responses = []
    tests_seen = False
    policy_stop = False
    guard_rejections = 0
    composite_calls = 0
    nested_dispatches = 0
    for event in trajectory.events:
        if event.event_type == "model_response":
            responses.append(recorder.resolve_payload(event))
        elif event.event_type == "runtime_stop":
            policy_stop = recorder.resolve_payload(event).get("reason") in {
                "repeated_readonly_action",
                "model_output_truncated",
            }
        elif event.event_type == "test_result":
            checks = recorder.resolve_payload(event)["test_result"]["commands"]
            tests_seen = bool(checks) and all(
                check.get("evaluation_prepared") is True
                and check.get("tests_executed") is True
                and not check.get("sandbox_error_code")
                for check in checks
            )
        elif event.event_type == "tool_result":
            tool = recorder.resolve_payload(event)
            if tool.get("rejected_before_dispatch"):
                guard_rejections += int(tool.get("repeated_action") is True)
                continue
            if tool.get("actual_tool_name") == "trace_observe" and not tool.get("hook_cancelled"):
                composite_calls += 1
                result = tool.get("result")
                if isinstance(result, dict) and "primitive_dispatches" in result:
                    count = result["primitive_dispatches"]
                    if type(count) is not int or count < 0:
                        raise BenchmarkError("invalid composite dispatch count")
                    nested_dispatches += count
                elif tool.get("ok"):
                    raise BenchmarkError("missing composite dispatch evidence")
            if tool.get("actual_tool_name") == "bash":
                result = tool.get("result")
                if tool.get("ok") and (
                    not isinstance(result, dict)
                    or result.get("execution_backend") != "oci-container"
                ):
                    raise BenchmarkError("dispatched shell lacks OCI evidence")
                if isinstance(result, dict):
                    stage = result.get("failure_stage")
                    if stage not in (None, "", "task_command") or result.get(
                        "container_cleanup_returncode"
                    ) not in (None, 0):
                        raise BenchmarkError("OCI shell infrastructure failed")
    if not responses or not tests_seen:
        raise BenchmarkError("missing model response or independent SWE test evidence")
    if termination.reason == "cancelled" and not (
        policy_stop or termination.detail == "Max turns reached"
    ):
        raise BenchmarkError("interrupted episode has no policy or budget stop")
    providers = [response.get("provider_metadata", {}) for response in responses]
    if any(p.get("protocol") != "openai_chat_completions" for p in providers):
        raise BenchmarkError("response protocol differs from frozen protocol")
    observed_models = {p.get("response_model") for p in providers}
    if len(observed_models) != 1 or not all(
        isinstance(name, str) and name.strip() for name in observed_models
    ):
        raise BenchmarkError("provider model identity is missing or inconsistent")
    fingerprints = {
        p.get("system_fingerprint") for p in providers if p.get("system_fingerprint")
    }
    if len(fingerprints) > 1:
        raise BenchmarkError("provider fingerprint changed during episode")
    usages = [response.get("usage", {}) for response in responses]
    # OpenAICompatClient uses zeros for missing provider usage. Never charge
    # zero for an unmetered response or report a partial total as complete.
    tokens = None
    if all(
        usage.get("input_tokens", 0) > 0 and "output_tokens" in usage
        for usage in usages
    ):
        tokens = sum(usage["input_tokens"] + usage["output_tokens"] for usage in usages)
    return {
        "response_model": observed_models.pop(),
        "guard_rejections": guard_rejections,
        "model_calls": len(responses),
        "trace_skill_calls": composite_calls,
        "nested_primitive_dispatches": nested_dispatches,
        "system_fingerprint": next(iter(fingerprints), None),
        "tokens": tokens,
    }


def run_cell(
    *,
    model: str,
    backend_version: str,
    task_id: str,
    arm: str,
    benchmark_root: Path,
    api_config_root: Path,
    output_root: Path,
    generation_commit: str,
    trace_skill: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Return a packet for one declared arm. A used output path is never reused."""
    output = Path(output_root).resolve()
    packet = {
        "status": "invalid",
        "success": None,
        "tokens": None,
        "tool_calls": None,
        "model": model,
        "backend_version": backend_version,
        "task_id": task_id,
        "arm": arm,
        "generation_commit": generation_commit,
        "archive": str(output),
    }
    if output.exists():
        raise FileExistsError(output)
    try:
        skill_arm = arm in {"hint", "learned"}
        if skill_arm != (trace_skill is not None):
            raise BenchmarkError("only the hint and learned arms require a frozen trace skill")
        if skill_arm:
            from ..benchmark.trace_skills import validate_skill

            validate_skill(trace_skill)
            packet["trace_skill_sha256"] = trace_skill["sha256"]
        profile = resolve_scaffold_profile("base" if skill_arm else arm)
        if not backend_version.strip() or not generation_commit.strip():
            raise BenchmarkError("missing model or code revision")
        environments = _read(_ENVIRONMENTS)
        if environments["schema_version"] != "swe_bench_lite_runtime_environments.v1":
            raise BenchmarkError("unsupported task environment schema")
        env = environments["tasks"][task_id]
        if not re.fullmatch(r"[^@\s]+@sha256:[A-Fa-f0-9]{64}", env["image"]):
            raise BenchmarkError("task image must be digest-pinned")
        if not env["allow_paths"] or not env["task_python"] or not _EVALUATOR.is_file():
            raise BenchmarkError("missing evaluator or task environment")
        config = APIConfigRuntime(cwd=str(Path(api_config_root).resolve())).get_config()
        if (
            config.model != model
            or not config.api_key
            or config.provider == APIProvider.ANTHROPIC
        ):
            raise BenchmarkError(
                "active OpenAI-compatible endpoint must match frozen model"
            )
        endpoint = urlsplit(config.base_url)
        if endpoint.scheme not in {"http", "https"} or not endpoint.hostname:
            raise BenchmarkError("invalid provider endpoint")
        endpoint_fingerprint = canonical_hash(
            [
                endpoint.scheme,
                endpoint.hostname,
                endpoint.port,
                endpoint.path.rstrip("/"),
            ]
        )
        packet["endpoint_fingerprint"] = endpoint_fingerprint
        runner = OCIContainerRunner(
            OCIContainerConfig(
                image=env["image"], engine="docker", ephemeral_workspace=True
            )
        )
        runner.verify_disposable_workspace_contract()
        decoding = dict(
            temperature=0.0,
            max_tokens=4096,
            max_turns=24,
            max_total_tokens=250000,
            thinking_mode="disabled",
            timeout_seconds=900.0,
        )
        collection = collect_swe_bench_lite_dev_episode(
            benchmark_root=benchmark_root,
            instance_id=task_id,
            python_executable=None,
            evaluator_script=_EVALUATOR,
            output_root=output,
            generation_commit=generation_commit,
            api_config_root=api_config_root,
            model_ref=model,
            **decoding,
            **profile,
            tool_version="tool-schema.v4",
            prompt_version="swe-bench-lite-dev.runtime-ablation.v2",
            verifier_version="verifier-policy.v3",
            config_version=f"scaffold-{arm}.v1",
            allowed_path_patterns=env["allow_paths"],
            agent_command_runner=runner,
            model_client=OpenAICompatClient(
                base_url=config.base_url, model=model, api_key=config.api_key
            ),
            sandbox_backend_name="docker",
            sandbox_image=env["image"],
            sandbox_python_executable=env["task_python"],
            sandbox_evaluator_python_executable=env.get("evaluator_python"),
            require_initial_test_evidence=True,
            trace_skill=trace_skill,
            trace_skill_mode=arm if skill_arm else None,
        )
        episode = collection.episodes[0]
        packet.update(
            collection_manifest_ref=str(collection.manifest_path),
            trajectory_ref=episode.trajectory_ref,
            verification_ref=episode.verification_ref,
        )
        contract = _read(output / "environment-contract.json")
        if (
            contract.get("status") != "passed"
            or not contract.get("image_identity")
            or contract.get("agent_shell_workspace", {}).get("status") != "passed"
            or contract.get("image_reference") != env["image"]
            or not episode.tests_executed
            or not episode.evaluation_prepared
        ):
            raise BenchmarkError(
                "environment, Agent Shell, or verifier failed admission"
            )
        if not episode.verification_ref or not Path(episode.verification_ref).is_file():
            raise BenchmarkError("missing independent verification archive")
        facts = _trace_facts(Path(episode.trajectory_ref))
        # Config version names and guard state intentionally vary between arms.
        controls = {
            "model": model,
            "declared_backend_version": backend_version,
            "provider_protocol": "openai_chat_completions",
            "endpoint": endpoint_fingerprint,
            "response_model": facts["response_model"],
            "system_fingerprint": facts["system_fingerprint"],
            "generation_commit": generation_commit,
            "environment": env,
            "image_identity": contract.get("image_identity"),
            "decoding": decoding,
            "profile": resolve_claw_ablation_profile("base"),
            "task_fingerprint": _read(output / "evaluator-fingerprint.json"),
            "evaluator_sha256": hashlib.sha256(_EVALUATOR.read_bytes()).hexdigest(),
            "runtime_version": collection.manifest.runtime_version,
            "tool_version": collection.manifest.tool_version,
            "prompt_version": collection.manifest.prompt_version,
            "verifier_version": collection.manifest.verifier_version,
        }
        packet.update(
            status="completed",
            success=episode.success,
            tool_calls=episode.behavior_diagnostics["tool_calls"],
            comparison_fingerprint=canonical_hash(controls),
            controls=controls,
            **facts,
        )
    except FileExistsError:
        raise
    except Exception as exc:
        # Do not export provider responses or request URLs that might carry credentials.
        packet["reason"] = (
            str(exc) if isinstance(exc, BenchmarkError) else type(exc).__name__
        )
    return packet
