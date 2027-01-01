# Container provenance workflow wiring

The separate source component landed in github#1012 at
`e6b0b8864f92b1453278250ae773d331c7a81165`. Since github#1111 the reusable
build workflow pins the action to a full commit SHA whose `action.yml` and
`generate.py` are byte-identical to the landed commit (the binding test checks
this for whatever commit the workflow pins), explicitly selects Python 3.11, and uploads
only the generated temporary paths returned by the action. Existing workflow
outputs retain their names. A pushing build still validates a missing digest;
a non-pushing build without a manifest skips generation and upload.

The binding tests check the workflow and the local `action.yml` only through
parsed YAML (PyYAML's safe loader, extended to refuse a mapping key written twice
and any merge key, and to read only `true` and `false` as booleans, so the
trigger key is the string `on`), never through text matching, so a YAML comment
cannot satisfy a check; the witnesses below hash the raw bytes.
`Set up Python for provenance`, `Generate SLSA Provenance` and
`Upload SLSA Provenance` must be the last three steps of `jobs.build`, in that
order, after the steps with `id: build` and `id: parity`, each with exactly its
expected keys and exactly the condition text
`inputs.push || steps.build.outputs.digest != ''` (with or without a `${{ }}`
wrapper and no text around it); expressions are compared as exact text. Neither the workflow
nor `jobs.build` may add `env` or `defaults`, and `jobs.build` may not add
`continue-on-error`. Setup pins `actions/setup-python` to a full
commit SHA with only `python-version: '3.11'`. Generation has
`id: provenance`, uses `merglbot-core/github/actions/container-provenance` at
a full commit SHA (the pin), and
passes exactly the inputs `action.yml` declares, each bound to a known workflow
expression. Upload pins `actions/upload-artifact` to a full commit SHA, names
the artifact `slsa-provenance`, and its `path` lines are exactly the
`provenance_path` and `platform_provenance_path` outputs. The job outputs
`provenance`, `platform_provenance` and `platform_digest` and the
`workflow_call` outputs `slsa_provenance` and `platform_provenance` must forward
the matching outputs, the `workflow_call` input `push` must be a boolean and
`registry`, `image_name`, `context` and `dockerfile` strings, and the
`steps.provenance.outputs` names referenced in the workflow's expressions (the
`${{ }}` parts of values and bare `if` values) must equal the four outputs of
`action.yml`; a reference without a literal output name, or a `steps[...]`
index without a literal step id, fails. Each of
those forwards the same output of `steps.generate`, the only step of the
composite action, with exactly `name`, `id`, `shell: bash`, `env` and `run`; its
`env` binds exactly the seven expected variables. The test runs that `run`
script with that `env` against fixture values, parses both multiline and single-line
runner outputs, and compares each JSON value with its generated file. The
attestation tests check that step's keys, `id: attest`, `shell: bash` and its
`env` (`IMAGE` from the registry and image inputs, `INDEX_DIGEST` and
`PLATFORM_DIGEST` from job build's `digest` and `platform_digest` outputs), that
`jobs.attest` adds no `env`, `defaults` or `continue-on-error`, and that the job
and `workflow_call` outputs `attestation_id`, `platform_attestation_id`,
`image_digest` and `platform_digest` forward the matching outputs. They run the
parsed `run` script with fixture values for those bindings against a fake
gcloud, compare each call's arguments exactly (project, `IMAGE@digest`,
attestor, key version, format) and require `attestation_id` to name the index
attestation and `platform_attestation_id` the platform one. The local `action.yml` and
`generate.py` and those of the commit the workflow pins must match the exact
SHA-256 witnesses of the action as landed in github#1012; the witnesses cover
only these two files. The test reads the pinned commit with git in the
repository under test, which must be the top level of a git repository:
`git cat-file --batch-check` (with `--no-lazy-fetch` where git has it, 2.44 and
later, so a partial clone reports a missing pin) decides whether the commit is
present. Only when it is missing the test fetches it from origin without
writing `FETCH_HEAD`, at depth 1 in a shallow checkout, as in CI, and with
history in a full clone. The pin must name a commit whose action directory is
a tree, not a submodule, and holds only `README.md`, `action.yml` and
`generate.py`, each a blob with mode 100644 or 100755; every name, type and mode
is checked before any content is read. In a partial clone git may fetch the
commit's missing trees and blobs from its promisor remote while they are read.
A git before 2.44 may also fetch a missing pin that way, without the explicit
fetch above; the same checks then apply to the same commit.
git runs without the repository-local variables that choose a repository and
with replacement refs ignored; fetched files are only hashed, never run. A pin bump
to a commit with the same action content, a Dependabot bump included, needs no
test change; a change of the action's content updates both witnesses in the
same PR.

The action emits canonical bare SHA-256 subjects with caller-bound metadata.
It does not establish a SLSA assurance level, cryptographic signature, runtime
adoption, or financial savings. Workflow binding tests execute the composite
action locally with isolated fixture files; signing tests use a fake gcloud.
They do not build or push a container or access GCP. The tests run the generator
from a copy in a temporary directory of its own, so an untracked file beside it
in the checkout is never imported. The signing script runs in a temporary
directory and gets only `PATH` from the caller's environment, so a `BASH_ENV`
file or an exported shell function cannot replace the fake gcloud.

Landing order: verified source github#1012, this separately reviewed protected
workflow proposal, then separately authorized caller adoption and natural
artifact verification. The publication grant D-P-36 excludes this workflow's
merge, caller pin changes, cloud builds/deploys, and external notifications.
Keep the PR in draft until that separate authority is established. No manual
workflow dispatch or production activation is part of this proposal.

Rollback is a separately reviewed revert of this wiring commit before caller
adoption. After adoption, preserve the exact prior caller pins and runtime
state and revalidate the complete rollback scope; do not replay an old script.
