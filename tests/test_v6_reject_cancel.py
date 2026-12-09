"""Decision tests for reusable-v6-reject-cancel.yml (merglbot-core/github#1123).

The handler is inline Python inside the reusable workflow so that callers need no checkout of
this repository; the test extracts the block between its BEGIN/END markers and loads it.
"""

import json
import os
from pathlib import Path
import tempfile
import textwrap
import types
import unittest
from unittest import mock

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "reusable-v6-reject-cancel.yml"
REPO = "merglbot-core/infra"
HEAD = "a" * 40
OTHER = "b" * 40


def load_handler():
    text = WORKFLOW.read_text(encoding="utf-8")
    start = text.rindex("\n", 0, text.index("# BEGIN v6_reject_cancel")) + 1
    end = text.index("# END v6_reject_cancel")
    module = types.ModuleType("v6_reject_cancel")
    exec(compile(textwrap.dedent(text[start:end]), str(WORKFLOW), "exec"), module.__dict__)
    return module


H = load_handler()


def summary(**overrides):
    values = {
        "MERGLBOT_REVIEW_SOURCE": f"{REPO}#7", "MERGLBOT_REVIEW_HEAD_SHA": HEAD,
        "MERGLBOT_MARKER_STATUS": "parseable_receipt", "MERGLBOT_REVIEW_VERDICT": "changes_required",
        "MERGLBOT_AUTONOMOUS_NEXT_ACTION": "fix_findings", "MERGLBOT_ACTIONABLE_FINDINGS_COUNT": "4",
        "MERGLBOT_LOCAL_PRIMARY_ENGINE_EVIDENCE": "codex:fail,claude:pass"}
    values.update(overrides)
    return "\n".join(f"<!-- {key}: {value} -->" for key, value in values.items() if value is not None)


def v6_run(run_id=1, completed_at="2026-12-08T10:00:00Z", app=3518182, status="completed", text=None, name=None):
    return {"id": run_id, "name": name or "Merglbot PR Assistant v6", "app": {"id": app}, "status": status,
            "completed_at": completed_at if status == "completed" else None, "output": {"summary": text or summary()}}


def wf_run(run_id, path=".github/workflows/ci.yml", status="in_progress", conclusion=None,
           head=HEAD, event="pull_request", attempt=1, prs=(7,)):
    return {"id": run_id, "path": path, "status": status, "conclusion": conclusion, "head_sha": head,
            "event": event, "run_attempt": attempt, "pull_requests": [{"number": n} for n in prs]}


class SelectorTests(unittest.TestCase):
    def test_newest_completed_by_completed_at_then_id(self):
        runs = [v6_run(5, "2026-12-08T10:00:00Z"), v6_run(9, "2026-12-08T10:00:00Z"), v6_run(3, "2026-12-08T09:00:00Z")]
        self.assertEqual(H.select_receipt(runs), ("selected", runs[1]))

    def test_foreign_publisher_with_the_same_name_blocks_everything(self):
        self.assertEqual(H.select_receipt([v6_run(1), v6_run(2, app=1)])[0], "publisher_mismatch")

    def test_any_active_v6_run_means_pending(self):
        self.assertEqual(H.select_receipt([v6_run(1), v6_run(2, status="in_progress")])[0], "pending")

    def test_other_check_names_are_ignored(self):
        self.assertEqual(H.select_receipt([v6_run(1, name="ci", app=15368)])[0], "no_v6_run")


class ClassifyTests(unittest.TestCase):
    def classify(self, **overrides):
        return H.classify(v6_run(text=summary(**overrides)), REPO, 7, HEAD)

    def test_real_rejection_shape_is_reject(self):
        self.assertEqual(self.classify(), "reject")

    def test_every_missing_rejection_condition_is_not_reject(self):
        for overrides in ({"MERGLBOT_REVIEW_VERDICT": "approved_for_closeout"},
                          {"MERGLBOT_REVIEW_VERDICT": "blocked_missing_authority"},
                          {"MERGLBOT_AUTONOMOUS_NEXT_ACTION": "wait_provider"},
                          {"MERGLBOT_ACTIONABLE_FINDINGS_COUNT": "0"},
                          {"MERGLBOT_ACTIONABLE_FINDINGS_COUNT": "unknown"},
                          {"MERGLBOT_ACTIONABLE_FINDINGS_COUNT": None},
                          {"MERGLBOT_LOCAL_PRIMARY_ENGINE_EVIDENCE": "codex:skipped,claude:pass"},
                          {"MERGLBOT_LOCAL_PRIMARY_ENGINE_EVIDENCE": None}):
            with self.subTest(overrides=overrides):
                self.assertEqual(self.classify(**overrides), "not_reject")

    def test_receipt_of_another_pr_head_or_unparseable_is_unbound(self):
        cases = {"MERGLBOT_REVIEW_SOURCE": f"{REPO}#8", "MERGLBOT_REVIEW_HEAD_SHA": OTHER,
                 "MERGLBOT_MARKER_STATUS": "check_only_receipt"}
        for key, value in cases.items():
            with self.subTest(key=key):
                self.assertTrue(self.classify(**{key: value}).startswith("unbound:"))
        self.assertEqual(H.classify(v6_run(text=summary(MERGLBOT_REVIEW_SOURCE=None)), REPO, 7, HEAD),
                         "unbound:foreign_source")

    def test_contradictory_duplicate_marker_is_unbound(self):
        text = summary() + "\n<!-- MERGLBOT_REVIEW_VERDICT: approved_for_closeout -->"
        self.assertEqual(H.classify(v6_run(text=text), REPO, 7, HEAD), "unbound:contradictory_markers")


class PlanTests(unittest.TestCase):
    HEAVY = {".github/workflows/ci.yml"}

    def test_reject_cancels_only_active_heavy_runs_of_this_head(self):
        runs = [wf_run(1), wf_run(2, status="queued"), wf_run(3, status="completed", conclusion="success"),
                wf_run(4, path=".github/workflows/lint.yml"), wf_run(5, head=OTHER), wf_run(6, event="push")]
        self.assertEqual(H.plan("reject", runs, self.HEAVY, HEAD, 7), ("cancel", [1, 2]))

    def test_not_reject_reruns_cancelled_heavy_runs_once(self):
        runs = [wf_run(1, status="completed", conclusion="cancelled"),
                wf_run(2, status="completed", conclusion="cancelled", attempt=2),
                wf_run(3, status="completed", conclusion="failure"), wf_run(4)]
        self.assertEqual(H.plan("not_reject", runs, self.HEAVY, HEAD, 7), ("rerun", [1]))

    def test_unbound_verdict_never_acts(self):
        runs = [wf_run(1), wf_run(2, status="completed", conclusion="cancelled")]
        for verdict in ("unbound:pending", "unbound:foreign_head", "unbound:not_current_head"):
            self.assertEqual(H.plan(verdict, runs, self.HEAVY, HEAD, 7), ("none", []))

    def test_ref_qualified_run_path_matches_the_bare_workflow(self):
        runs = [wf_run(1, path=".github/workflows/ci.yml@refs/pull/7/merge"),
                wf_run(2, path=".github/workflows/ci.yml.bak@refs/pull/7/merge")]
        self.assertEqual(H.plan("reject", runs, self.HEAVY, HEAD, 7), ("cancel", [1]))

    def test_runs_of_another_or_no_pull_request_are_never_named(self):
        runs = [wf_run(1), wf_run(2, prs=(8,)), wf_run(3, prs=()), wf_run(4, prs=(7, 8))]
        self.assertEqual(H.plan("reject", runs, self.HEAVY, HEAD, 7), ("cancel", [1]))
        self.assertEqual(H.plan("reject", runs, self.HEAVY, HEAD, 8), ("cancel", [2]))

    def test_pull_ref_decides_a_shared_head(self):
        runs = [wf_run(1, path=".github/workflows/ci.yml@refs/pull/7/merge", prs=(7, 8)),
                wf_run(2, path=".github/workflows/ci.yml@refs/pull/8/merge", prs=(7, 8))]
        self.assertEqual(H.plan("reject", runs, self.HEAVY, HEAD, 7), ("cancel", [1]))
        self.assertEqual(H.plan("reject", runs, self.HEAVY, HEAD, 8), ("cancel", [2]))


class MainTests(unittest.TestCase):
    APPROVED = None

    def run_main(self, verdict_text, mode="shadow", pr_heads=(HEAD,), comment_app=3518182, on_pr=True,
                 truncated=None, post_error=None):
        """Runs main() on an issue_comment event; `pr_heads` are the successive PR head reads."""
        calls, heads = [], list(pr_heads)
        responses = {
            f"/repos/{REPO}/commits/{HEAD}/check-runs?filter=all": {"check_runs": [v6_run(text=verdict_text)], "total_count": 1},
            f"/repos/{REPO}/actions/runs?head_sha={HEAD}": {"workflow_runs": [wf_run(11), wf_run(12, status="completed", conclusion="cancelled")], "total_count": 2},
        }

        def fake_api(method, path):
            calls.append((method, path))
            if method == "POST":
                if post_error:
                    raise H.ApiError(post_error)
                return None
            if path == f"/repos/{REPO}/pulls/7":
                return {"state": "open", "head": {"sha": heads.pop(0) if len(heads) > 1 else heads[0]}}
            base = path.split("&per_page")[0].split("?per_page")[0]
            if truncated and base == truncated[0]:
                if len(truncated) > 2:  # short page, larger reported total
                    return dict(responses[base], total_count=truncated[2])
                return {truncated[1]: [{"id": n, "name": "x", "status": "completed"} for n in range(100)],
                        "total_count": 5000}
            return responses[base]

        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            issue = {"number": 7}
            if on_pr:
                issue["pull_request"] = {"url": "x"}
            event.write_text(json.dumps({"comment": {"id": 99, "performed_via_github_app": {"id": comment_app}},
                                         "issue": issue}))
            env = {"REPOSITORY": REPO, "MODE": mode, "EVENT_PATH": str(event),
                   "HEAVY_WORKFLOWS": ".github/workflows/ci.yml\n", "GH_TOKEN": "x"}
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(H, "api", fake_api), \
                    mock.patch("builtins.print") as printed:
                os.environ.pop("GITHUB_STEP_SUMMARY", None)
                self.assertEqual(H.main(), 0)
        record = json.loads(printed.call_args.args[0].removeprefix("V6_REJECT_CANCEL "))
        return record, calls

    @staticmethod
    def approved():
        return summary(MERGLBOT_REVIEW_VERDICT="approved_for_closeout", MERGLBOT_AUTONOMOUS_NEXT_ACTION="safe_to_merge",
                       MERGLBOT_ACTIONABLE_FINDINGS_COUNT="0", MERGLBOT_LOCAL_PRIMARY_ENGINE_EVIDENCE="codex:pass")

    def test_shadow_never_writes(self):
        record, calls = self.run_main(summary())
        decision = record["decisions"][0]
        self.assertEqual((record["mode"], decision["action"], decision["runs"], decision["applied"]),
                         ("shadow", "cancel", [11], []))
        self.assertFalse([call for call in calls if call[0] != "GET"])

    def test_enforce_cancels_rejected_head(self):
        record, calls = self.run_main(summary(), mode="enforce")
        self.assertEqual(record["decisions"][0]["applied"], [11])
        self.assertEqual([call for call in calls if call[0] == "POST"], [("POST", f"/repos/{REPO}/actions/runs/11/cancel")])

    def test_enforce_reruns_cancelled_runs_once_the_head_is_approved(self):
        record, calls = self.run_main(self.approved(), mode="enforce")
        self.assertEqual(record["decisions"][0]["applied"], [12])
        self.assertEqual([call for call in calls if call[0] == "POST"], [("POST", f"/repos/{REPO}/actions/runs/12/rerun")])

    def test_enforce_does_nothing_when_the_head_moved_before_acting(self):
        record, calls = self.run_main(summary(), mode="enforce", pr_heads=(HEAD, OTHER))
        self.assertEqual(record["decisions"][0]["applied_skipped"], "head_moved")
        self.assertFalse([call for call in calls if call[0] == "POST"])

    def test_enforce_records_api_errors(self):
        record, _ = self.run_main(summary(), mode="enforce", post_error=409)
        decision = record["decisions"][0]
        self.assertEqual((decision["applied"], decision["errors"]), ([], [{"run": 11, "http_status": 409}]))

    def test_truncated_check_run_inventory_decides_nothing(self):
        record, calls = self.run_main(summary(), mode="enforce",
                                      truncated=(f"/repos/{REPO}/commits/{HEAD}/check-runs?filter=all", "check_runs"))
        decision = record["decisions"][0]
        self.assertEqual((decision["verdict"], decision["action"], decision["runs"]),
                         ("unbound:inventory_incomplete", "none", []))
        self.assertFalse([call for call in calls if call[0] == "POST"])

    def test_truncated_run_inventory_decides_nothing(self):
        record, _ = self.run_main(summary(), mode="enforce",
                                  truncated=(f"/repos/{REPO}/actions/runs?head_sha={HEAD}", "workflow_runs"))
        decision = record["decisions"][0]
        self.assertEqual((decision["action"], decision["runs"], decision["runs_inventory"]), ("none", [], "incomplete"))

    def test_short_page_below_reported_total_decides_nothing(self):
        record, _ = self.run_main(summary(), truncated=(f"/repos/{REPO}/commits/{HEAD}/check-runs?filter=all", "check_runs", 3))
        self.assertEqual(record["decisions"][0]["verdict"], "unbound:inventory_incomplete")
        record, _ = self.run_main(summary(), truncated=(f"/repos/{REPO}/actions/runs?head_sha={HEAD}", "workflow_runs", 9))
        decision = record["decisions"][0]
        self.assertEqual((decision["action"], decision["runs"], decision["runs_inventory"]), ("none", [], "incomplete"))

    def test_foreign_comment_or_plain_issue_does_nothing(self):
        for kwargs in ({"comment_app": 1}, {"on_pr": False}):
            record, calls = self.run_main(summary(), mode="enforce", **kwargs)
            self.assertEqual(record.get("skipped"), "not_v6_event")
            self.assertFalse(calls)

    def test_unknown_mode_does_nothing(self):
        record, calls = self.run_main(summary(), mode="apply")
        self.assertEqual(record.get("error"), "unknown_mode")
        self.assertFalse(calls)

    def test_workflow_contract(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        job = text.split("jobs:", 1)[1]
        self.assertIn("actions: write", job)
        self.assertIn("issue_comment:", text)
        self.assertIn("group: v6-reject-cancel-${{ github.event.issue.number }}", job)


class ApiTransportTest(unittest.TestCase):
    """The handler talks to GitHub only through `gh api`; the token stays in gh's environment."""

    def run_api(self, returncode, stdout="", stderr=""):
        done = types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)
        with mock.patch.object(H.subprocess, "run", return_value=done) as run:
            try:
                return H.api("POST", "/repos/o/r/actions/runs/5/cancel"), run.call_args
            except H.ApiError as exc:
                return exc, run.call_args

    def test_success_parses_json_and_passes_no_token(self):
        result, call = self.run_api(0, stdout='{"ok": true}')
        self.assertEqual(result, {"ok": True})
        argv = call.args[0]
        self.assertEqual(argv[:4], ["gh", "api", "-X", "POST"])
        self.assertEqual(argv[-1], "repos/o/r/actions/runs/5/cancel")
        self.assertFalse(any("Authorization" in part or "Bearer" in part for part in argv))

    def test_empty_body_is_none(self):
        result, _ = self.run_api(0, stdout="")
        self.assertIsNone(result)

    def test_failure_carries_http_status(self):
        error, _ = self.run_api(1, stderr="gh: Conflict (HTTP 409)")
        self.assertIsInstance(error, H.ApiError)
        self.assertEqual(error.code, 409)

    def test_failure_without_status_is_none(self):
        error, _ = self.run_api(1, stderr="network down")
        self.assertIsNone(error.code)


if __name__ == "__main__":
    unittest.main()
