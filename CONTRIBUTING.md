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

With the stack running (`make dev`) and your kubeconfig pointing at the same cluster:

```bash
K8PILOT_API_TOKEN=<token> KUBE_CONTEXT=K8Pilot backend/.venv/bin/python scripts/e2e_smoke.py
```

It deploys broken workloads into a temporary `k8pilot-e2e` namespace, checks that K8Pilot detects them, and deletes the namespace afterwards.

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
