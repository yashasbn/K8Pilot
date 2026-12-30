# K8Pilot – AI Cloud Operations Platform

Your AI DevOps Engineer. Connect a Kubernetes cluster and get AI-powered monitoring, incident analysis, cost optimization, and auto-healing.

**[Watch the captioned K8Pilot demo (54 seconds, WebM)](docs/demo/k8pilot-demo.webm)**

Follow a failing checkout pod on a local Kubernetes cluster. Start with live metrics and incident alerts, inspect the logs, then compare them with a saved Ollama diagnosis. The tour also covers action approvals, workload controls, a YAML dry-run, Service and Ingress routing, and the audit trail for a separate scaling operation.

## Disk Space & Resource Requirements

Running the full K8Pilot stack locally requires a minimum amount of disk space and system resources to accommodate Docker images, local AI models, and the local Kubernetes cluster:

- **Disk Space**: **~15 GB to 25 GB** of free space is highly recommended:
  - **Docker Images & Databases**: ~5 GB (Backend, Frontend, Postgres, Redis, Prometheus).
  - **Local AI Models (Ollama)**: ~2 GB to 10 GB depending on the model (e.g. `llama3` is 4.7 GB, `gemma2:2b` is 1.6 GB).
  - **Minikube VM / Storage**: ~5 GB for cluster state, caches, and sample container workloads.
- **RAM**: **Minimum 16 GB** (with 8 GB allocated to Minikube).
- **CPU**: **4+ Cores** (recommended for running local Ollama inference efficiently).

---

## Prerequisites

- Docker Engine 28+ with the [Docker Compose plugin](https://docs.docker.com/compose/install/). On Windows and macOS, use Docker Desktop in Linux container mode or, on macOS, Colima.
- [Minikube](https://minikube.sigs.k8s.io/docs/start/) and [kubectl](https://kubernetes.io/docs/tasks/tools/).
- GNU Make and OpenSSL on macOS/Linux, or Windows PowerShell on Windows.
- [Helm](https://helm.sh/docs/intro/install/) only if installing the optional in-cluster monitoring stack.

Python, Node.js, and Ollama run in containers for the quick start. On Windows, `.\run.ps1 setup` can install prerequisites using Chocolatey.

## Quick Start

### macOS/Linux

```bash
make dev
# Optional: deploy test workloads
make deploy-sample
```

### Windows

```powershell
.\run.ps1 dev
# Optional: deploy test workloads
.\run.ps1 deploy-sample
```

Both commands start the `K8Pilot` Minikube profile with the Docker driver, export only that context to the ignored `infra/docker/kube-config.local.yaml`, and start the same Compose stack. Keep the generated kubeconfig private; it contains cluster credentials. Run `docker compose up -d --build` instead if you only need the app without a Kubernetes cluster.

On the first run, Ollama downloads `llama3` (~4.7 GB). To use a smaller model or avoid a conflicting PostgreSQL port, set `OLLAMA_MODEL=llama3.2:1b` or `K8PILOT_DB_PORT=15432` in an untracked root `.env` before starting. Check `docker compose logs ollama` if the model is not yet available.

### Local security and alerts

The development stack publishes ports only on IPv4 loopback. The cluster-enabled launchers generate a token for the backend API and pass it to the frontend's server-side proxy, not to the browser. To call the backend API directly, export your own `K8PILOT_API_TOKEN` before launching and supply it as a bearer token. The frontend trusts local users; don't publish its ports or proxy it to an untrusted network. A shared deployment needs per-user authentication and permissions, and a least-privilege Kubernetes identity.

To enable incident notifications, set `INCIDENT_WEBHOOK_URL` in the untracked root `.env` and rerun the dev command. Use an HTTPS URL for a trusted Slack, Discord, or compatible receiver: the backend sends incident titles, messages, and namespaces. The UI can test the configured webhook but never reads or changes its URL.

For **read-only mode**, set `K8PILOT_READ_ONLY=true` in the untracked root `.env` and rerun the dev command, or export it before starting the backend directly. Check for **Read-only mode** above the cluster selector. The setting applies to every context and defaults to `false`. Changing it requires restarting the backend with the new configuration.

This blocks live Kubernetes changes, pod terminal commands, and manual and automatic healing through K8Pilot. Logs, diagnosis, scans, incident dismissal, notifications, and server-side dry-runs still work. Kubernetes may require write permissions even for dry-runs. This is an application guard, not a replacement for RBAC: it does not restrict other clients or scripts such as the smoke test.

For Kubernetes-enforced limits, [bind the viewer and optional operator roles](#kubernetes-permissions) to a dedicated backend identity.

Keep auto-healing off unless you want K8Pilot to modify workloads. The monitor still reports incidents in `kube-system`, `kube-public`, and `kube-node-lease`, but neither the agent nor the incident **Auto-Heal** button can restart workloads or delete pods there. This protection does not restrict separate operator actions or replace Kubernetes RBAC.

The monitor also flags standalone pods, Job pods, and pods without an identifiable supported controller for manual review. Before automatically deleting a pod, it checks the owning ReplicaSet, StatefulSet, DaemonSet, or ReplicationController and requires the scanned pod UID and resource version to match. Replacement is not guaranteed. **Delete Pod** in the Pods drawer can permanently remove a pod.

**Deleting a namespace from AI chat removes all its resources and cannot be undone.** Choose **Review deletion** to read the live namespace, check the API server and namespace UID, then type the exact name and choose **Delete namespace**. A changed cluster or a recreated namespace invalidates the review. The API blocks deletion of `default`, `kube-system`, `kube-public`, and `kube-node-lease`. A successful request does not mean deletion has finished: finalizers may keep the namespace in `Terminating`.

In the YAML editor, **Dry-Run** compares the live workload, Service or Ingress with Kubernetes' proposed result. It shows up to 100 changed fields without applying them. Some values are hidden, and status and server bookkeeping are excluded. Editing the YAML clears the preview. New objects, unsupported kinds and multi-document manifests get validation only.

**Dry-Run** and **Apply** respect fields managed by other tools. On an ownership conflict, review the manager and field paths. Edit the YAML to avoid the conflict or select **Preview override** to see the effect of taking ownership without writing. **Force Apply** is a separate, confirmed live change. Both previews and overrides require one object with its original UID and resource version. Reload the live manifest if the object has changed.

An accepted remediation leaves the incident open and pauses automatic retries for that workload, including replacement pods. New failures are still reported. After a Deployment, StatefulSet, or DaemonSet restart, a later scan can resolve the incident once it verifies the exact rollout and all replacement pods have been Ready for at least 30 seconds. Pod deletions and requests without verifiable rollout data still require manual review. Verify recovery before dismissing an incident. For older incidents without resource identities, rescan the originating cluster before attempting remediation.

### Kubernetes permissions

The [RBAC manifest](infra/rbac/roles.yaml) defines two ClusterRoles. It creates no accounts or bindings and does not change the backend's identity. As an administrator, verify the target context first. This example uses a new identity namespace, separate from the workloads:

```bash
kubectl config current-context
kubectl apply -f infra/rbac/roles.yaml
kubectl create namespace k8pilot-system
kubectl -n k8pilot-system create serviceaccount k8pilot
kubectl create clusterrolebinding k8pilot-viewer --clusterrole=k8pilot-viewer \
  --serviceaccount=k8pilot-system:k8pilot
```

**Viewer** covers all namespaces because the monitor scans cluster-wide and the inventory supports all-namespace views. Pod specs, events and logs can contain sensitive information. Pair this role with `K8PILOT_READ_ONLY=true` to disable write controls. Even server-side dry-runs require the corresponding Kubernetes write permission.

**Optional operator** adds scaling, rollout restarts and pod deletion. Use a **RoleBinding** in each approved workload namespace (replace `team-a` with an existing namespace), not a ClusterRoleBinding:

```bash
kubectl -n team-a create rolebinding k8pilot-operator --clusterrole=k8pilot-operator \
  --serviceaccount=k8pilot-system:k8pilot
```

Only grant this in trusted namespaces. Kubernetes `patch` on Deployments, StatefulSets and DaemonSets permits changing the whole pod template, not just the restart annotation. Use admission policies for finer limits. Neither role directly grants access to Secrets or ConfigMaps, pod exec, namespace deletion or RBAC changes. Grants from other bindings still apply.

On **Workloads**, K8Pilot checks the backend identity's access for each visible workload. Scaling and restarting are separate permissions. If a check fails, both controls stay disabled and you can still inspect YAML. Use **Refresh workloads** to recheck after changing a binding.

On **Pods**, opening a pod checks **Delete Pod** and **Terminal** separately. The operator role permits deletion in bound namespaces, not terminal access. The terminal requires both `get` and `create` on `pods/exec` for that pod, even on older clusters that accept `get` alone. Use **Refresh access** after a binding change. While a check is pending or unavailable, both actions stay disabled; logs, events, details and diagnosis remain available.

In **AI Assistant**, proposals to scale or restart a Deployment or delete a pod use the same checks before **Confirm & Run** becomes available. Permission checks do not verify whether an action is appropriate: AI diagnoses, commands and manifests can be wrong, so review them before acting. Saved chats are checked against the **current** context, not the one where the conversation started. Check the displayed target before confirming. An omitted namespace means `default`. Use **Refresh access** after a binding changes. **Deny** remains available even if the check fails.

K8Pilot filters recognizable examples and conditional suggestions out of action cards. This is a heuristic, not a guarantee. Chat waits for a successful completion signal from Ollama or Gemini before offering actions or YAML **Apply**. If the stream fails or disconnects, retry rather than acting on the partial answer.

**Pod deletion is tied to the original cluster and pod UID, not just the name.** If a StatefulSet replaces `web-0`, an old drawer or chat cannot delete the replacement. Reopen the pod to inspect it. For AI deletion, request a new proposal naming the pod and namespace if the original pod was not in the assistant's inventory or the chat predates identity checks. Deleting a standalone pod can be permanent.

Read-only mode takes precedence. These permission checks do not cover manifests, namespace deletion or incident remediation. Kubernetes still authorizes each request when it runs.

Run the backend in `k8pilot-system` with `serviceAccountName: k8pilot` and its projected service account token, or set `KUBE_CONFIG_PATH` before starting the backend directly to a private, single-context kubeconfig using the restricted identity. Use short-lived credentials; never commit them. The Minikube launchers export their own context and **do not switch identities** when you install these roles.

## Access Points

| Service    | URL                          | Credentials  |
|------------|------------------------------|--------------|
| Frontend   | http://localhost:5173        | -            |
| Backend API| http://localhost:8000/docs   | -            |
| Prometheus | http://localhost:9090        | -            |
| Grafana    | http://localhost:3000        | admin/admin  |

## Project Structure

```
K8Pilot/
├── backend/              # FastAPI application
│   ├── app/
│   │   ├── api/          # Route handlers
│   │   ├── core/         # Config, K8s client
│   │   ├── models/       # SQLAlchemy models
│   │   └── services/     # Business logic
│   ├── requirements.txt
│   └── Dockerfile
├── frontend/             # React + Vite + Tailwind
│   └── src/
│       ├── components/
│       └── pages/
├── infra/
│   ├── kind/             # Kind cluster config
│   ├── helm/             # Helm values for monitoring
│   ├── rbac/             # Optional Kubernetes access roles
│   └── docker/           # Additional Dockerfiles
├── docker-compose.yml    # Local application and dependencies
└── Makefile              # All dev commands
```

## Development

Install dev dependencies once, then run the same checks CI runs (lint, type checks, tests):

```shell
make setup-dev && make check            # macOS/Linux
.\run.ps1 setup-dev; .\run.ps1 check    # Windows PowerShell
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the end-to-end smoke test, SRE evaluation scenarios, and database migration workflow.

### macOS/Linux
```bash
# See all available commands
make help

# Tear down everything
make clean
```

### Windows (PowerShell)
```powershell
# See all available commands
.\run.ps1 help

# Tear down everything
.\run.ps1 clean
```

## Architecture

```mermaid
flowchart LR
    User["Operator"] --> UI["React UI / Vite proxy"]
    UI -->|"/api"| API["FastAPI backend"]
    API --> K8s["Kubernetes API"]
    API --> DB[("PostgreSQL")]
    API --> Ollama["Ollama"]
    API --> Prom["Prometheus"]
    API -. "health check" .-> Redis["Redis"]
    API -. "optional model" .-> Gemini["Gemini API"]
    API -. "optional incident notifications" .-> Hook["Webhook receiver"]
```

See the [architecture README](docs/architecture/README.md) for deployment,
investigation, monitoring, and evaluation flows.
