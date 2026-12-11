"""Plan, run, and report paired Claw scaffold experiments on SWE-bench Lite Dev."""

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
BENCHMARK = ROOT / "benchmarks/swe_bench_lite"
ENVIRONMENTS = ROOT / "configs/integrations/swe-bench-lite-runtime-environments-v1.json"
ARMS = ("base", "guard")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def write_json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write("\n")


def revision():
    paths = ["src/claw", "tools", "benchmarks/swe_bench_lite", str(ENVIRONMENTS.relative_to(ROOT))]
    changed = subprocess.check_output(
        ["git", "status", "--porcelain", "--", *paths], cwd=ROOT, text=True
    )
    if changed.strip():
        raise ValueError("commit experiment code and versioned inputs before freezing or running the plan")
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()


def build_plan(source_model, transfer_models, source_tasks, transfer_tasks, generation_commit):
    selected = read_json(BENCHMARK / "pilot-selection.json")
    catalog = {row["instance_id"]: row for row in selected["selected"]}
    environments = read_json(ENVIRONMENTS)["tasks"]
    models = []
    for name, version in [source_model, *transfer_models]:
        if not name.strip() or not version.strip() or any(m["model"] == name for m in models):
            raise ValueError("models need unique names and non-empty backend revisions")
        models.append({"model": name, "backend_version": version, "role": "transfer" if models else "source"})
    tasks = []
    for role, ids in (("source", source_tasks), ("transfer", transfer_tasks)):
        for task_id in ids:
            if task_id not in catalog or task_id not in environments:
                raise ValueError(f"task lacks a frozen selection or runtime environment: {task_id}")
            if any(task["task_id"] == task_id for task in tasks):
                raise ValueError(f"duplicate task {task_id}")
            task = catalog[task_id]
            if any(t["role"] != role and t["repository"] == task["repo"] for t in tasks):
                raise ValueError("source and transfer repositories must be disjoint")
            tasks.append({"task_id": task_id, "repository": task["repo"], "base_commit": task["base_commit"],
                          "environment": environments[task_id], "role": role})
    return {"schema": "claw.scaffold_matrix.v1", "generation_commit": generation_commit,
            "dataset_revision": selected["dataset_revision"], "models": models, "tasks": tasks,
            "treatment": "reject_repeated_readonly_actions", "arms": list(ARMS)}


def cells(plan):
    for i, model in enumerate(plan["models"]):
        for j, task in enumerate(plan["tasks"]):
            arms = ARMS if (i + j) % 2 == 0 else tuple(reversed(ARMS))
            for arm in arms:
                yield {"model": model["model"], "repository": task["repository"],
                       "task_id": task["task_id"], "arm": arm}


def cell_dir(root, cell):
    return root / "cells" / digest(cell)


def freeze(args):
    plan = build_plan(args.source_model, args.transfer_model, args.source_task, args.transfer_task, revision())
    args.root.mkdir(parents=True, exist_ok=False)
    write_json(args.root / "plan.json", {"sha256": digest(plan), "protocol": plan})
    return {"plan_sha256": digest(plan), "cells": list(cells(plan))}


def load_plan(root):
    envelope = read_json(root / "plan.json")
    plan = envelope["protocol"]
    if plan["schema"] != "claw.scaffold_matrix.v1" or digest(plan) != envelope["sha256"]:
        raise ValueError("plan schema or checksum mismatch")
    return plan


def execute(args):
    from claw.data_pipeline.scaffold_cell import run_cell

    plan = load_plan(args.root)
    if revision() != plan["generation_commit"]:
        raise ValueError("checkout differs from the frozen generation commit")
    versions = {m["model"]: m["backend_version"] for m in plan["models"]}
    if args.model not in versions:
        raise ValueError("model is absent from the frozen plan")
    outcomes = []
    for cell in cells(plan):
        if cell["model"] != args.model:
            continue
        folder = cell_dir(args.root, cell)
        # Claim each first attempt before doing any external work. Results appear atomically.
        try:
            folder.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            continue
        try:
            result = run_cell(model=args.model, backend_version=versions[args.model], task_id=cell["task_id"],
                              arm=cell["arm"], benchmark_root=BENCHMARK, api_config_root=args.api_config_root,
                              output_root=folder / "episode", generation_commit=plan["generation_commit"])
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"{cell['task_id']} {cell['arm']}: {exc}", file=sys.stderr)
            result = {"status": "invalid", "error_type": type(exc).__name__}
        packet = {"plan_sha256": digest(plan), "cell": cell, "result": result}
        pending = folder / "result.tmp"
        write_json(pending, packet)
        pending.replace(folder / "result.json")
        outcome = {**cell, "status": result["status"]}
        if "reason" in result:
            outcome["reason"] = result["reason"]
        outcomes.append(outcome)
        if result["status"] == "invalid":
            break
    return {"attempts": outcomes}


def report(root):
    from claw.benchmark.scaffold_pairs import summarize_pairs

    plan = load_plan(root)
    plan_hash = digest(plan)
    rows = []
    fingerprints = {}
    model_identities = {}
    for cell in cells(plan):
        folder = cell_dir(root, cell)
        path = folder / "result.json"
        result = {"status": "missing"}
        if folder.exists():
            result["reason"] = "claimed_without_result"
        if path.is_file():
            packet = read_json(path)
            if packet["plan_sha256"] != plan_hash or packet["cell"] != cell:
                raise ValueError(f"result does not belong to the frozen cell: {path}")
            result = packet["result"]
            if result["status"] == "completed":
                fingerprint = result.get("comparison_fingerprint")
                if not isinstance(fingerprint, str) or not fingerprint:
                    raise ValueError(f"missing comparison fingerprint: {path}")
                key = (cell["model"], cell["task_id"])
                fingerprints.setdefault(key, set()).add(fingerprint)
                endpoint = result.get("endpoint_fingerprint")
                if endpoint:
                    identity = (endpoint, result.get("response_model"), result.get("system_fingerprint"))
                    model_identities.setdefault(cell["model"], set()).add(identity)
        rows.append({**result, **cell})
    for row in rows:
        if row["status"] != "completed":
            continue
        if (len(fingerprints[(row["model"], row["task_id"])]) > 1
                or len(model_identities.get(row["model"], ())) > 1):
            row.update(status="invalid", success=None, reason="mismatched controls")
    summary = summarize_pairs(rows)
    model_roles = {m["model"]: m["role"] for m in plan["models"]}
    repo_roles = {t["repository"]: t["role"] for t in plan["tasks"]}
    for group in summary["groups"]:
        group.update(model_role=model_roles[group["model"]], repository_role=repo_roles[group["repository"]])
    return {"plan_sha256": plan_hash, **summary, "rows": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("plan", help="freeze disjoint source/transfer repositories, no inference")
    create.add_argument("--source-model", nargs=2, metavar=("MODEL", "REVISION"), required=True)
    create.add_argument("--transfer-model", nargs=2, metavar=("MODEL", "REVISION"), action="append", required=True)
    create.add_argument("--source-task", action="append", required=True)
    create.add_argument("--transfer-task", action="append", required=True)
    run = commands.add_parser("run", help="execute outstanding cells for one configured model")
    run.add_argument("--model", required=True)
    run.add_argument("--api-config-root", type=Path, required=True)
    show = commands.add_parser("report", help="report paired outcomes and coverage, no inference")
    for command in (create, run, show):
        command.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "plan":
            result = freeze(args)
        elif args.command == "run":
            result = execute(args)
        else:
            result = report(args.root)
        print(json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False))
        if args.command == "run" and any(r["status"] == "invalid" for r in result["attempts"]):
            return 1
        return 0
    except (KeyError, ValueError, OSError, subprocess.CalledProcessError) as exc:
        parser.exit(2, f"scaffold matrix: {exc}\n")


if __name__ == "__main__":
    sys.exit(main())
