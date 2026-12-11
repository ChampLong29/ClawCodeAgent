"""Induce a frozen observation tool from source Episodes and transfer it to a new repository."""

import argparse
import json
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from claw.benchmark.trace_skills import learn_skill, validate_skill
from claw.data_pipeline.scaffold_cell import run_cell
from tools.scaffold_matrix import BENCHMARK, ENVIRONMENTS, digest, read_json, revision, write_json


def catalog():
    selection = read_json(BENCHMARK / "pilot-selection.json")
    return selection["dataset_revision"], {row["instance_id"]: row for row in selection["selected"]}


def source_row(directory, dataset_revision, tasks):
    """Recover identity and the local trajectory from a possibly relocated SWE collector archive."""
    root = directory.resolve()
    manifest = read_json(root / "collection-manifest.json")
    spec = read_json(root / "task-spec.json")
    task_id = spec["task_id"]
    task = tasks.get(task_id)
    if (not task or manifest["suite_id"] != "swe-bench-lite-dev-pilot"
            or manifest["split"] != "dev" or manifest["suite_version"] != dataset_revision
            or manifest["task_ids"] != [task_id] or spec["family_id"] != "swe-bench-lite:" + task["repo"]):
        raise ValueError(f"source archive disagrees with the frozen task catalog: {root}")
    refs = manifest["trajectory_refs"]
    if len(refs) != 1:
        raise ValueError("expected one archived trajectory per SWE collection")
    parts = PurePosixPath(refs[0].replace("\\", "/")).parts
    if len(parts) < 3 or parts[-3] != "episodes" or parts[-2] in {".", ".."} or parts[-1] != "trajectory.json":
        raise ValueError("unexpected trajectory reference in SWE archive")
    path = root.joinpath(*parts[-3:]).resolve()
    if root not in path.parents or not path.is_file():
        raise ValueError("missing trajectory in local SWE archive")
    episode = read_json(path.parent / "episode.json")
    header = read_json(path)["header"]
    if (episode["episode_id"] != path.parent.name
            or episode["task_ref"] != f"{task_id}@{spec['task_version']}"
            or header["episode_id"] != episode["episode_id"]
            or header["task_ref"] != episode["task_ref"]
            or header["model_version"] != manifest["model_ref"]
            or episode["current_state"] != "ARCHIVED"):
        raise ValueError("episode is incomplete or belongs to a different task")
    return {"role": "source", "task_id": task_id, "repository": task["repo"],
            "model": manifest["model_ref"], "trajectory_path": path}


def fit(sources, out):
    dataset_revision, tasks = catalog()
    skill = learn_skill([source_row(source, dataset_revision, tasks) for source in sources])
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json(out, skill)
    return {"skill": str(out), "sha256": skill["sha256"], "steps": skill["steps"],
            "sources": len(skill["sources"])}


def transfer_protocol(skill, target_task, model, backend_version):
    validate_skill(skill)
    dataset_revision, tasks = catalog()
    task = tasks.get(target_task)
    environment = read_json(ENVIRONMENTS)["tasks"].get(target_task)
    if not task or not environment:
        raise ValueError("target needs a catalog entry and pinned task environment")
    if not model.strip() or not backend_version.strip():
        raise ValueError("supply the deployed target model name and backend version")
    sources = skill["sources"]
    if any(source["repository"].casefold() == task["repo"].casefold()
           or source["task_id"] == target_task for source in sources):
        raise ValueError("target repository must be disjoint from all archives used to fit the skill")
    for source in sources:
        source_task = tasks.get(source["task_id"])
        if source_task and source_task["repo"].casefold() != source["repository"].casefold():
            raise ValueError("skill source repository disagrees with the public task catalog")
    source_models = sorted({source["model"] for source in sources})
    # Deterministic rotation avoids always putting the executable condition last.
    arms = ["base", "hint", "learned"]
    offset = int(digest([target_task, model])[:8], 16) % len(arms)
    return {
        "schema": "claw.trace_skill_transfer.v1", "generation_commit": revision(),
        "skill_sha256": skill["sha256"], "source_models": source_models,
        "source_repositories": sorted({s["repository"] for s in sources}),
        "declared_model_transfer": model not in source_models,
        "target": {"task_id": target_task, "repository": task["repo"], "model": model,
                   "backend_version": backend_version, "base_commit": task["base_commit"]},
        "dataset_revision": dataset_revision, "environment": environment,
        "arms": arms[offset:] + arms[:offset],
    }


def summarize(results):
    """Direct within-task contrasts. Keep quality, model decisions and implementation work separate."""
    comparisons = {}
    for control, treatment in (("base", "hint"), ("hint", "learned"), ("base", "learned")):
        a, b = results.get(control), results.get(treatment)
        label = f"{treatment}_minus_{control}"
        if not a or not b or any(r["status"] != "completed" for r in (a, b)):
            comparisons[label] = {"status": "incomplete"}
        elif not a.get("comparison_fingerprint") or a["comparison_fingerprint"] != b.get("comparison_fingerprint"):
            comparisons[label] = {"status": "invalid", "reason": "controls differ"}
        else:
            delta = {"status": "paired", "success_delta": int(b["success"]) - int(a["success"])}
            for metric in ("tokens", "model_calls", "tool_calls", "total_primitive_dispatches"):
                delta[metric + "_delta"] = (b[metric] - a[metric]
                                            if a.get(metric) is not None and b.get(metric) is not None else None)
            comparisons[label] = delta
    return comparisons


def transfer(args):
    skill = read_json(args.skill)
    plan = transfer_protocol(skill, args.target_task, args.model, args.backend_version)
    if args.plan_only:
        return {"plan_sha256": digest(plan), "protocol": plan}
    if args.output is None or args.api_config_root is None:
        raise ValueError("execution requires --output and --api-config-root")
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    write_json(root / "protocol.json", {"sha256": digest(plan), "protocol": plan})
    write_json(root / "skill.json", skill)
    results = {}
    for arm in plan["arms"]:
        result = run_cell(model=args.model, backend_version=args.backend_version, task_id=args.target_task,
                          arm=arm, benchmark_root=BENCHMARK, api_config_root=args.api_config_root,
                          output_root=root / arm, generation_commit=plan["generation_commit"],
                          trace_skill=None if arm == "base" else skill)
        if result["status"] == "completed":
            result["total_primitive_dispatches"] = (
                result["tool_calls"] - result["trace_skill_calls"] + result["nested_primitive_dispatches"]
            )
        write_json(root / f"{arm}.json", result)
        results[arm] = result
        if result["status"] == "invalid":
            break
    report = {"plan_sha256": digest(plan), "output": str(root),
              "status": {arm: results.get(arm, {}).get("status", "missing") for arm in plan["arms"]},
              "comparisons": summarize(results)}
    metrics = ("success", "tokens", "model_calls", "tool_calls", "trace_skill_calls",
               "nested_primitive_dispatches", "total_primitive_dispatches", "reason")
    report["observations"] = {
        arm: {key: row[key] for key in metrics if key in row} for arm, row in results.items()
    }
    write_json(root / "report.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    train = subs.add_parser("fit", help="mine independent source episodes; never runs a model")
    train.add_argument("--source", action="append", type=Path, required=True, help="one SWE collector output directory")
    train.add_argument("--out", type=Path, required=True, help="new frozen skill JSON file")
    run = subs.add_parser("transfer", help="compare atomic, recipe-only and executable conditions")
    run.add_argument("--skill", type=Path, required=True)
    run.add_argument("--target-task", required=True)
    run.add_argument("--model", required=True)
    run.add_argument("--backend-version", required=True)
    run.add_argument("--api-config-root", type=Path)
    run.add_argument("--output", type=Path, help="fresh experiment directory")
    run.add_argument("--plan-only", action="store_true", help="validate and show the protocol without model calls")
    args = parser.parse_args()
    try:
        result = fit(args.source, args.out) if args.command == "fit" else transfer(args)
    except (KeyError, ValueError, OSError, RuntimeError) as exc:
        parser.exit(2, f"trace skill experiment: {exc}\n")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return int(any(row["status"] != "paired" for row in result.get("comparisons", {}).values()))


if __name__ == "__main__":
    sys.exit(main())
