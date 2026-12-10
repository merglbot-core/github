"""Tests for the enforce handler in .github/workflows/reusable-v6-reject-cancel-enforce.yml.

The handler is an inline Python block; the test extracts the block between its BEGIN/END markers
and loads it, with the GitHub API replaced by an in-memory fake.
"""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import textwrap
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1] / ".github" / "workflows"
ENFORCE = ROOT / "reusable-v6-reject-cancel-enforce.yml"
SHADOW = ROOT / "reusable-v6-reject-cancel.yml"
REPO = "merglbot-core/infra"
HEAD = "a" * 40
OTHER = "b" * 40


def block(path, name):
    text = path.read_text(encoding="utf-8")
    start = text.rindex("\n", 0, text.index(f"# BEGIN {name}\n")) + 1
    end = text.index(f"# END {name}\n")
    return textwrap.dedent(text[start:end])


def load():
    module = types.ModuleType("v6_reject_cancel_enforce")
    exec(compile(block(ENFORCE, "v6_reject_cancel_enforce"), str(ENFORCE), "exec"), module.__dict__)
    return module


E = load()


def summary(**overrides):
    values = {
        "MERGLBOT_REVIEW_SOURCE": f"{REPO}#7", "MERGLBOT_REVIEW_HEAD_SHA": HEAD,
        "MERGLBOT_MARKER_STATUS": "parseable_receipt", "MERGLBOT_REVIEW_VERDICT": "changes_required",
        "MERGLBOT_AUTONOMOUS_NEXT_ACTION": "fix_findings", "MERGLBOT_ACTIONABLE_FINDINGS_COUNT": "4",
        "MERGLBOT_LOCAL_PRIMARY_ENGINE_EVIDENCE": "codex:fail,claude:pass"}
    values.update(overrides)
    return "\n".join(f"<!-- {key}: {value} -->" for key, value in values.items() if value is not None)


APPROVED = dict(MERGLBOT_REVIEW_VERDICT="approved_for_closeout", MERGLBOT_AUTONOMOUS_NEXT_ACTION="safe_to_merge",
                MERGLBOT_ACTIONABLE_FINDINGS_COUNT="0", MERGLBOT_LOCAL_PRIMARY_ENGINE_EVIDENCE="codex:pass,claude:pass")


def v6_run(run_id=1, text=None, status="completed", completed_at="2026-12-10T10:00:00Z"):
    return {"id": run_id, "name": "Merglbot PR Assistant v6", "app": {"id": 3518182}, "status": status,
            "completed_at": completed_at if status == "completed" else None, "output": {"summary": text or summary()}}


def wf_run(run_id, path=".github/workflows/ci.yml", status="in_progress", conclusion=None, attempt=1, pr=7):
    return {"id": run_id, "path": path, "status": status, "conclusion": conclusion, "head_sha": HEAD,
            "event": "pull_request", "run_attempt": attempt, "pull_requests": [{"number": pr}],
            "created_at": f"2026-12-10T09:{run_id % 60:02d}:00Z"}


class FakeGitHub:
    """In-memory GitHub; `hooks` mutate state after the n-th call of a path (to model races)."""

    def __init__(self, receipts, runs, head=HEAD, pulls=(7,)):
        self.receipts, self.runs, self.head, self.pulls = receipts, runs, head, list(pulls)
        self.calls, self.hooks, self.post_errors, self.receipt_total = [], [], {}, None
        self.missing_pulls, self.failing_gets = set(), {}

    def api(self, method, path):
        self.calls.append((method, path))
        for hook in list(self.hooks):
            if hook[0](method, path, self):
                self.hooks.remove(hook)
                hook[1](self)
        if method == "GET" and path in self.failing_gets:
            raise E.ApiError(self.failing_gets[path])
        if method == "POST":
            run_id = int(path.split("/")[-2])
            if path in self.post_errors:
                code, lands = self.post_errors[path]
                if lands:
                    self.apply(run_id, path)
                raise E.ApiError(code)
            self.apply(run_id, path)
            return None
        if re.fullmatch(rf"/repos/{REPO}/pulls/\d+", path):
            if int(path.rsplit("/", 1)[1]) in self.missing_pulls:
                raise E.ApiError(404)
            return {"state": "open", "head": {"sha": self.head}}
        if path.startswith(f"/repos/{REPO}/pulls?state=open"):
            page = int(re.search(r"[?&]page=(\d+)", path).group(1))
            return [{"number": n} for n in self.pulls[(page - 1) * 100:page * 100]]
        if "/check-runs" in path:
            return {"check_runs": self.receipts, "total_count": self.receipt_total or len(self.receipts)}
        if "/actions/runs?head_sha=" in path:
            return {"workflow_runs": self.runs, "total_count": len(self.runs)}
        if path.startswith(f"/repos/{REPO}/actions/runs/"):
            return next(run for run in self.runs if run["id"] == int(path.rsplit("/", 1)[1]))
        raise AssertionError(path)

    def apply(self, run_id, path):
        run = next(run for run in self.runs if run["id"] == run_id)
        if path.endswith("/cancel"):
            run.update(status="completed", conclusion="cancelled")
        else:
            run.update(status="queued", conclusion=None, run_attempt=2)

    def writes(self):
        return [path for method, path in self.calls if method == "POST"]


def run_main(gh, event_name="issue_comment", event=None):
    event = event if event is not None else {
        "action": "created", "comment": {"id": 99, "performed_via_github_app": {"id": 3518182}},
        "issue": {"number": 7, "pull_request": {"url": "x"}}}
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "event.json"
        path.write_text(json.dumps(event))
        env = {"REPOSITORY": REPO, "GITHUB_EVENT_PATH": str(path), "GITHUB_EVENT_NAME": event_name,
               "HEAVY_WORKFLOWS": ".github/workflows/ci.yml\n.github/workflows/e2e.yml\n"}
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(E, "api", gh.api), \
                mock.patch.object(E, "SLEEP", lambda _s: None), mock.patch("builtins.print") as printed:
            os.environ.pop("GITHUB_STEP_SUMMARY", None)
            code = E.main()
    return code, json.loads(printed.call_args.args[0].removeprefix("V6_REJECT_CANCEL_ENFORCE "))


CANCEL_11 = f"/repos/{REPO}/actions/runs/11/cancel"
CANCEL_12 = f"/repos/{REPO}/actions/runs/12/cancel"
RERUN_13 = f"/repos/{REPO}/actions/runs/13/rerun"


class SharedCodeTests(unittest.TestCase):
    def test_receipt_helpers_are_identical_to_the_shadow(self):
        shadow, enforce = block(SHADOW, "v6_reject_cancel"), block(ENFORCE, "v6_reject_cancel_enforce")
        shared = enforce[enforce.index("# BEGIN shared"):enforce.index("# END shared")]
        for chunk in re.split(r"\n(?=def |PULL_REF)", shared.split("\n", 1)[1].strip()):
            with self.subTest(chunk=chunk.split("(")[0]):
                self.assertIn(chunk.strip(), shadow)


class PlanTests(unittest.TestCase):
    HEAVY = {".github/workflows/ci.yml", ".github/workflows/e2e.yml"}

    def test_cancel_only_on_reject_rerun_on_everything_else(self):
        runs = [wf_run(11), wf_run(13, path=".github/workflows/e2e.yml", status="completed", conclusion="cancelled")]
        self.assertEqual(E.plan("reject", runs, self.HEAVY, HEAD, 7), ("cancel", [11]))
        for verdict in ("not_reject", "unbound:pending", "unbound:not_parseable", "unbound:publisher_mismatch"):
            self.assertEqual(E.plan(verdict, runs, self.HEAVY, HEAD, 7), ("rerun", [13]))

    def test_missing_attempt_is_never_named(self):
        cancelled = wf_run(13, status="completed", conclusion="cancelled", attempt=None)
        self.assertEqual(E.plan("reject", [wf_run(11, attempt=None)], self.HEAVY, HEAD, 7), ("cancel", []))
        self.assertEqual(E.plan("not_reject", [cancelled], self.HEAVY, HEAD, 7), ("rerun", []))

    def test_second_attempt_is_never_named(self):
        self.assertEqual(E.plan("reject", [wf_run(11, attempt=2)], self.HEAVY, HEAD, 7), ("cancel", []))


class EnforceTests(unittest.TestCase):
    def test_reject_cancels_each_run_after_a_fresh_check(self):
        gh = FakeGitHub([v6_run()], [wf_run(11), wf_run(12, path=".github/workflows/e2e.yml")])
        code, record = run_main(gh)
        self.assertEqual((code, gh.writes()), (0, [CANCEL_11, CANCEL_12]))
        # Every write is preceded by its own read of the PR head.
        reads_before = [i for i, call in enumerate(gh.calls) if call == ("GET", f"/repos/{REPO}/pulls/7")]
        self.assertEqual(len(reads_before), 6)  # 2 per evaluation: before and after the receipt

    def test_approval_between_two_cancels_stops_the_second(self):
        gh = FakeGitHub([v6_run()], [wf_run(11), wf_run(12, path=".github/workflows/e2e.yml")])
        gh.hooks.append((lambda m, p, g: p == CANCEL_11,
                         lambda g: g.receipts.append(v6_run(2, summary(**APPROVED), completed_at="2026-12-10T11:00:00Z"))))
        code, record = run_main(gh)
        self.assertEqual((code, gh.writes()), (0, [CANCEL_11]))
        self.assertEqual(record["skipped"], [{"pr": 7, "run": 12, "reason": "changed"}])

    def test_same_id_receipt_updated_in_place_is_reclassified(self):
        gh = FakeGitHub([v6_run()], [wf_run(11)])
        gh.hooks.append((lambda m, p, g: "/check-runs" in p and len(g.calls) > 3,
                         lambda g: g.receipts[0]["output"].update(summary=summary(**APPROVED))))
        code, record = run_main(gh)
        self.assertEqual((code, gh.writes()), (0, []))

    def test_recovered_second_attempt_is_not_cancelled(self):
        gh = FakeGitHub([v6_run()], [wf_run(11)])
        gh.hooks.append((lambda m, p, g: "/actions/runs?head_sha=" in p and len(g.calls) > 3,
                         lambda g: g.runs[0].update(run_attempt=2)))
        code, record = run_main(gh)
        self.assertEqual((code, gh.writes()), (0, []))

    def test_incomplete_receipt_listing_writes_nothing(self):
        gh = FakeGitHub([v6_run()], [wf_run(11)])
        gh.receipt_total = 5  # a short page below the reported total
        code, record = run_main(gh)
        # Nothing is written, and the unresolved listing turns the job red.
        self.assertEqual((code, gh.writes(), record["decisions"][0]["action"]), (1, [], "none"))
        self.assertEqual(record["failed"], [{"pr": 7, "reason": "inventory_incomplete"}])

    def test_ambiguous_write_is_never_resent(self):
        for lands, expected_code in ((True, 0), (False, 1)):
            with self.subTest(lands=lands):
                gh = FakeGitHub([v6_run()], [wf_run(11)])
                gh.post_errors[CANCEL_11] = (502, lands)
                code, record = run_main(gh)
                self.assertEqual((code, gh.writes()), (expected_code, [CANCEL_11]))
                self.assertEqual(len(record["applied" if lands else "failed"]), 1)

    def test_edited_or_foreign_comment_does_nothing(self):
        # A valid PR object in both, so each case isolates its own guard (action, App id).
        for event in ({"action": "edited", "comment": {"performed_via_github_app": {"id": 3518182}},
                       "issue": {"number": 7, "pull_request": {"url": "x"}}},
                      {"action": "created", "comment": {"performed_via_github_app": {"id": 1}},
                       "issue": {"number": 7, "pull_request": {"url": "x"}}}):
            gh = FakeGitHub([v6_run()], [wf_run(11)])
            code, record = run_main(gh, event=event)
            self.assertEqual((code, record.get("ignored"), gh.calls), (0, "not_v6_event", []))

    def test_definite_refusal_is_red_even_if_the_run_ended(self):
        gh = FakeGitHub([v6_run()], [wf_run(11)])
        gh.post_errors[CANCEL_11] = (403, True)
        code, record = run_main(gh)
        self.assertEqual((code, record["applied"], len(record["failed"])), (1, [], 1))

    def test_closing_head_read_is_single_and_fails_closed(self):
        gh = FakeGitHub([v6_run()], [wf_run(11)])
        gh.hooks.append((lambda m, p, g: "/check-runs" in p,
                         lambda g: g.failing_gets.__setitem__(f"/repos/{REPO}/pulls/7", 502)))
        code, record = run_main(gh)
        self.assertEqual((code, gh.writes(), record["failed"][0]["reason"]), (1, [], "recheck_failed"))
        self.assertEqual(gh.calls.count(("GET", f"/repos/{REPO}/pulls/7")), 2)  # first read + one closing read

    def test_missing_attempt_at_the_write_boundary_fails_closed(self):
        gh = FakeGitHub([v6_run()], [wf_run(11)])
        gh.hooks.append((lambda m, p, g: m == "GET" and p == f"/repos/{REPO}/actions/runs/11",
                         lambda g: g.runs[0].pop("run_attempt")))
        code, record = run_main(gh)
        self.assertEqual((code, gh.writes(), record["failed"][0]["reason"]), (1, [], "attempt_unknown"))

    def test_incomplete_inventory_at_recheck_is_red(self):
        gh = FakeGitHub([v6_run()], [wf_run(11)])
        gh.hooks.append((lambda m, p, g: "/check-runs" in p and len(g.calls) > 3,
                         lambda g: setattr(g, "receipt_total", 5)))
        code, record = run_main(gh)
        self.assertEqual((code, gh.writes(), record["failed"][0]["reason"]), (1, [], "recheck_inventory_incomplete"))

    def test_failed_final_run_read_is_never_retried_into_a_write(self):
        gh = FakeGitHub([v6_run()], [wf_run(11)])
        gh.failing_gets[f"/repos/{REPO}/actions/runs/11"] = 502
        code, record = run_main(gh)
        self.assertEqual((code, gh.writes(), record["failed"][0]["reason"]), (1, [], "run_read_failed"))
        self.assertEqual(gh.calls.count(("GET", f"/repos/{REPO}/actions/runs/11")), 1)

    def test_rate_limited_write_is_a_definite_refusal(self):
        gh = FakeGitHub([v6_run()], [wf_run(11)])
        gh.post_errors[CANCEL_11] = (429, True)
        code, record = run_main(gh)
        self.assertEqual((code, record["applied"]), (1, []))

    def test_run_restarted_after_the_fresh_decision_is_not_cancelled(self):
        gh = FakeGitHub([v6_run()], [wf_run(11)])
        gh.hooks.append((lambda m, p, g: p == f"/repos/{REPO}/actions/runs/11" and m == "GET",
                         lambda g: g.runs[0].update(run_attempt=2)))
        code, record = run_main(gh)
        self.assertEqual((code, gh.writes(), record["skipped"][0]["reason"]), (0, [], "run_changed"))


class ReconcileTests(unittest.TestCase):
    CANCELLED = dict(path=".github/workflows/e2e.yml", status="completed", conclusion="cancelled")

    def test_one_failing_pr_does_not_stop_the_sweep(self):
        gh = FakeGitHub([v6_run(text=summary(**APPROVED))],
                        [wf_run(13, **self.CANCELLED), wf_run(14, pr=8, **self.CANCELLED)], pulls=(7, 8))
        gh.missing_pulls.add(7)
        code, record = run_main(gh, "schedule", {})
        self.assertEqual((code, gh.writes()), (1, [f"/repos/{REPO}/actions/runs/14/rerun"]))
        self.assertEqual(record["failed"], [{"pr": 7, "reason": "api_error", "http_status": 404}])

    def test_partial_open_pull_listing_is_processed_and_red(self):
        # Page 1 is read, page 2 fails after its retries: page 1 is still swept.
        gh = FakeGitHub([v6_run(text=summary(**APPROVED))], [wf_run(13, **self.CANCELLED)], pulls=range(1, 151))
        gh.failing_gets[f"/repos/{REPO}/pulls?state=open&per_page=100&page=2"] = 502
        with mock.patch.object(E, "NOW", lambda: 0):
            code, record = run_main(gh, "schedule", {})
        self.assertEqual((code, gh.writes()), (1, [RERUN_13]))
        self.assertIn({"reason": "open_pulls_incomplete"}, record["failed"])

    def test_sweep_budget_cut_is_red_and_the_start_rotates(self):
        gh = FakeGitHub([v6_run(text=summary(**APPROVED))],
                        [wf_run(13, **self.CANCELLED), wf_run(14, pr=8, **self.CANCELLED)], pulls=(7, 8))
        clock = iter([0, 0, 1000])
        with mock.patch.object(E, "NOW", lambda: 60), mock.patch.object(E, "CLOCK", lambda: next(clock)):
            code, record = run_main(gh, "schedule", {})
        # start = minute 1 % 2 -> PR 8 first; the budget ends before PR 7.
        self.assertEqual((code, gh.writes()), (1, [f"/repos/{REPO}/actions/runs/14/rerun"]))
        self.assertIn({"reason": "sweep_budget_exhausted", "not_reached": 1}, record["failed"])

    def test_unlinked_workflow_run_is_ignored(self):
        gh = FakeGitHub([v6_run(text=summary(**APPROVED))], [wf_run(13, **self.CANCELLED)])
        code, record = run_main(gh, "workflow_run", {"workflow_run": {"id": 5, "pull_requests": []}})
        self.assertEqual((code, record.get("ignored"), gh.calls), (0, "unlinked_workflow_run", []))

    def test_every_pr_of_a_multi_pr_cancelled_run_is_reconciled(self):
        gh = FakeGitHub([v6_run(text=summary(**APPROVED))],
                        [wf_run(13, **self.CANCELLED), wf_run(14, pr=8, **self.CANCELLED)], pulls=())
        code, record = run_main(gh, "workflow_run", {"workflow_run": {"id": 5, "pull_requests": [{"number": 7}, {"number": 8}]}})
        self.assertEqual((code, gh.writes()), (0, [RERUN_13, f"/repos/{REPO}/actions/runs/14/rerun"]))

    def test_restored_run_cancelled_again_is_restored_up_to_the_cap(self):
        for attempt, writes in ((2, [RERUN_13]), (3, [])):
            gh = FakeGitHub([v6_run(text=summary(**APPROVED))], [wf_run(13, attempt=attempt, **self.CANCELLED)])
            code, record = run_main(gh, "schedule", {})
            self.assertEqual(gh.writes(), writes)

    def test_check_only_approval_is_recovered_by_schedule(self):
        gh = FakeGitHub([v6_run(text=summary(MERGLBOT_MARKER_STATUS="check_only_receipt", **APPROVED))],
                        [wf_run(13, **self.CANCELLED)])
        code, record = run_main(gh, "schedule", {})
        self.assertEqual((code, gh.writes()), (0, [RERUN_13]))

    def test_reconcile_never_cancels(self):
        gh = FakeGitHub([v6_run()], [wf_run(11)])
        code, record = run_main(gh, "schedule", {})
        self.assertEqual((code, gh.writes(), record["decisions"]), (0, [], []))

    def test_cancel_landing_after_approval_is_rerun_on_workflow_run(self):
        gh = FakeGitHub([v6_run(text=summary(**APPROVED))], [wf_run(13, **self.CANCELLED)], pulls=())
        code, record = run_main(gh, "workflow_run", {"workflow_run": {"pull_requests": [{"number": 7}]}})
        self.assertEqual((code, gh.writes()), (0, [RERUN_13]))


class PagedTests(unittest.TestCase):
    def test_full_last_page_matching_the_total_is_complete(self):
        rows = [{"id": n} for n in range(100)]
        with mock.patch.object(E, "read", lambda _p: {"workflow_runs": rows, "total_count": 100}):
            self.assertEqual(len(E.paged("/x", "workflow_runs")), 100)

    def test_short_page_below_the_total_is_incomplete(self):
        with mock.patch.object(E, "read", lambda _p: {"workflow_runs": [{"id": 1}], "total_count": 2}):
            with self.assertRaises(E.InventoryIncomplete):
                E.paged("/x", "workflow_runs")


class TransportTests(unittest.TestCase):
    def test_timeout_is_a_transient_error(self):
        with mock.patch.object(E.subprocess, "run", side_effect=subprocess.TimeoutExpired("gh", 30)):
            with self.assertRaises(E.ApiError) as raised:
                E.api("GET", "/x")
        self.assertIsNone(raised.exception.code)


class ContractTests(unittest.TestCase):
    def test_write_grant_lives_only_in_the_enforce_workflow(self):
        self.assertNotIn("actions: write", SHADOW.read_text(encoding="utf-8"))
        text = ENFORCE.read_text(encoding="utf-8")
        self.assertIn("actions: write", text.split("\njobs:\n", 1)[1])
        self.assertIn("types: [created]", text)
        self.assertIn("github.event.workflow_run.event == 'pull_request'", text)
        group = text.split("group: >-", 1)[1].split("cancel-in-progress", 1)[0]
        for key in ("github.event_name", "github.event.issue.number", "github.event.workflow_run.id", "'sweep'"):
            self.assertIn(key, group)
        # A run keyed by one of its PRs could evict a pending run that covers more PRs.
        self.assertNotIn("pull_requests", group)
        self.assertNotIn("secrets.", text)
        self.assertNotIn("github.event_path", text)


if __name__ == "__main__":
    unittest.main()
