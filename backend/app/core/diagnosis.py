"""Read-only findings derived from Kubernetes fields, independent of model output."""

import re
from typing import Literal, NotRequired, TypedDict

from kubernetes.client import CoreV1Event, V1ContainerStatus, V1PersistentVolumeClaim, V1Pod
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
    selector_comparison: NotRequired[SelectorComparison]
    kind: NotRequired[Literal["insufficient_cpu"]]


def selector_findings(service: str, selector: dict[str, str], pod: str, labels: dict[str, str]) -> list[Finding]:
    findings: list[Finding] = []
    for key, expected in selector.items():
        if labels.get(key) == expected:
            continue
        actual = f"has {key}={labels[key]}" if key in labels else f"lacks label {key}"
        findings.append(
            {
                "source": "Service.spec.selector and Pod.metadata.labels",
                "observation": f"Service/{service} requires {key}={expected}; Pod/{pod} {actual}.",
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


def _oom_field(status: V1ContainerStatus) -> str | None:
    for field, state in (("state", status.state), ("lastState", status.last_state)):
        if state and state.terminated and state.terminated.reason == "OOMKilled":
            return field
    return None


def _waiting_findings(status: V1ContainerStatus, image: str, group: str, statuses_field: str) -> list[Finding]:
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
        }
    ]


def storage_findings(claim: V1PersistentVolumeClaim, events: list[CoreV1Event]) -> list[Finding]:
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
            }
        ]
    return []


def resource_findings(pod: V1Pod) -> list[Finding]:
    findings: list[Finding] = []
    for group, statuses_field, containers, statuses in (
        ("containers", "containerStatuses", pod.spec.containers, pod.status.container_statuses),
        ("initContainers", "initContainerStatuses", pod.spec.init_containers, pod.status.init_container_statuses),
    ):
        specs = {c.name: c for c in containers or []}
        for status in statuses or []:
            if status.name in specs:
                findings.extend(_waiting_findings(status, specs[status.name].image or "", group, statuses_field))
            field = _oom_field(status)
            if not field or status.name not in specs:
                continue
            resources = specs[status.name].resources
            limits = (resources.limits or {}) if resources else {}
            findings.append(
                {
                    "source": f"status.{statuses_field}.{field}.terminated.reason and spec.{group}.resources.limits.memory",
                    "observation": (
                        f"Container {status.name}: {'previous' if field == 'lastState' else 'current'} "
                        f"termination OOMKilled; current container memory limit: {limits.get('memory', 'not set')}."
                    ),
                    "caveat": "This does not prove the container exceeded that limit or establish peak usage.",
                }
            )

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
                    "Compare effective Pod requests with node allocatable CPU minus existing requests, "
                    "not live CPU usage. Remaining capacity was not measured."
                ),
            }
        )
    return findings
