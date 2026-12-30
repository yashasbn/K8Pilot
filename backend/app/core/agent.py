from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncGenerator

import httpx
from kubernetes.client.exceptions import ApiException

from app.core.config import settings
from app.core.diagnosis import SelectorComparison, resource_findings, selector_findings, storage_findings
from app.core.kubernetes import (
    cluster_identity,
    get_apps_client,
    get_custom_objects_client,
    get_k8s_client,
    is_k8s_available,
)

logger = logging.getLogger(__name__)


# ── Kubernetes Inspection Tools ─────────────────────────────────────────────


def tool_get_pod_status(name: str, namespace: str = "default") -> dict:
    """Fetch status, container states, restart counts, and conditions for a pod."""
    if not is_k8s_available():
        return {"error": "Cluster not connected"}
    try:
        v1 = get_k8s_client()
        pod = v1.read_namespaced_pod(name=name, namespace=namespace)
        containers = []
        for cs in pod.status.container_statuses or []:
            state = "unknown"
            reason = ""
            message = ""
            if cs.state.waiting:
                state = "waiting"
                reason = cs.state.waiting.reason or "Waiting"
                message = cs.state.waiting.message or ""
            elif cs.state.terminated:
                state = "terminated"
                reason = cs.state.terminated.reason or f"Exit {cs.state.terminated.exit_code}"
                message = cs.state.terminated.message or ""
            elif cs.state.running:
                state = "running"
            container: dict = {
                "name": cs.name,
                "ready": cs.ready,
                "restart_count": cs.restart_count,
                "state": state,
                "reason": reason,
                "image": cs.image,
            }
            if message:
                container["message"] = message
            # The current state of a crash-looping container is just "waiting";
            # why it died (e.g. OOMKilled, exit 1) lives in the last state.
            last = cs.last_state.terminated if cs.last_state else None
            if last:
                container["last_termination"] = {
                    "reason": last.reason or "",
                    "exit_code": last.exit_code,
                    "finished_at": last.finished_at.isoformat() if last.finished_at else "",
                }
            containers.append(container)
        conditions = [
            {"type": c.type, "status": c.status, "reason": c.reason or ""} for c in (pod.status.conditions or [])
        ]
        return {
            "name": name,
            "namespace": namespace,
            "phase": pod.status.phase,
            "node_name": pod.spec.node_name or "unassigned",
            "containers": containers,
            "conditions": conditions,
            "findings": resource_findings(pod, name, namespace),
            "persistent_volume_claims": [
                volume.persistent_volume_claim.claim_name
                for volume in pod.spec.volumes or []
                if volume.persistent_volume_claim
            ],
        }
    except ApiException as e:
        return {"error": f"Pod '{name}' not found: {e.reason}"}


def tool_get_pod_logs(name: str, namespace: str = "default", tail_lines: int = 50, previous: bool = False) -> str:
    """Fetch recent container logs from a pod (or its previous, crashed instance)."""
    if not is_k8s_available():
        return "(Cluster not connected)"
    try:
        v1 = get_k8s_client()
        logs = v1.read_namespaced_pod_log(
            name=name,
            namespace=namespace,
            tail_lines=tail_lines,
            previous=previous,
        )
        return logs.strip() if logs else "(No logs produced)"
    except ApiException as e:
        return f"(Could not read logs for {name}: {e.reason})"


def tool_get_pod_events(name: str, namespace: str = "default") -> list[dict]:
    """Fetch warning and normal events involving this pod."""
    if not is_k8s_available():
        return []
    try:
        v1 = get_k8s_client()
        events = v1.list_namespaced_event(
            namespace=namespace,
            field_selector=f"involvedObject.name={name}",
        )
        result = []
        for ev in events.items:
            result.append(
                {
                    "type": ev.type,
                    "reason": ev.reason,
                    "message": ev.message,
                    "count": ev.count or 1,
                    "last_timestamp": ev.last_timestamp.isoformat() if ev.last_timestamp else "",
                }
            )
        return result
    except ApiException:
        return []


def tool_get_deployment_status(name: str, namespace: str = "default") -> dict:
    """Fetch deployment replica health and rollout conditions."""
    if not is_k8s_available():
        return {"error": "Cluster not connected"}
    try:
        apps = get_apps_client()
        dep = apps.read_namespaced_deployment(name=name, namespace=namespace)
        conditions = [
            {"type": c.type, "status": c.status, "message": c.message or ""} for c in (dep.status.conditions or [])
        ]
        return {
            "name": name,
            "namespace": namespace,
            "desired_replicas": dep.spec.replicas or 0,
            "ready_replicas": dep.status.ready_replicas or 0,
            "available_replicas": dep.status.available_replicas or 0,
            "updated_replicas": dep.status.updated_replicas or 0,
            "conditions": conditions,
        }
    except ApiException as e:
        return {"error": f"Deployment '{name}' not found: {e.reason}"}


def tool_get_deployment_pods(name: str, namespace: str = "default", limit: int = 5) -> dict:
    """List pods owned by a deployment's ReplicaSets, unhealthy ones first."""
    if not is_k8s_available():
        return {"error": "Cluster not connected"}
    try:
        apps = get_apps_client()
        dep = apps.read_namespaced_deployment(name=name, namespace=namespace)
        labels = (dep.spec.selector.match_labels or {}) if dep.spec.selector else {}
        selector = ",".join(f"{k}={v}" for k, v in labels.items())
        replica_sets = apps.list_namespaced_replica_set(namespace=namespace, label_selector=selector).items
        owned_uids = {
            rs.metadata.uid
            for rs in replica_sets
            if any(owner.uid == dep.metadata.uid and owner.controller for owner in rs.metadata.owner_references or [])
        }
        pods = get_k8s_client().list_namespaced_pod(namespace=namespace, label_selector=selector).items
        pods = [
            pod
            for pod in pods
            if any(owner.uid in owned_uids and owner.controller for owner in pod.metadata.owner_references or [])
        ]

        def health(pod) -> tuple[int, int]:
            statuses = pod.status.container_statuses or []
            ready = all(cs.ready for cs in statuses) if statuses else False
            restarts = sum(cs.restart_count for cs in statuses)
            return (1 if ready else 0, -restarts)

        return {"pods": [p.metadata.name for p in sorted(pods, key=health)[:limit]]}
    except ApiException as e:
        return {"error": f"Could not list pods for deployment '{name}': {e.reason}"}


def tool_get_pvc_status(name: str, namespace: str = "default") -> dict:
    """Fetch a claim's binding state and warning events."""
    if not is_k8s_available():
        return {"error": "Cluster not connected"}
    try:
        v1 = get_k8s_client()
        claim = v1.read_namespaced_persistent_volume_claim(name=name, namespace=namespace)
        events = v1.list_namespaced_event(
            namespace=namespace, field_selector=f"involvedObject.uid={claim.metadata.uid},type=Warning"
        )
        return {
            "name": name,
            "phase": claim.status.phase,
            "storage_class": claim.spec.storage_class_name,
            "volume_name": claim.spec.volume_name,
            "warning_events": [{"reason": e.reason, "message": e.message} for e in events.items],
            "findings": storage_findings(claim, events.items, namespace),
        }
    except ApiException as e:
        return {"error": f"Could not inspect persistent volume claim '{name}': {e.reason}"}


def tool_get_service_status(name: str, namespace: str = "default") -> dict:
    """Fetch a service selector, its endpoints, and namespace pod labels."""
    if not is_k8s_available():
        return {"error": "Cluster not connected"}
    try:
        v1 = get_k8s_client()
        service = v1.read_namespaced_service(name=name, namespace=namespace)
        endpoints = v1.read_namespaced_endpoints(name=name, namespace=namespace)
        pods = v1.list_namespaced_pod(namespace=namespace, limit=100)
        return {
            "name": name,
            "selector": service.spec.selector or {},
            "ready_endpoints": [address.ip for subset in endpoints.subsets or [] for address in subset.addresses or []],
            "pods": [{"name": p.metadata.name, "labels": p.metadata.labels or {}} for p in pods.items],
            "pods_truncated": bool(pods.metadata._continue),
        }
    except ApiException as e:
        return {"error": f"Could not inspect service '{name}': {e.reason}"}


def tool_get_cluster_metrics() -> dict:
    """Fetch live CPU and Memory pressure from metrics.k8s.io."""
    if not is_k8s_available():
        return {"metrics_available": False}
    try:
        custom_api = get_custom_objects_client()
        node_metrics = custom_api.list_cluster_custom_object(group="metrics.k8s.io", version="v1beta1", plural="nodes")
        nodes = []
        for n in node_metrics.get("items", []):
            usage = n.get("usage", {})
            nodes.append(
                {
                    "node": n.get("metadata", {}).get("name"),
                    "cpu": usage.get("cpu"),
                    "memory": usage.get("memory"),
                }
            )
        return {"metrics_available": True, "nodes": nodes}
    except Exception:
        return {"metrics_available": False}


# ── Autonomous ReAct Investigation Loop ─────────────────────────────────────

_NAME = r"([a-z0-9](?:[a-z0-9.-]*[a-z0-9])?)"
# Words that follow "pod"/"deployment" in natural phrasing but are never names.
_NOT_A_NAME = {
    "a", "an", "and", "are", "called", "for", "from", "has", "in", "is", "it", "its", "keeps",
    "my", "named", "not", "of", "on", "that", "the", "this", "to", "was", "which", "with",
}  # fmt: skip
_MAX_PODS = 2
_MAX_DEPLOYMENTS = 2


def _unique_names(candidates: list[str]) -> list[str]:
    seen: list[str] = []
    for name in candidates:
        name = name.lower()
        if name not in _NOT_A_NAME and name not in seen:
            seen.append(name)
    return seen


def parse_targets(user_query: str) -> tuple[str, list[str], list[str]]:
    """Extract (namespace, pod names, deployment names) mentioned in a query.

    Understands "pod foo", "Pod/foo" (incident prompts), "deployment foo",
    "deployments/foo" and "the foo deployment".
    """
    ns_match = re.search(r"namespace\s+['\"]?([a-zA-Z0-9_-]+)['\"]?", user_query, re.IGNORECASE)
    namespace = ns_match.group(1) if ns_match else "default"

    pods = _unique_names(re.findall(rf"\b(?:pod|container)(?:\s+|/){_NAME}", user_query, re.IGNORECASE))
    deployments = _unique_names(
        re.findall(rf"\b(?:deployment|statefulset)s?(?:\s+|/){_NAME}", user_query, re.IGNORECASE)
        + re.findall(
            rf"\b(?:the|my|our|your|this|that)\s+{_NAME}\s+(?:deployment|statefulset)\b", user_query, re.IGNORECASE
        )
    )

    # If user asks about diagnose or troubleshoot without explicit prefix, scan tokens
    if not pods and not deployments:
        known_system = ["coredns", "storage-provisioner", "kube-proxy", "nginx", "etcd"]
        for token in user_query.split():
            token = token.strip(",.:'\"")
            if re.fullmatch(_NAME, token, re.IGNORECASE) and any(k in token.lower() for k in known_system):
                pods.append(token)
                break

    return namespace, pods, deployments


async def _inspect_pod(
    pod_name: str, namespace: str, evidence_parts: list[str], cpu_scheduling_pods: list[str], oom_pods: list[str]
) -> AsyncGenerator[dict, None]:
    """Status, events and logs for one pod; appends findings to evidence_parts."""
    yield {"type": "tool_call", "tool": "get_pod_status", "args": {"name": pod_name, "namespace": namespace}}
    status_data = await asyncio.to_thread(tool_get_pod_status, pod_name, namespace)
    restarted = False
    if "error" not in status_data:
        phase = status_data.get("phase", "Unknown")
        containers = status_data.get("containers", [])
        restarted = any(c.get("restart_count", 0) > 0 for c in containers)
        yield {
            "type": "tool_result",
            "tool": "get_pod_status",
            "summary": f"Pod '{pod_name}' is {phase} ({len(containers)} containers).",
        }
        evidence_parts.append(f"Pod Status ({pod_name}):\n{json.dumps(status_data, indent=2)}")
        if any(finding.get("kind") == "insufficient_cpu" for finding in status_data.get("findings", [])):
            cpu_scheduling_pods.append(pod_name)
        if any(finding.get("kind") == "oom_killed" for finding in status_data.get("findings", [])):
            oom_pods.append(pod_name)
        for claim in status_data.get("persistent_volume_claims", []):
            yield {"type": "tool_call", "tool": "get_pvc_status", "args": {"name": claim, "namespace": namespace}}
            claim_data = await asyncio.to_thread(tool_get_pvc_status, claim, namespace)
            if "error" in claim_data:
                yield {"type": "tool_result", "tool": "get_pvc_status", "summary": claim_data["error"]}
            else:
                yield {
                    "type": "tool_result",
                    "tool": "get_pvc_status",
                    "summary": f"Persistent volume claim '{claim}' is {claim_data['phase']}.",
                }
                evidence_parts.append(f"Persistent Volume Claim ({claim}):\n{json.dumps(claim_data, indent=2)}")
    else:
        yield {
            "type": "tool_result",
            "tool": "get_pod_status",
            "summary": f"Could not inspect pod: {status_data['error']}",
        }

    yield {"type": "tool_call", "tool": "get_pod_events", "args": {"name": pod_name, "namespace": namespace}}
    events = await asyncio.to_thread(tool_get_pod_events, pod_name, namespace)
    warn_events = [e for e in events if e.get("type") == "Warning"]
    yield {
        "type": "tool_result",
        "tool": "get_pod_events",
        "summary": f"Found {len(events)} events ({len(warn_events)} warnings).",
    }
    if events:
        # Warnings carry the diagnosis; don't let routine Normal events crowd them out.
        ranked = warn_events + [e for e in events if e.get("type") != "Warning"]
        ev_summary = "\n".join(f"[{e['type']}] {e['reason']}: {e['message']}" for e in ranked[:8])
        evidence_parts.append(f"Pod Events ({pod_name}):\n{ev_summary}")

    yield {
        "type": "tool_call",
        "tool": "get_pod_logs",
        "args": {"name": pod_name, "namespace": namespace, "tail_lines": 30},
    }
    logs = await asyncio.to_thread(tool_get_pod_logs, pod_name, namespace, tail_lines=30)
    label = "Recent Logs"
    if restarted and (not logs or logs.startswith("(")):
        # A crash-looping container has no current output; its last run explains the crash.
        yield {
            "type": "tool_call",
            "tool": "get_pod_logs",
            "args": {"name": pod_name, "namespace": namespace, "tail_lines": 30, "previous": True},
        }
        logs = await asyncio.to_thread(tool_get_pod_logs, pod_name, namespace, tail_lines=30, previous=True)
        label = "Logs from previous (crashed) container"
    has_logs = logs and not logs.startswith("(")
    yield {
        "type": "tool_result",
        "tool": "get_pod_logs",
        "summary": f"Retrieved {len(logs.splitlines()) if has_logs else 0} log lines from '{pod_name}'.",
    }
    if has_logs:
        evidence_parts.append(f"{label} ({pod_name}):\n{logs[-1500:]}")


async def investigate_target(
    user_query: str,
) -> AsyncGenerator[dict, None]:
    """Detects target resources mentioned in the user query and runs inspection tools.
    Yields intermediate ReAct steps ('thought', 'tool_call', 'tool_result').
    Returns an assembled evidence block.
    """
    namespace, pod_matches, dep_matches = parse_targets(user_query)
    dep_matches = dep_matches[:_MAX_DEPLOYMENTS]
    service_matches = _unique_names(re.findall(rf"\bservices?(?:\s+|/){_NAME}", user_query, re.IGNORECASE))[:2]

    evidence_parts: list[str] = []

    if pod_matches or dep_matches or service_matches:
        targets_str = ", ".join(pod_matches + dep_matches + service_matches)
        yield {
            "type": "thought",
            "content": f"Investigating target resource(s) '{targets_str}' in namespace '{namespace}'...",
        }
    else:
        yield {
            "type": "thought",
            "content": f"Analyzing cluster state and metrics in namespace '{namespace}'...",
        }

    pods_to_inspect = list(pod_matches[:_MAX_PODS])
    cpu_scheduling_pods: list[str] = []
    oom_pods: list[str] = []
    services: dict[str, dict] = {}

    for service_name in service_matches:
        yield {
            "type": "tool_call",
            "tool": "get_service_status",
            "args": {"name": service_name, "namespace": namespace},
        }
        service_data = await asyncio.to_thread(tool_get_service_status, service_name, namespace)
        if "error" in service_data:
            yield {"type": "tool_result", "tool": "get_service_status", "summary": service_data["error"]}
        else:
            yield {
                "type": "tool_result",
                "tool": "get_service_status",
                "summary": f"Service '{service_name}' has {len(service_data['ready_endpoints'])} ready endpoints.",
            }
            services[service_name] = service_data

    for dep_name in dep_matches:
        yield {
            "type": "tool_call",
            "tool": "get_deployment_status",
            "args": {"name": dep_name, "namespace": namespace},
        }
        dep_data = await asyncio.to_thread(tool_get_deployment_status, dep_name, namespace)
        if "error" in dep_data:
            yield {"type": "tool_result", "tool": "get_deployment_status", "summary": dep_data["error"]}
            continue
        desired = dep_data.get("desired_replicas", 0)
        ready = dep_data.get("ready_replicas", 0)
        yield {
            "type": "tool_result",
            "tool": "get_deployment_status",
            "summary": f"Deployment '{dep_name}': {ready}/{desired} ready replicas.",
        }
        evidence_parts.append(f"Deployment Status ({dep_name}):\n{json.dumps(dep_data, indent=2)}")

        # Replica counts say *that* it is broken; the pods say *why*.
        yield {
            "type": "tool_call",
            "tool": "get_deployment_pods",
            "args": {"name": dep_name, "namespace": namespace},
        }
        pod_result = await asyncio.to_thread(tool_get_deployment_pods, dep_name, namespace)
        if "error" in pod_result:
            yield {"type": "tool_result", "tool": "get_deployment_pods", "summary": pod_result["error"]}
            continue
        owned = pod_result["pods"]
        yield {
            "type": "tool_result",
            "tool": "get_deployment_pods",
            "summary": f"Deployment '{dep_name}' owns {len(owned)} pod(s).",
        }
        for pod_name in owned:
            if len(pods_to_inspect) >= _MAX_PODS:
                break
            if pod_name not in pods_to_inspect:
                pods_to_inspect.append(pod_name)

    # Compare only explicit or deployment-owned targets, never arbitrary namespace neighbors.
    selector_comparisons: list[SelectorComparison] = []
    for service_name, service_data in services.items():
        service_data["findings"] = [
            finding
            for pod in service_data.get("pods", [])
            if pod["name"] in pods_to_inspect
            for finding in selector_findings(
                service_name, service_data["selector"], pod["name"], pod["labels"], namespace
            )
        ]
        selector_comparisons.extend(finding["selector_comparison"] for finding in service_data["findings"])
        evidence_parts.append(f"Service Status ({service_name}):\n{json.dumps(service_data, indent=2)}")

    for pod_name in pods_to_inspect:
        async for step in _inspect_pod(pod_name, namespace, evidence_parts, cpu_scheduling_pods, oom_pods):
            yield step

    yield {
        "type": "thought",
        "content": "Synthesizing evidence and generating SRE technical diagnosis...",
    }

    evidence_text = (
        f"Target namespace: {namespace} (use -n {namespace} in any kubectl command)\n\n" + "\n\n".join(evidence_parts)
        if evidence_parts
        else "No specific pod or deployment targets identified."
    )
    yield {
        "type": "evidence_assembled",
        "evidence": evidence_text,
        "selector_comparisons": selector_comparisons,
        "cpu_scheduling_pods": cpu_scheduling_pods,
        "oom_pods": oom_pods,
    }


# ── Prompt Assembly ─────────────────────────────────────────────────────────


PodIdentities = dict[tuple[str, str], dict[str, str]]


def get_cluster_context(user_query: str, observed: PodIdentities | None = None) -> str:
    """Gather current cluster state for AI context, supporting target namespace."""
    user_msg = user_query
    try:
        v1 = get_k8s_client()
        ns_match = re.search(r"namespace\s+['\"]?([a-zA-Z0-9_-]+)['\"]?", user_msg, re.IGNORECASE)
        target_ns = ns_match.group(1) if ns_match else "default"

        # List pods in target namespace
        pods = v1.list_namespaced_pod(namespace=target_ns)
        listed = list(pods.items)
        pod_list = []
        for i, pod in enumerate(pods.items, 1):
            restarts = sum(cs.restart_count for cs in (pod.status.container_statuses or []))
            pod_list.append(f"  {i}. {pod.metadata.name} (phase={pod.status.phase}, restarts={restarts})")

        context = f"Pods in '{target_ns}' namespace:\n"
        context += "\n".join(pod_list) if pod_list else "  (none)"

        if target_ns != "default":
            try:
                def_pods = v1.list_namespaced_pod(namespace="default")
                def_list = [f"  - {p.metadata.name} ({p.status.phase})" for p in def_pods.items]
                context += "\n\nPods in 'default' namespace:\n" + "\n".join(def_list)
                listed.extend(def_pods.items)
            except Exception:
                pass

        # Keep identities from the same reads as the prompt, without sending them to the model.
        if observed is not None:
            cluster_id = cluster_identity(v1)
            for pod in listed:
                meta = pod.metadata
                if meta.uid and not meta.deletion_timestamp:
                    observed[meta.namespace, meta.name] = {"pod_uid": meta.uid, "cluster_id": cluster_id}
        return context
    except Exception as e:
        return f"(Could not fetch cluster state: {e})"


def build_stream_prompt(user_query: str, evidence_text: str, cluster_context: str, history_context: str = "") -> str:
    """Build the diagnosis prompt used by the streaming SRE agent."""
    system_prompt = f"""You are K8Pilot, an expert AI Kubernetes site reliability engineer (SRE) and operations assistant.

YOUR CAPABILITIES:
1. DIAGNOSTICS & TROUBLESHOOTING:
   When diagnosing an issue or responding to an operational request:
   - Provide a structured technical diagnostic report in clean markdown.
   - Breakdown:
     * **Health Summary**: Assess if the issue is benign/informational, warning, or critical.
     * **Log & Error Analysis**: Explain what the logs, events, or exit codes indicate.
     * **Root Cause**: Specific underlying technical cause.
     * **Recommended Fix / Next Steps**: Concrete steps for the operator.
   - Do NOT output an action block when providing a diagnosis unless a specific operational action is genuinely required to fix the issue.

2. CLUSTER ACTIONS:
   When the user explicitly asks to perform an action on the cluster (or when an operational fix is necessary):
   Respond with a JSON action block wrapped in ```action ... ``` code tags:
   - {{"action": "delete_pod", "name": "<pod-name>", "namespace": "<ns>"}}
   - {{"action": "delete_namespace", "name": "<namespace>"}} — Only if explicitly requested. Never supply confirmation.
   - {{"action": "scale", "deployment": "<name>", "namespace": "<ns>", "replicas": <n>}}
   - {{"action": "restart", "deployment": "<name>", "namespace": "<ns>"}}
   - {{"action": "create", "manifest": "<yaml-string>", "namespace": "<ns>"}}

CRITICAL RULES:
- Base your analysis on the live investigation evidence gathered below.
- Evidence "findings" are derived from Kubernetes fields. Respect each finding's caveat: do not present what
  it says is unproven as fact; call a cause likely when the evidence suggests but does not prove it.
- OOMKilled alone does not establish that a container exceeded its memory limit: node or other memory
  pressure can also cause it. Do not claim a limit was exceeded as fact in any section unless independently
  established by evidence. Current limits and kubectl top do not establish past usage or past limits.
- For checks the operator can run, prefer the kubectl commands in a finding's "verify" list. Use only kubectl
  flags you know exist, and pass -n <namespace> for namespaced resources. kubectl top shows current usage only;
  it cannot show past or peak usage, or schedulable capacity.
- NEVER output fake or placeholder action blocks in conversational prose.
- For missing configuration, identify the missing setting without inventing its value. Scaling or deleting
  pods does not supply a missing setting. Do not offer unrelated or optional actions as action blocks.
- If no action is needed (e.g. benign deprecation warnings), recommend no action.

AUTONOMOUS SRE INVESTIGATION EVIDENCE:
{evidence_text}

CURRENT CLUSTER STATE:
{cluster_context}
"""

    return f"""{system_prompt}

{history_context}User: {user_query}"""


# ── Token Streaming Helpers ─────────────────────────────────────────────────


async def stream_ollama_tokens(prompt: str, model: str) -> AsyncGenerator[str, None]:
    """Stream token chunks directly from Ollama."""
    async with httpx.AsyncClient(timeout=180.0) as client:
        async with client.stream(
            "POST",
            f"{settings.ollama_url}/api/generate",
            json={"model": model, "prompt": prompt, "stream": True},
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if not line:
                    continue
                chunk = json.loads(line)
                if "error" in chunk:
                    raise RuntimeError("Ollama reported a generation error")
                text = chunk.get("response", "")
                if text:
                    yield text
                if chunk.get("done") is True:
                    if chunk.get("done_reason") not in (None, "stop"):
                        raise RuntimeError("Ollama stopped before completing the response")
                    return
            raise RuntimeError("Ollama stream ended without a completion marker")


async def stream_gemini_tokens(prompt: str, model: str, api_key: str) -> AsyncGenerator[str, None]:
    """Stream token chunks directly from Google Gemini API."""
    async with httpx.AsyncClient(timeout=60.0) as client:
        async with client.stream(
            "POST",
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?key={api_key}&alt=sse",
            json={"contents": [{"parts": [{"text": prompt}]}]},
            headers={"Content-Type": "application/json"},
        ) as response:
            response.raise_for_status()
            async for line in response.aiter_lines():
                if line.startswith("data:"):
                    data_str = line[5:].strip()
                    if not data_str:
                        continue
                    data = json.loads(data_str)
                    if "error" in data:
                        raise RuntimeError("Gemini reported a generation error")
                    candidates = data.get("candidates", [])
                    if not candidates:
                        continue
                    candidate = candidates[0]
                    for part in candidate.get("content", {}).get("parts", []):
                        text = part.get("text", "")
                        if text:
                            yield text
                    if reason := candidate.get("finishReason"):
                        if reason != "STOP":
                            raise RuntimeError("Gemini stopped before completing the response")
                        return
            raise RuntimeError("Gemini stream ended without a completion marker")
