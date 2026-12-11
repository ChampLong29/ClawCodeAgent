import unittest

from claw.benchmark.scaffold_pairs import summarize_pairs


def run_row(task="t", arm="base", **fields):
    return {
        "model": "m",
        "repository": "repo",
        "task_id": task,
        "arm": arm,
        "status": "completed",
        "success": False,
        **fields,
    }


class ScaffoldPairTests(unittest.TestCase):
    def test_matched_differences_including_discordant_and_tied_pairs(self):
        rows = []
        outcomes = [(False, True), (False, True), (True, False), (True, True), (False, False)]
        for task, (base, guard) in enumerate(outcomes):
            rows.extend([
                run_row(str(task), "base", success=base, tokens=10, tool_calls=2),
                run_row(str(task), "guard", success=guard, tokens=0 if task == 0 else None,
                        tool_calls=5),
            ])
        summary, = summarize_pairs(reversed(rows))["groups"]
        self.assertEqual(summary["complete_pairs"], 5)
        outcome_counts = [
            summary[key] for key in ("guard_wins", "guard_losses", "both_success", "both_failure")
        ]
        self.assertEqual(outcome_counts, [2, 1, 1, 1])
        self.assertEqual(summary["success_rate_delta"], 0.2)
        self.assertEqual((summary["mean_token_delta"], summary["token_pairs"]), (-10, 1))
        self.assertEqual((summary["mean_tool_call_delta"], summary["tool_call_pairs"]), (3, 5))

    def test_incomplete_cross_model_or_repository_pairs_are_not_combined(self):
        rows = [
            run_row("t", "base"),
            run_row("t", "guard", model="other"),
            run_row("t", "guard", repository="other"),
            run_row("u", "base", status="invalid", success=None),
            run_row("u", "guard", status="missing", success=None),
        ]
        groups = summarize_pairs(rows)["groups"]
        self.assertEqual(len(groups), 3)
        for group in groups:
            self.assertEqual(group["complete_pairs"], 0)
            self.assertIsNone(group["success_rate_delta"])
            self.assertIsNone(group["mean_token_delta"])
        group = next(g for g in groups if (g["model"], g["repository"]) == ("m", "repo"))
        self.assertEqual(group["planned_pairs"], 2)
        self.assertEqual(group["incomplete"], [
            {"task_id": "t", "base": "completed", "guard": "missing"},
            {"task_id": "u", "base": "invalid", "guard": "missing"},
        ])

    def test_duplicate_and_malformed_records(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            summarize_pairs([run_row(), run_row(success=True)])
        invalid = [None, {"model": " "}, run_row(status="failed"), run_row(arm="unknown"),
                   run_row(success=1), run_row(status="invalid", success=True),
                   run_row(tokens=True), run_row(tokens=-1), run_row(tool_calls="1")]
        for row in invalid:
            with self.subTest(row=row), self.assertRaises(ValueError):
                summarize_pairs([row])
        self.assertEqual(summarize_pairs([]), {"groups": []})
