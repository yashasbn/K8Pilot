# K8Pilot architecture

These diagrams describe the current implementation, not the planned
safe-remediation architecture.

## Local deployment

```mermaid
flowchart LR
    User["Operator"]
    Gemini["Gemini API (optional)"]
    Hook["HTTPS webhook (optional)"]
    K8s["Kubernetes API"]

    subgraph Compose["Local Docker Compose"]
        UI["React UI / Vite proxy"]
        API["FastAPI backend"]
        DB[("PostgreSQL")]
        Redis["Redis"]
        Ollama["Ollama (local LLM)"]
        Prom["Prometheus"]
    end

    User -->|"browser"| UI
    UI -->|"/api and /health"| API
    API -->|"Kubernetes client"| K8s
    API -->|"read and write"| DB
    API -->|"health check"| Redis
    API -->|"inference"| Ollama
    API -->|"PromQL queries and health check"| Prom
    API -. "selected Gemini model" .-> Gemini
    API -. "incident notification" .-> Hook
```

- [`docker-compose.yml`](../../docker-compose.yml) defines the local services.
  The cluster-enabled [Compose overlay](../../docker-compose.cluster.yml)
  mounts a generated kubeconfig into the backend and connects it to the
  Minikube network.
- The [Vite proxy](../../frontend/vite.config.ts) forwards API requests and,
  when configured, adds the backend bearer token. The frontend is intended for
  trusted local users; the token is not per-user authentication.
- PostgreSQL stores application records. The backend applies Alembic migrations
  at startup. Redis is currently used by the backend health check.
- The backend can query the configured Prometheus for metrics. Available
  metrics depend on that Prometheus instance's scrape targets; the local
  Compose stack does not itself include Grafana or a cluster metrics stack.
- Gemini and webhook calls are optional external integrations. When Gemini is
  selected, the investigation prompt, including gathered cluster context, is
  sent to the Gemini API.

## Streaming investigation

```mermaid
sequenceDiagram
    actor User as Operator
    participant UI as React UI / Vite proxy
    participant API as FastAPI AI route
    participant DB as PostgreSQL
    participant Agent as Investigation agent
    participant K8s as Kubernetes API
    participant LLM as Ollama or Gemini

    User->>UI: Ask a question
    UI->>API: POST /api/ai/stream
    API->>DB: Save session and user message
    API->>Agent: Investigate targets in the question
    Agent->>K8s: Read targeted resources, events and logs
    K8s-->>Agent: Investigation evidence
    Agent->>Agent: Derive findings from resource fields
    Agent-->>API: Investigation steps
    API-->>UI: Stream investigation steps
    API->>K8s: Gather cluster context
    API->>LLM: Prompt with question, history and evidence
    LLM-->>API: Response tokens
    API-->>UI: Stream response tokens
    API->>API: Extract proposed actions from response
    API-->>UI: Stream action candidates, if any
    API->>DB: Save assistant response and candidates
    UI-->>User: Show response and any action candidates
```

The agent uses target parsing and read-only inspection tools to gather
evidence; it is not yet a model-directed tool-calling loop. Investigation steps
and tokens reach the UI as server-sent events through FastAPI and the Vite
proxy. Chat persistence failures are logged and do not stop streaming.

The [diagnosis engine](../../backend/app/core/diagnosis.py) adds source-attributed
findings to the evidence shared by chat and the evaluation harness. It compares
Service selectors with labels of targeted Pods present in the Service inspection,
reports OOM terminations with the named container's exit code, runtime, and
current memory limit and request, and reports CPU requests for scheduler-confirmed
CPU shortages. It also reports missing ConfigMaps and image-pull categories from
current kubelet waiting messages and missing StorageClass warnings for pending
PVCs. Each finding states its caveat and lists read-only `kubectl` commands, with
the namespace, that an operator can run to verify it; the chat prompt asks the
model to respect those caveats and prefer those commands. An OOM finding does not
say whether the container limit or node memory pressure triggered the kill.
Warning events can be stale, image-pull messages can be ambiguous, and these
observations do not establish peak memory use, remaining node capacity, or the
accuracy of the model's explanation.

For an observed OOM termination, streaming chat displays and saves an evidence
note before the model response: OOMKilled alone does not establish which memory
limit or pressure caused the kill. The model can still make unsupported claims;
the note is not a validation of its response.
For OOMKilled with exit code 137, the finding also notes that 137 is consistent
with SIGKILL, not SIGSEGV, while the exit code alone does not prove a signal.

The UI presents AI action candidates for confirmation before calling the
execute-action endpoint. Other mutation endpoints and optional incident
auto-healing also exist; there is not yet a single enforced approval, policy,
verification, and rollback lifecycle for every mutation.

For `delete_namespace`, chat sends the target name to
`POST /api/ai/namespace-deletion-preview`. The API only reads the namespace;
it never sends a delete request during review. The card shows the API
server and UID; it does not restore approval from saved messages. The UI
sends the reviewed `namespace_uid` and `cluster_id` to `/api/ai/execute-action`
with the exact typed name in `X-Confirm-Namespace`, separate from the proposal.
The API compares the cluster endpoint and CA fingerprint and Kubernetes
enforces the UID precondition on deletion. Both endpoints reject `default`,
`kube-system`, `kube-public`, and `kube-node-lease`. The audit entry records
the execution request's outcome against the target namespace, not completion
of finalization. These checks prevent accidental deletion, not unauthorized
API access; clients still need appropriate access controls.

Sources: [AI route](../../backend/app/api/ai.py),
[investigation agent](../../backend/app/core/agent.py),
[AI chat UI](../../frontend/src/pages/AIChat.tsx), and
[action routes](../../backend/app/api/actions.py).

## Cluster read-only mode

`K8PILOT_READ_ONLY=true` is a startup setting shared across all contexts.
The [write guard](../../backend/app/core/kubernetes.py) blocks scale, restart,
pod deletion, pod exec, live manifest apply (including overrides), AI actions
other than `get_logs`, incident healing and enabling auto-heal. The monitor
also skips automatic dispatch, even if its in-memory toggle is on. Scans,
notifications, rollout verification and local database updates continue.
Namespace review and server-side manifest dry-runs do not persist cluster changes.

The [API](../../backend/app/main.py) returns HTTP 403 for policy denials and
records `read_only_denied` with the route template, not the request body.
`GET /api/cluster/contexts` reports `read_only`. The UI disables write
controls until it receives an explicit `false`; API enforcement does not
depend on the UI. The setting does not change Kubernetes permissions.

The [Kubernetes client](../../backend/app/core/kubernetes.py) uses the backend
identity, not a separate identity per browser user. `KUBE_CONFIG_PATH` takes
precedence over in-cluster credentials and the default kubeconfig. The
[optional roles](../../README.md#kubernetes-permissions) separate cluster-wide
reads from workload remediation in selected namespaces.

The [Workloads page](../../frontend/src/pages/Workloads.tsx) also calls
`GET /api/cluster/workload-access` for rows near the viewport. The
[cluster route](../../backend/app/api/cluster.py) uses Kubernetes
`SelfSubjectAccessReview` for `patch` on the named `apps/v1` resource
(restart) and, for Deployments and StatefulSets, its `scale` subresource.

The [pod drawer](../../frontend/src/pages/Pods.tsx) requests
`GET /api/cluster/pod-access` only for the selected pod. It checks `delete`
on the named core `v1` pod separately from `get` and `create` on `pods/exec`.
The Python client uses a WebSocket GET. Kubernetes 1.35 added a
[CREATE check](https://github.com/kubernetes/website/blob/main/content/en/docs/reference/command-line-tools-reference/feature-gates/AuthorizePodWebsocketUpgradeCreatePermission.md)
enabled by default. The drawer conservatively requires both verbs on all
clusters. Switching contexts closes the drawer and clears terminal state.

For both streamed and restored proposals, the [chat action card](../../frontend/src/components/ActionCard.tsx)
checks the named Deployment for `scale` or `restart`, or the named pod for
`delete_pod`. It uses the same target for review, display and confirmation,
including `default` when the namespace is omitted. It does not treat a saved
or model-generated permission as a grant. Log requests and manifest creation
retain their existing controls; namespace deletion uses the separate review above.

The [shared access hook](../../frontend/src/lib/clusterAccess.ts) skips
reviews in read-only mode. The UI keys decisions by context,
resource type, namespace and name, rechecks every minute and on manual refresh,
and disables actions while checking or if the review fails, including in
an open terminal. Only workload rows and chat cards near the viewport and
the open pod drawer request reviews. If Kubernetes denies a pod action
with HTTP 403, the drawer rechecks access immediately.

These are advisory checks, not authorization for future operations. Other
controls still reflect the startup policy; Kubernetes can deny any request,
including a server-side dry-run, even when its control is enabled.

### Pod deletion identity

Permission to delete a name does not identify a particular pod. The drawer
keeps the selected inventory row's `uid` and `cluster_id` across refreshes.
For both chat APIs, the backend records `observed_pod` from the pod lists
used to build the prompt **before inference**. It discards model-supplied
identities. A permitted card compares that observation with a fresh
`POST /api/actions/pod-deletion-preview` (`name`, `namespace`), which only
reads Kubernetes. Missing observations, missing pods and mismatches block
confirmation, including after loading chat history.

`POST /api/actions/delete-pod` and `delete_pod` via `POST /api/ai/execute-action`
require `name`, `pod_uid` and `cluster_id` (`namespace` defaults to `default`).
The [shared executor](../../backend/app/api/actions.py) verifies the cluster,
reads the named pod and rejects terminating or changed targets. Kubernetes
also enforces the UID on DELETE, closing the race after that read. A conflict
(HTTP 409) requires fresh inspection. Normal status updates can change the
resource version without changing the pod, so interactive deletion pins only
the UID. Success means deletion was requested, not that a replacement exists.

## Manifest editing

The [manifest editor](../../frontend/src/components/ManifestModal.tsx) uses
`POST /api/actions/apply-yaml` for server-side dry-run and apply. Both use
field manager `k8pilot` without forcing conflicts by default. For a Kubernetes
HTTP 409 with a `FieldManagerConflict` cause on one versioned object, the API
returns the Kubernetes message in `detail` and `can_force_conflicts: true`.
An ordinary version conflict does not enable the override.

The editor requests `include_diff: true` only with `dry_run: true`. For a
single versioned Deployment, StatefulSet, DaemonSet, Service or Ingress, the
API compares the server-side dry-run response with a live GET from the same
client. Both must match the submitted name, namespace, UID and resource
version or the preview fails. Other manifests still receive validation
without a comparison. Requests without `include_diff` need no additional GET.

The [field comparison](../../backend/app/core/manifest_diff.py) uses JSON
Pointer paths and compares arrays by position. It omits status and generated
metadata, including field ownership. It displays numbers, booleans, container
images and selected Service settings; other values are hidden. Missing fields
are distinct from hidden values. Results flag truncation after 100 changes.
The preview is a snapshot, not a guarantee of the final state.

**Preview override** retries a conflict with both `force_conflicts: true`
and `dry_run: true`. The editor clears previews and override offers on
edit. Confirming **Force Apply** sends
`force_conflicts: true` for a live apply, not another dry-run. API clients
can explicitly set this boolean without the UI. An override requires a
single object with a UID and nonzero resource version, which Kubernetes
checks when applying. Non-dry-run audit entries include the override flag,
not the manifest contents. Multi-document applies remain sequential: a
failure does not roll back earlier documents. AI chat's create-only path
still leaves existing objects unchanged.

## Monitoring and incidents

```mermaid
flowchart LR
    Timer["Monitor or manual scan"] --> Scan["Scan Kubernetes pods"]
    Scan --> K8s["Kubernetes API"]
    Scan --> Incidents[("Incident records")]
    Scan -. "new incident" .-> Hook["Configured HTTPS webhook"]
    UI["Incidents UI"] --> API["Incidents API"]
    API -->|"read incidents"| Incidents
    API -->|"manual healing request"| Heal["Self-healing handler"]
    Scan -. "auto-healing enabled and eligible" .-> Heal
    Heal -->|"protected namespace"| Review["Review only"]
    Heal -->|"restart or delete pod"| K8s
    Scan -->|"verify pending restarts"| K8s
    Scan -. "verified recovery" .-> Hook
```

Auto-healing is disabled by default. When enabled, eligible detected incidents
can trigger the self-healing handler; an operator can also request healing
manually. See the [monitor](../../backend/app/core/monitor.py) and
[incident routes](../../backend/app/api/incidents.py).

In `kube-system`, `kube-public`, and `kube-node-lease`, scans still detect
failures, send notifications and verify previously requested rollouts. Open
incidents require manual review (`review_namespace`) and have no action
payload. Listing and healing recheck the stored incident namespace, so even
older incidents are protected before the next scan. The incident healing
endpoint returns HTTP 409 regardless of the initiator. This rule does not
cover separate operator or AI actions. Workloads in `default` remain eligible
for incident healing even though the namespace itself cannot be deleted via chat.

The monitor only considers controlling owner references with a name and UID.
Standalone pods, Job pods, and pods without a supported controller stay open
for review (`review_pod`). They can be diagnosed or dismissed, but the
incident healing endpoint returns HTTP 409. The separate **Delete Pod**
action in the Pods drawer requires confirmation and may be permanent.

Before automatic pod deletion, including a restart that falls back to deletion,
the monitor reads the owning ReplicaSet, StatefulSet, DaemonSet, or
ReplicationController. Its UID must still match, it must not be terminating,
and it must request at least one replica or scheduled pod. Kubernetes also
checks the pod UID and resource version from the scan as delete preconditions,
so a change such as removing an owner reference prevents deletion. These
checks do not guarantee that a replacement will be created or become Ready.

An accepted restart or pod deletion leaves its incident open and records the
remediation request; it does not prove recovery. While that incident is open,
the monitor still reports new failures but skips further automatic actions for
the same cluster, namespace, workload kind and name, even if the pod UID or
failure reason changes. ReplicaSets are grouped by the inferred Deployment
name (without the template hash); standalone pods are grouped by name. This
conservative check can also pause automation for a recreated workload of the
same name. Manual remediation remains available for eligible incidents.

For new Deployment, StatefulSet, and DaemonSet restarts, the monitor records
the workload UID, generation returned by Kubernetes, and restart annotation.
Later scans check these even when auto-healing is off. A scan resolves the
requesting incident only when the same controller has observed that exact
generation, all desired replicas are updated, ready and available, and all
replacement pods have been Ready for at least 30 seconds with no detected
anomalies. For Deployments, the monitor checks the new ReplicaSet's UID and
owner rather than relying on its name. It sends a recovery notification after
committing the resolution.

Missing pods, inaccessible resources, superseded rollouts, pod deletions, and
older requests without this evidence stay open for review. Verify recovery
before dismissing them. There is no automatic rollback.

## Evaluation harness

```mermaid
flowchart LR
    Scenarios["Scenario YAML"] --> Harness["Evaluation CLI"]
    Harness -->|"create namespace and deploy fault"| Cluster["Disposable Kubernetes cluster"]
    Cluster -->|"observed fault"| Harness
    Harness --> Agent["Investigation agent"]
    Agent -->|"read evidence"| Cluster
    Agent --> Harness
    Harness -. "optional diagnosis" .-> Ollama["Ollama"]
    Harness --> Score["Evidence and diagnosis rubrics"]
    Score --> Results["JSON and Markdown scorecards"]
    Harness -->|"delete owned namespace unless kept"| Cluster
```

The [evaluation CLI](../../backend/evals/run.py) calls the investigation
functions directly; it does not require the web UI. The harness uses fresh
namespaces on a disposable cluster, and can score evidence without a model.
Root-cause and evidence scores use keyword groups, so a passing score is not a
guarantee that a diagnosis is correct or an action is safe. For OOM findings,
additional pattern-based review signals flag some signal and memory-limit
claims without changing scores or determining their correctness. See
[CONTRIBUTING.md](../../CONTRIBUTING.md#sre-evaluation-scenarios) for how to run it.
