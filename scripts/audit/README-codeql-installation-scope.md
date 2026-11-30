# CodeQL conflict scanner: installation canary

`codeql-conflict-scan.mjs` preserves its current scheduled `user/orgs` mode.
The source in this repository does not install itself into the local launchd
job. The opt-in `--installation-scope` mode prepares one organization at a time
for Project #39; it must not be described as a completed token cutover.

The trusted caller supplies a reviewed JSON file containing exactly these
fields:

```json
{
  "version": 1,
  "organization": "merglbot-core",
  "repositories": [{"id": 17, "name": "example"}]
}
```

The ID and name above are synthetic test values. For a real canary, bind the
approved organization and repository IDs to one installation grant. The caller
must inject its short-lived installation token as `GH_TOKEN` and specify both
`--installation-scope <file>` and `--output-dir <isolated-dir>`. The output
directory and its report files must be separate from the scheduled reports.
The output path must not contain a `..` component.
Directory and file aliases are refused. The scope must already exist as a
regular file outside the report paths. The scanner rejects a missing or
dangling scope before creating its output directory. No token value belongs
in the scope file or command arguments.

The scanner reads at most 64 KiB from the approved scope descriptor. Before
publishing, it checks the descriptor identity, file metadata and SHA-256
against the snapshot used for collection. The publisher rechecks that snapshot
under its lock before changing the reports and before promoting the staged
report. A mismatch aborts publication.
A malformed command line exits with status 1 without writing to either stream.

Before scanning, the tool refuses a missing `GH_TOKEN`, queries the
installation-only `/installation/repositories` endpoint, and requires its
complete paginated repository ID/name/owner set to equal the reviewed file.
The subprocess uses an empty isolated `gh` config directory, disables prompts
and clears secondary token variables so an expired lease cannot fall back to
the operator's saved `gh` login.
Workflow inspection requires Ruby with its standard YAML/Psych library on the
scheduled host. Keep `codeql_workflow_probe.rb` beside the scanner when installing it;
verify that dependency before replacing the existing scheduled script. The
probe parses YAML structure without executing it, follows reusable workflow
calls, and treats unreadable or unresolved calls as unswept. A sole
`workflow_call` trigger does not execute in the workflow's own repository;
other triggers alongside it do. Commented action references do not count.
Statically disabled jobs and steps are excluded. An unreadable workflow does
not stop inspection of later workflows, so confirmed conflicts remain visible
alongside the incomplete coverage result.
An `init` step without a confirmed `analyze` step is unverified rather than a
proven conflict or a clean zero.
Local composite action references are currently unswept because the scanner
does not inspect their action definitions; a known direct conflict remains in
the report even when another path is unresolved.
It scans only active repositories from that exact set. An unrelated visible
public repository, missing selected repository, wrong installation, permission
failure, or incomplete scan cannot become a clean result. This mode never calls
`/user/orgs` or `/orgs/{org}/repos`; `--org` in the legacy mode still uses
personal-user discovery and is **not** an installation cutover.

Report publication requires a valid calendar date and clock time with an
explicit offset or `Z`. A stale or future-dated scan exits 1 and does not replace the committed
report. For `future_report_timestamp`, verify the host clock before running the
next scan. For `future_committed_report_timestamp`, check the clock first. If
the committed report is still ahead of a verified clock, arrange operator-led
recovery using the procedure below.
If publication reports `report_transaction_unverified` or
`report_history_missing`, preserve the journal and existing report files for
operator inspection before restarting publication.
`report_history_mismatch` means the latest report does not match the committed
history boundary. `invalid_history_tail` means the final row could not be
validated.
Automatic recovery accepts version 2 journals with the staged report length
and SHA-256. If a journal lacks those fields or uses an older version, use
operator-led recovery.

1. Pause all publishers for the affected output directory and verify that no
   writer holds its lock. Preserve the complete output directory, including all
   transaction files, in a separate evidence location.
2. Verify the existing `latest.json` and final complete row of `history.jsonl`.
   If the pair cannot be verified, restore both files together from the same
   known-good backup. Before continuing, verify that the final history row
   matches the report, its recorded offset matches the history size, and the
   report's scan timestamp is at or before the verified host time. Keep
   publication paused if any check fails. Use a verified backup that meets all
   three conditions if the current pair remains future-dated.
3. After confirming the restored or repaired pair is authoritative, archive
   any obsolete `.report-journal`, `.report-journal.pending`, and
   `.report-latest.pending` outside the active output directory. A journal can
   refer to the identities of the previous pair and prevent a restart.
   Resume publication only after verifying the active directory again.

The publisher keeps the verified history revision through journal creation
and checks the journal bytes before the append. It checks the staged report,
history row and configured directory before promotion. Stdout
and stderr must be separate from the scope and all scheduled and isolated
report files. Failed stdout delivery returns 1 even after the report pair has
committed. A closed stderr progress reader alone does not change the scan's
exit code. A missing or unverifiable stderr descriptor fails closed with exit 1.

For this first canary, an ambiguous `403`/`404` from the CodeQL default-setup
endpoint, or a `404` for the workflow directory, is unswept and nonzero. Those
responses can mean unavailable configuration or missing operation permission;
the scanner cannot distinguish them using its repository listing alone. Before
expanding to repositories where those responses are expected, add an independently
verified permission/absence proof. Never classify the ambiguity as a clean zero.

Before adopting the mode in production, verify the App's repository
Administration:read, Contents:read and Metadata:read permissions, negative
off-target access, token refresh, natural scheduled coverage, and no hidden
personal credential fallback. Run one separately approved grant per
organization; a single installation token cannot cover the entire estate.
The current local launchd source and schedule remain unchanged until a
reviewed installation step and runtime proof are available.
