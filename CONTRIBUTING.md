# Contributing to K8Pilot

Thanks for helping make K8Pilot better! This guide covers the local workflow and what CI expects.

## Setup

Requirements: Docker, Python 3.12, Node.js 22.12+, and minikube (or any cluster) for end-to-end work.

```bash
make setup-dev          # macOS/Linux
.\run.ps1 setup-dev     # Windows PowerShell
```

This creates `backend/.venv` and installs backend and frontend dev dependencies.

## Checks

Run everything CI runs before opening a pull request:

```bash
make check              # or: .\run.ps1 check
```

| Target      | Backend                         | Frontend          |
|-------------|---------------------------------|-------------------|
| `lint`      | `ruff check`, `ruff format --check` | `eslint`      |
| `typecheck` | `mypy`                          | `tsc --noEmit`    |
| `test`      | `unittest` with coverage        | `vitest`          |

Auto-format backend code with `backend/.venv/bin/ruff format backend`.

### End-to-end smoke test

Use a disposable cluster with the stack running (`make dev`), `K8PILOT_READ_ONLY=false` and your kubeconfig pointing at the same cluster. The smoke test creates and deletes Kubernetes resources directly, outside the backend's read-only policy:

```bash
K8PILOT_API_TOKEN=<token> KUBE_CONTEXT=K8Pilot backend/.venv/bin/python scripts/e2e_smoke.py
```

It deploys broken workloads into a temporary `k8pilot-e2e` namespace, checks detection and manifest validation, verifies that a ConfigMap ownership conflict requires an explicit override, and previews a Service port change without modifying it. It deletes the namespace afterwards.

Before the smoke test, the [kind CI job](.github/workflows/ci.yml) installs the [RBAC roles](infra/rbac/roles.yaml) and binds two disposable service accounts. [check_rbac.py](scripts/check_rbac.py) uses the CI administrator's `SubjectAccessReview` permission to verify both accounts' reads, write boundaries inside and outside the operator namespace, and denied operations. The application roles do not need this permission. Keep the smoke and evaluation fixtures on the disposable cluster's admin context; they create and delete namespaces.

### SRE evaluation scenarios

Use a disposable cluster with access to the scenario container images. The harness
creates intentionally failing workloads in fresh, randomly named namespaces. It
deletes only namespaces it created, unless `--keep` is specified; interrupted
runs may leave namespaces labeled `k8pilot.dev/eval=true` for manual inspection.
Review the scenarios before running them, and do not use a production cluster.

```bash
make eval                                      # macOS/Linux; evidence only
make eval EVAL_ARGS="--scenario oomkilled"     # one scenario
make eval EVAL_ARGS="--llm --model llama3"     # optional local Ollama diagnosis
```

```powershell
.\run.ps1 eval
.\run.ps1 eval --scenario oomkilled
.\run.ps1 eval --llm --model llama3
```

The commands default to the `K8Pilot` context; set `KUBE_CONTEXT` to select
another cluster. `--llm` requires a running Ollama server with the chosen model
already available and sufficient memory. JSON and Markdown results are written
to the ignored `backend/evals/results/` directory. CI runs evidence-only
evaluation; `--min-evidence 1` requires all rubric terms to be found. Evidence
matching is a small, keyword-based test, not a measure of overall diagnostic
quality or action safety. LLM runs additionally check a limited root-cause rubric
and selected unsafe action proposals.

For a single observed Service/Pod label mismatch, LLM scorecards also compare
explicit selector and Pod label value claims against the actual investigation
evidence. Results are reported separately as consistent, contradiction, or
inconclusive; they do not change the keyword scores or CI exit status. This
conservative check does not evaluate arbitrary paraphrases, multiple mismatches,
missing labels, code blocks, or the overall diagnosis. Inconclusive is not a
pass, and every result still needs human review.

When an inspected Pod has a scheduler-reported CPU shortage, the scorecard also
flags direct `kubectl top node(s)` or `kubectl top pod(s)` mentions for review.
This identifies a command, not whether the advice is wrong: usage metrics can be
useful alongside scheduling evidence, but do not establish available requested
capacity. A missing match is not a pass and alternative commands are not
analyzed. This signal also leaves the keyword scores and exit status unchanged.

When an inspected Pod has an OOMKilled finding, LLM scorecards flag sentences
that mention both exit code 137 and SIGSEGV, or both exceeding and a memory
limit. Review these in context: negations, hypotheticals, and examples can be
flagged, and neither a missing match nor an OOMKilled reason proves a cause.
This narrow pattern check can miss other wording; counts may overlap, and it
does not change keyword scores or CI exit status.

LLM scorecards also flag explicit references to a namespace other than the
scenario namespace for review, including quoted namespace names and namespace
flags on `kubectl` commands. A reference can be appropriate, and absence of a
match does not validate the advice: unquoted prose names other than `default`,
implicit command contexts, variables, and other phrasings are not checked. This
pattern-based check can also flag quoted examples or negated advice; it does
not change keyword scores or CI exit status.

LLM scorecards also pass each `kubectl` command in code formatting (fenced
blocks and inline code) to the local `kubectl` with `--help`, an empty
kubeconfig, and no `PATH`, and report rejected subcommands and flags, such as
`kubectl top pod --since`, for review. The parser never contacts a cluster;
arguments after `--` and shell operators such as `|` are not passed to it.
Accepted commands may still use wrong resource types, names, or namespaces, or
be poor advice; commands in prose are not checked. Results depend on the
installed `kubectl` version, are reported as unavailable without `kubectl`, and
do not change keyword scores or CI exit status.

For explicitly named Deployments in `kubectl get`, `describe`, and `edit`
commands, LLM scorecards flag a missing namespace flag or the scenario
namespace used as the Deployment name for review. The checker only recognizes
commands in code formatting with the verb and resource immediately after
`kubectl`; it does not validate resource existence, shell variables, context,
other resource kinds, or the overall advice. A flagged command can be valid,
and no match is not a pass. These warnings do not affect scores or exit status.

The library includes failed readiness probes, unschedulable CPU requests, a
service selector mismatch, and a pending PVC with a missing storage class, as
well as the original container-failure scenarios. Event-based scenarios wait
for the relevant pod or PVC warning; the service scenario waits for a healthy
pod and a service with no matching pods or ready endpoints. The CPU scenario
requests more CPU than a typical node can provide but does not consume it.

When adding a scenario, `fault_source` defaults to `container`, which matches
container-state `fault_reasons` and optional `min_restarts`. For `pod_event` or
`pvc_event`, provide `fault_reasons` and a `fault_message` substring; PVC events
also require the `claim` name. For `service_endpoints`, provide the `service`
name and the `NoReadyEndpoints` reason. Evidence and root-cause rubrics should
describe observable diagnostic signals rather than terms only present in the
question.

## Database changes

Schema changes need an Alembic migration. The backend applies migrations on startup.

```bash
cd backend
.venv/bin/alembic revision --autogenerate -m "describe change"
.venv/bin/alembic upgrade head && .venv/bin/alembic check
```

## Pull requests

- Branch from `main`; never push directly to `main`.
- Keep pull requests focused, and add tests for behavior you change or fix.
- CI (GitHub Actions) must be green before merging.
- Never commit secrets, kubeconfigs, or API tokens.
