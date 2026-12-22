"""Read-only findings derived from Kubernetes fields, independent of model output."""

import re
import shlex
from typing import Literal, NotRequired, TypedDict

from kubernetes.client import (
    CoreV1Event,
    V1Container,
    V1ContainerStateTerminated,
    V1ContainerStatus,
    V1PersistentVolumeClaim,
    V1Pod,
)
from kubernetes.utils.quantity import parse_quantity


class SelectorComparison(TypedDict):
    service: str
    pod: str
    key: str
    service_value: str
    pod_value: str | None


class Finding(TypedDict):
    source: str
    observation: str
    caveat: NotRequired[str]
    verify: NotRequired[list[str]]
    selector_comparison: NotRequired[SelectorComparison]
    kind: NotRequired[Literal["insufficient_cpu"]]


def _kubectl(*args: str) -> str:
    """A read-only kubectl command that is safe to paste into a POSIX shell."""
    return shlex.join(["kubectl", *args])


def selector_findings(
    service: str, selector: dict[str, str], pod: str, labels: dict[str, str], namespace: str
) -> list[Finding]:
    findings: list[Finding] = []
    verify = [
        _kubectl("get", "pods", "-n", namespace, "-l", ",".join(f"{k}={v}" for k, v in selector.items())),
        _kubectl("get", "pod", pod, "-n", namespace, "--show-labels"),
    ]
    for key, expected in selector.items():
        if labels.get(key) == expected:
            continue
        actual = f"has {key}={labels[key]}" if key in labels else f"lacks label {key}"
        findings.append(
            {
                "source": "Service.spec.selector and Pod.metadata.labels",
                "observation": f"Service/{service} requires {key}={expected}; Pod/{pod} {actual}.",
                "verify": verify,
                "selector_comparison": {
                    "service": service,
                    "pod": pod,
                    "key": key,
                    "service_value": expected,
                    "pod_value": labels.get(key),
                },
            }
        )
    return findings


def _oom_termination(status: V1ContainerStatus) -> tuple[str, V1ContainerStateTerminated] | None:
    for field, state in (("state", status.state), ("lastState", status.last_state)):
        if state and state.terminated and state.terminated.reason == "OOMKilled":
            return field, state.terminated
    return None


def _runtime(terminated: V1ContainerStateTerminated) -> str | None:
    if not (terminated.started_at and terminated.finished_at):
        return None
    seconds = int((terminated.finished_at - terminated.started_at).total_seconds())
    if seconds < 0:
        return None
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h"


def _oom_finding(
    status: V1ContainerStatus, container: V1Container, group: str, statuses_field: str, pod: str, namespace: str
) -> Finding | None:
    found = _oom_termination(status)
    if not found:
        return None
    field, terminated = found
    resources = container.resources
    limit = ((resources.limits if resources else None) or {}).get("memory")
    request = ((resources.requests if resources else None) or {}).get("memory")
    runtime = _runtime(terminated)
    if limit:
        caveat = (
            "OOMKilled means the kernel OOM killer stopped a process in this container. A container that "
            "reaches its memory limit and cannot reclaim memory is OOM-killed, but node memory exhaustion "
            "reports the same reason."
        )
    else:
        caveat = (
            "OOMKilled means the kernel OOM killer stopped a process in this container. No container memory "
            "limit is set, so the kill was triggered by memory pressure at the Pod or node level."
        )
    logs = ["logs", pod, "-n", namespace, "-c", status.name]
    return {
        "source": (
            f"status.{statuses_field}.{field}.terminated (reason, exitCode, startedAt, finishedAt) "
            f"and spec.{group}.resources.memory"
        ),
        "observation": (
            f"Container {status.name}: {'previous' if field == 'lastState' else 'current'} termination "
            f"OOMKilled (exit code {terminated.exit_code}"
            f"{f', after running {runtime}' if runtime else ''}); current memory limit "
            f"{limit or 'not set'}, request {request or 'not set'}."
        ),
        "caveat": (
            f"{caveat} Kubernetes does not record peak memory usage; kubectl top shows only current usage, "
            "not usage at the time of the kill."
        ),
        "verify": [
            _kubectl("describe", "pod", pod, "-n", namespace),
            _kubectl(*logs, "--previous") if field == "lastState" else _kubectl(*logs),
        ],
    }


def _waiting_findings(
    status: V1ContainerStatus, image: str, group: str, statuses_field: str, pod: str, namespace: str
) -> list[Finding]:
    waiting = status.state.waiting if status.state else None
    if not waiting:
        return []
    message = waiting.message or ""
    source = f"status.{statuses_field}.state.waiting.reason and status.{statuses_field}.state.waiting.message"
    if waiting.reason == "CreateContainerConfigError":
        missing = re.fullmatch(r'configmap "([^"]+)" not found', message.strip(), re.IGNORECASE)
        if missing:
            return [
                {
                    "source": source,
                    "observation": f'Container {status.name}: kubelet reports ConfigMap "{missing.group(1)}" not found.',
                    "caveat": "This is the kubelet's current waiting message, not a separate ConfigMap existence check.",
                    "verify": [_kubectl("get", "configmap", missing.group(1), "-n", namespace)],
                }
            ]
    if waiting.reason not in {"ErrImagePull", "ImagePullBackOff"}:
        return []
    lower = message.lower()
    categories = {
        "registry authentication rejected": ("unauthorized", "authentication required", "status: 401"),
        "registry access denied": ("access denied", "denied:", "status: 403", "forbidden"),
        "network or registry connection failure": (
            "connection refused",
            "connection timed out",
            "i/o timeout",
            "no such host",
        ),
        "image manifest or image reference not found": ("manifest unknown", "manifest not found"),
    }
    matches = [category for category, markers in categories.items() if any(marker in lower for marker in markers)]
    if re.search(r"failed to resolve reference .*: not found", lower) and (
        "image manifest or image reference not found" not in matches
    ):
        matches.append("image manifest or image reference not found")
    category = matches[0] if len(matches) == 1 else "specific cause not established"
    return [
        {
            "source": f"{source} and spec.{group}.image",
            "observation": f"Container {status.name} image {image}: {waiting.reason}; {category}.",
            "caveat": (
                "The waiting message may be generic; a missing reference does not prove a missing tag "
                "or rule out registry access restrictions."
            ),
            "verify": [_kubectl("describe", "pod", pod, "-n", namespace)],
        }
    ]


def storage_findings(claim: V1PersistentVolumeClaim, events: list[CoreV1Event], namespace: str) -> list[Finding]:
    name = claim.spec.storage_class_name
    if claim.status.phase != "Pending" or not name:
        return []
    pattern = re.compile(rf'storageclass(?:\.storage\.k8s\.io)? "{re.escape(name)}" not found', re.IGNORECASE)
    if any(event.reason == "ProvisioningFailed" and pattern.search(event.message or "") for event in events):
        return [
            {
                "source": "PVC.status.phase, PVC.spec.storageClassName and PVC Warning event.reason/message",
                "observation": f'PVC {claim.metadata.name} is Pending; a provisioning warning reports StorageClass "{name}" not found.',
                "caveat": "Events are historical; this does not separately verify whether the StorageClass exists now.",
                "verify": [
                    _kubectl("get", "storageclass"),
                    _kubectl("describe", "pvc", claim.metadata.name, "-n", namespace),
                ],
            }
        ]
    return []


def resource_findings(pod: V1Pod, name: str, namespace: str) -> list[Finding]:
    findings: list[Finding] = []
    for group, statuses_field, containers, statuses in (
        ("containers", "containerStatuses", pod.spec.containers, pod.status.container_statuses),
        ("initContainers", "initContainerStatuses", pod.spec.init_containers, pod.status.init_container_statuses),
    ):
        specs = {c.name: c for c in containers or []}
        for status in statuses or []:
            spec = specs.get(status.name)
            if not spec:
                continue
            findings.extend(_waiting_findings(status, spec.image or "", group, statuses_field, name, namespace))
            oom = _oom_finding(status, spec, group, statuses_field, name, namespace)
            if oom:
                findings.append(oom)

    if any(
        condition.type == "PodScheduled"
        and condition.status == "False"
        and condition.reason == "Unschedulable"
        and "insufficient cpu" in (condition.message or "").lower()
        for condition in pod.status.conditions or []
    ):
        requests = []
        for container in [*pod.spec.containers, *(pod.spec.init_containers or [])]:
            if container.resources and "cpu" in (container.resources.requests or {}):
                cpu = container.resources.requests["cpu"]
                requests.append(f"{container.name}={cpu} ({parse_quantity(cpu):f} cores)")
        findings.append(
            {
                "kind": "insufficient_cpu",
                "source": (
                    "status.conditions[PodScheduled].message, spec.containers.resources.requests.cpu "
                    "and spec.initContainers.resources.requests.cpu"
                ),
                "observation": (
                    "Scheduler reports Insufficient cpu. Per-container CPU requests (including init): "
                    f"{', '.join(requests) or 'none specified'}."
                ),
                "caveat": (
                    "Compare effective Pod requests with node allocatable CPU minus existing requests "
                    "(Allocatable and Allocated resources in kubectl describe nodes), not live CPU usage. "
                    "Remaining capacity was not measured."
                ),
                "verify": [_kubectl("describe", "nodes")],
            }
        )
    return findings
