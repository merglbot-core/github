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


def load_handler(block="v6_reject_cancel"):
    text = WORKFLOW.read_text(encoding="utf-8")
    start = text.rindex("\n", 0, text.index(f"# BEGIN {block}\n")) + 1
    end = text.index(f"# END {block}\n")
    module = types.ModuleType(block)
    exec(compile(textwrap.dedent(text[start:end]), str(WORKFLOW), "exec"), module.__dict__)
    return module


H = load_handler()
E = load_handler("v6_reject_cancel_enforce")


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
    HEAVY = {".github/workflows/ci.yml", ".github/workflows/e2e.yml", ".github/workflows/int.yml"}

    def test_reject_cancels_only_active_heavy_runs_of_this_head(self):
        runs = [wf_run(1), wf_run(2, path=".github/workflows/e2e.yml", status="queued"),
                wf_run(3, path=".github/workflows/int.yml", status="completed", conclusion="success"),
                wf_run(4, path=".github/workflows/lint.yml"), wf_run(5, head=OTHER), wf_run(6, event="push")]
        self.assertEqual(H.plan("reject", runs, self.HEAVY, HEAD, 7), ("cancel", [1, 2]))

    def test_not_reject_reruns_cancelled_heavy_runs_once(self):
        runs = [wf_run(1, status="completed", conclusion="cancelled"),
                wf_run(2, path=".github/workflows/e2e.yml", status="completed", conclusion="cancelled", attempt=2),
                wf_run(3, path=".github/workflows/int.yml", status="completed", conclusion="failure")]
        self.assertEqual(H.plan("not_reject", runs, self.HEAVY, HEAD, 7), ("rerun", [1]))

    def test_unbound_verdict_never_acts(self):
        runs = [wf_run(1), wf_run(2, status="completed", conclusion="cancelled")]
        for verdict in ("unbound:pending", "unbound:foreign_head", "unbound:not_current_head"):
            self.assertEqual(H.plan(verdict, runs, self.HEAVY, HEAD, 7), ("none", []))

    def test_only_the_latest_run_of_each_workflow_is_named(self):
        runs = [dict(wf_run(1, status="completed", conclusion="cancelled"), created_at="2026-12-08T10:00:00Z"),
                dict(wf_run(2), created_at="2026-12-08T11:00:00Z")]
        self.assertEqual(H.plan("not_reject", runs, self.HEAVY, HEAD, 7), ("rerun", []))
        self.assertEqual(H.plan("reject", runs, self.HEAVY, HEAD, 7), ("cancel", [2]))

    def test_retried_attempts_are_never_cancelled_or_rerun(self):
        runs = [wf_run(1, attempt=2)]
        self.assertEqual(H.plan("reject", runs, self.HEAVY, HEAD, 7), ("cancel", []))
        runs = [wf_run(1, status="completed", conclusion="cancelled", attempt=2)]
        self.assertEqual(H.plan("not_reject", runs, self.HEAVY, HEAD, 7), ("rerun", []))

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

    def run_main(self, verdict_text, pr_heads=(HEAD,), comment_app=3518182, on_pr=True, truncated=None,
                 action="created", mode=None, outputs=None):
        """Runs main() on an issue_comment event; `pr_heads` are the successive PR head reads."""
        calls, heads = [], list(pr_heads)
        responses = {
            f"/repos/{REPO}/commits/{HEAD}/check-runs?filter=all": {"check_runs": [v6_run(text=verdict_text)], "total_count": 1},
            f"/repos/{REPO}/actions/runs?head_sha={HEAD}": {"workflow_runs": [wf_run(11), wf_run(12, path=".github/workflows/e2e.yml", status="completed", conclusion="cancelled")], "total_count": 2},
        }

        def fake_api(method, path):
            calls.append((method, path))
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
            event.write_text(json.dumps({"action": action,
                                         "comment": {"id": 99, "performed_via_github_app": {"id": comment_app}},
                                         "issue": issue}))
            output = Path(directory) / "output"
            env = {"REPOSITORY": REPO, "GITHUB_EVENT_PATH": str(event), "GITHUB_OUTPUT": str(output),
                   "HEAVY_WORKFLOWS": ".github/workflows/ci.yml\n.github/workflows/e2e.yml\n", "GH_TOKEN": "x"}
            if mode is not None:
                env["MODE"] = mode
            with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(H, "api", fake_api), \
                    mock.patch("builtins.print") as printed:
                os.environ.pop("GITHUB_STEP_SUMMARY", None)
                if mode is None:
                    os.environ.pop("MODE", None)
                self.assertEqual(H.main(), 0)
            if outputs is not None:
                outputs.append(output.read_text(encoding="utf-8"))
        record = json.loads(printed.call_args.args[0].removeprefix("V6_REJECT_CANCEL "))
        return record, calls

    @staticmethod
    def approved():
        return summary(MERGLBOT_REVIEW_VERDICT="approved_for_closeout", MERGLBOT_AUTONOMOUS_NEXT_ACTION="safe_to_merge",
                       MERGLBOT_ACTIONABLE_FINDINGS_COUNT="0", MERGLBOT_LOCAL_PRIMARY_ENGINE_EVIDENCE="codex:pass")

    def test_approved_head_names_cancelled_runs_without_writing(self):
        record, calls = self.run_main(self.approved())
        decision = record["decisions"][0]
        self.assertEqual((decision["action"], decision["runs"]), ("rerun", [12]))
        self.assertFalse([call for call in calls if call[0] != "GET"])

    def test_shadow_never_writes(self):
        record, calls = self.run_main(summary())
        decision = record["decisions"][0]
        self.assertEqual((record["mode"], decision["action"], decision["runs"]), ("shadow", "cancel", [11]))
        self.assertFalse([call for call in calls if call[0] != "GET"])

    def test_truncated_check_run_inventory_decides_nothing(self):
        record, calls = self.run_main(summary(),
                                      truncated=(f"/repos/{REPO}/commits/{HEAD}/check-runs?filter=all", "check_runs"))
        decision = record["decisions"][0]
        self.assertEqual((decision["verdict"], decision["action"], decision["runs"]),
                         ("unbound:inventory_incomplete", "none", []))
        self.assertFalse([call for call in calls if call[0] == "POST"])

    def test_truncated_run_inventory_decides_nothing(self):
        record, _ = self.run_main(summary(),
                                  truncated=(f"/repos/{REPO}/actions/runs?head_sha={HEAD}", "workflow_runs"))
        decision = record["decisions"][0]
        self.assertEqual((decision["action"], decision["runs"], decision["runs_inventory"]), ("none", [], "incomplete"))

    def test_short_page_below_reported_total_decides_nothing(self):
        record, _ = self.run_main(summary(), truncated=(f"/repos/{REPO}/commits/{HEAD}/check-runs?filter=all", "check_runs", 3))
        self.assertEqual(record["decisions"][0]["verdict"], "unbound:inventory_incomplete")
        record, _ = self.run_main(summary(), truncated=(f"/repos/{REPO}/actions/runs?head_sha={HEAD}", "workflow_runs", 9))
        decision = record["decisions"][0]
        self.assertEqual((decision["action"], decision["runs"], decision["runs_inventory"]), ("none", [], "incomplete"))

    def test_enforce_mode_emits_plan_shadow_emits_empty(self):
        outputs = []
        record, _ = self.run_main(summary(), mode="enforce", outputs=outputs)
        self.assertEqual(record["mode"], "enforce")
        plan = json.loads(outputs[0].removeprefix("plan="))
        self.assertEqual(plan, {"pr": 7, "head_sha": HEAD, "receipt": 1, "action": "cancel", "runs": [11]})
        outputs = []
        self.run_main(summary(), outputs=outputs)
        self.assertEqual(outputs[0], "plan={}\n")

    def test_unknown_mode_does_nothing(self):
        record, calls = self.run_main(summary(), mode="Enforce")
        self.assertEqual(record.get("skipped"), "unknown_mode")
        self.assertFalse(calls)

    def test_foreign_comment_or_plain_issue_does_nothing(self):
        for kwargs in ({"comment_app": 1}, {"on_pr": False}, {"action": "edited"}):
            record, calls = self.run_main(summary(), **kwargs)
            self.assertEqual(record.get("skipped"), "not_v6_event")
            self.assertFalse(calls)

    def test_workflow_contract(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotIn("github.event_path", text)  # not an expression property; it renders empty
        self.assertIn('os.environ["GITHUB_EVENT_PATH"]', text)
        jobs = text.split("\njobs:\n", 1)[1]
        decide_job, enforce_job = jobs.split("\n  enforce:\n", 1)
        # The read-only decide job never holds a write token; only the enforce job does.
        self.assertNotIn("actions: write", decide_job)
        self.assertIn("actions: read", decide_job)
        self.assertIn("actions: write", enforce_job)
        self.assertIn("needs: decide", enforce_job)
        self.assertIn("if: inputs.mode == 'enforce'", enforce_job)
        self.assertIn("default: 'shadow'", text)
        self.assertIn("issue_comment:", text)
        # Workflow-level concurrency covers both jobs, so one PR is handled at a time end to end.
        header = text.split("\njobs:\n", 1)[0]
        self.assertIn("group: v6-reject-cancel-${{ github.event.issue.number }}", header)
        self.assertNotIn("secrets.", text)


class EnforceTests(unittest.TestCase):
    """The enforce job re-reads head and receipt before every write and waits for cancels to land."""

    PLAN = {"pr": 7, "head_sha": HEAD, "receipt": 1, "action": "cancel", "runs": [11]}

    def run_enforce(self, plan=None, head=HEAD, receipts=None, run_states=None, fail=None):
        calls = []
        states = {run_id: list(seq) for run_id, seq in (run_states or {11: ["in_progress", "completed"]}).items()}
        receipts = receipts if receipts is not None else [v6_run(1)]

        def fake_api(method, path):
            calls.append((method, path))
            if fail and fail[0] == (method, path):
                raise E.ApiError(fail[1])
            if path == f"/repos/{REPO}/pulls/7":
                return {"state": "open", "head": {"sha": head}}
            if path.startswith(f"/repos/{REPO}/commits/"):
                return {"check_runs": receipts, "total_count": len(receipts)}
            if method == "GET" and path.startswith(f"/repos/{REPO}/actions/runs/"):
                run_id = int(path.rsplit("/", 1)[1])
                seq = states[run_id]
                status = seq.pop(0) if len(seq) > 1 else seq[0]
                conclusion = "cancelled" if status == "completed" else None
                return {"id": run_id, "status": status, "conclusion": conclusion, "run_attempt": 1}
            return None

        env = {"REPOSITORY": REPO, "PLAN": json.dumps(plan if plan is not None else self.PLAN)}
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(E, "api", fake_api), \
                mock.patch.object(E, "SLEEP", lambda _s: None), mock.patch("builtins.print") as printed:
            os.environ.pop("GITHUB_STEP_SUMMARY", None)
            code = E.main()
        record = json.loads(printed.call_args.args[0].removeprefix("V6_REJECT_CANCEL_ENFORCE "))
        return code, record, [call for call in calls if call[0] == "POST"]

    def test_cancel_applies_and_waits_until_terminal(self):
        code, record, writes = self.run_enforce()
        self.assertEqual((code, record["applied"], writes),
                         (0, [11], [("POST", f"/repos/{REPO}/actions/runs/11/cancel")]))

    def test_moved_head_or_new_receipt_writes_nothing(self):
        for kwargs in ({"head": OTHER}, {"receipts": [v6_run(1), v6_run(2, completed_at="2026-12-08T11:00:00Z")]},
                       {"receipts": [v6_run(1), v6_run(2, status="in_progress")]},
                       {"receipts": [v6_run(1, app=99)]}):
            code, record, writes = self.run_enforce(**kwargs)
            self.assertEqual((code, writes), (0, []))
            self.assertIn(record["skipped"], {"head_moved", "receipt_changed", "receipt_pending"})

    def test_rerun_rechecks_before_write(self):
        plan = dict(self.PLAN, action="rerun", runs=[12])
        code, record, writes = self.run_enforce(plan=plan, run_states={12: ["completed"]})
        self.assertEqual((code, record["applied"], writes),
                         (0, [12], [("POST", f"/repos/{REPO}/actions/runs/12/rerun")]))

    def test_unsettled_cancel_fails_the_job(self):
        code, record, _ = self.run_enforce(run_states={11: ["in_progress"]})
        self.assertEqual((code, record["unsettled"]), (1, [11]))

    def test_api_error_fails_the_job(self):
        code, record, _ = self.run_enforce(fail=(("POST", f"/repos/{REPO}/actions/runs/11/cancel"), 403))
        self.assertEqual((code, record["error"]), (1, {"http_status": 403}))

    def test_empty_plan_does_nothing(self):
        code, record, writes = self.run_enforce(plan={})
        self.assertEqual((code, record["skipped"], writes), (0, "empty_plan", []))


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
