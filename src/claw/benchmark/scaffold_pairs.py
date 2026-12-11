"""Paired, first-run comparisons of a scaffold intervention against its control."""

from collections import defaultdict
from collections.abc import Mapping


def summarize_pairs(rows):
    """Summarize guard minus base within each model, repository and task.

    The caller supplies one row per planned cell, including missing runs. A
    task with only one row is also reported as incomplete. Entirely absent
    tasks cannot be inferred from the observations.
    """
    groups = defaultdict(lambda: defaultdict(dict))
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("each run must be a mapping")
        for field in ("model", "repository", "task_id"):
            if not isinstance(row.get(field), str) or not row[field].strip():
                raise ValueError(f"missing or invalid {field}")
        arm = row.get("arm")
        status = row.get("status")
        if arm not in ("base", "guard") or status not in ("completed", "missing", "invalid"):
            raise ValueError(f"invalid arm or status: {arm!r}, {status!r}")
        if status == "completed":
            if type(row.get("success")) is not bool:
                raise ValueError("a completed run requires a boolean success")
        elif row.get("success") is not None:
            raise ValueError("only a completed run can have a success outcome")
        for field in ("tokens", "tool_calls"):
            value = row.get(field)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"{field} must be a nonnegative integer or null")

        group_key = (row["model"], row["repository"])
        task = row["task_id"]
        pair = groups[group_key][task]
        if arm in pair:
            raise ValueError(f"duplicate run for {group_key!r}, {task!r}, {arm!r}")
        pair[arm] = row

    summaries = []
    for (model, repository), tasks in sorted(groups.items()):
        outcomes = {"guard_wins": 0, "guard_losses": 0, "both_success": 0, "both_failure": 0}
        deltas = {"tokens": [], "tool_calls": []}
        incomplete = []
        for task, pair in sorted(tasks.items()):
            statuses = {arm: pair.get(arm, {}).get("status", "missing") for arm in ("base", "guard")}
            if any(status != "completed" for status in statuses.values()):
                incomplete.append({"task_id": task, **statuses})
                continue
            base, guard = pair["base"], pair["guard"]
            if base["success"] == guard["success"]:
                outcome = "both_success" if guard["success"] else "both_failure"
            else:
                outcome = "guard_wins" if guard["success"] else "guard_losses"
            outcomes[outcome] += 1
            for field, differences in deltas.items():
                if base.get(field) is not None and guard.get(field) is not None:
                    differences.append(guard[field] - base[field])

        complete = sum(outcomes.values())
        success_change = outcomes["guard_wins"] - outcomes["guard_losses"]
        summary = {
            "model": model,
            "repository": repository,
            "planned_pairs": len(tasks),
            "complete_pairs": complete,
            **outcomes,
            "success_rate_delta": success_change / complete if complete else None,
            "incomplete": incomplete,
        }
        for field, label in (("tokens", "token"), ("tool_calls", "tool_call")):
            differences = deltas[field]
            summary[f"{label}_pairs"] = len(differences)
            summary[f"mean_{label}_delta"] = sum(differences) / len(differences) if differences else None
        summaries.append(summary)
    return {"groups": summaries}
