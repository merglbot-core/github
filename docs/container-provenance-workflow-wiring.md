# Container provenance workflow wiring

The separate source component landed in github#1012 at
`e6b0b8864f92b1453278250ae773d331c7a81165`. The reusable build workflow now
references the immutable source at `5b04c8ec5aa54c1c00f4b1af7f193761294e5872`
(github#1111; `action.yml` and `generate.py` are byte-identical to the landed
commit, so both witnesses are unchanged), explicitly selects Python 3.11, and uploads
only the generated temporary paths returned by the action. Existing workflow
outputs retain their names. A pushing build still validates a missing digest;
a non-pushing build without a manifest skips generation and upload.

The binding tests check the workflow and the local `action.yml` only through
parsed YAML (PyYAML's safe loader, extended to refuse a mapping key written twice
and any merge key), never through text matching, so a YAML comment cannot
satisfy a check; the witnesses below hash the raw bytes.
`Set up Python for provenance`, `Generate SLSA Provenance` and
`Upload SLSA Provenance` must be the last three steps of `jobs.build`, in that
order, after the steps with `id: build` and `id: parity`, each with exactly its
expected keys and the condition `inputs.push || steps.build.outputs.digest != ''`
(with or without a `${{ }}` wrapper and no text around it). Neither the workflow
nor `jobs.build` may add `env` or `defaults`, and `jobs.build` may not add
`continue-on-error`. Setup pins `actions/setup-python` to a full
commit SHA with only `python-version: '3.11'`. Generation has
`id: provenance`, uses exactly the test's single pin literal
`PROVENANCE_SOURCE` of `merglbot-core/github/actions/container-provenance`, and
passes exactly the inputs `action.yml` declares, each bound to a known workflow
expression. Upload pins `actions/upload-artifact` to a full commit SHA, names
the artifact `slsa-provenance`, and its `path` lines are exactly the
`provenance_path` and `platform_provenance_path` outputs. The job outputs
`provenance`, `platform_provenance` and `platform_digest` and the
`workflow_call` outputs `slsa_provenance` and `platform_provenance` must forward
the matching outputs, and the `steps.provenance.outputs` names referenced in the
workflow's parsed values must equal the four outputs of `action.yml`. Each of
those forwards the same output of `steps.generate`, the only step of the
composite action, with exactly `name`, `id`, `shell: bash`, `env` and `run`; its
`env` binds exactly the seven expected variables. The test runs that `run`
script with that `env` against fixture values, parses both multiline and single-line
runner outputs, and compares each JSON value with its generated file. The
attestation test runs the parsed `run` script of
`Create Binary Authorization Attestation`. The local `action.yml` and
`generate.py` must match the exact SHA-256 witnesses read from the pinned source
commit; the witnesses cover only these two files. For a future pin bump, first
re-read the new landed commit, then update the workflow pin,
`PROVENANCE_SOURCE` and both witnesses together; rerun the binding and action
tests. Tests do not fetch code or call git.

The action emits canonical bare SHA-256 subjects with caller-bound metadata.
It does not establish a SLSA assurance level, cryptographic signature, runtime
adoption, or financial savings. Workflow binding tests execute the composite
action locally with isolated fixture files; signing tests use a fake gcloud.
They do not build or push a container or access GCP.

Landing order: verified source github#1012, this separately reviewed protected
workflow proposal, then separately authorized caller adoption and natural
artifact verification. The publication grant D-P-36 excludes this workflow's
merge, caller pin changes, cloud builds/deploys, and external notifications.
Keep the PR in draft until that separate authority is established. No manual
workflow dispatch or production activation is part of this proposal.

Rollback is a separately reviewed revert of this wiring commit before caller
adoption. After adoption, preserve the exact prior caller pins and runtime
state and revalidate the complete rollback scope; do not replay an old script.
