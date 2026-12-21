"""Read-only findings derived from Kubernetes fields, independent of model output."""

from typing import NotRequired, TypedDict

from kubernetes.client import V1ContainerStatus, V1Pod
from kubernetes.utils.quantity import parse_quantity


class Finding(TypedDict):
    source: str
    observation: str
    caveat: NotRequired[str]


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
            }
        )
    return findings


def _oom_field(status: V1ContainerStatus) -> str | None:
    for field, state in (("state", status.state), ("lastState", status.last_state)):
        if state and state.terminated and state.terminated.reason == "OOMKilled":
            return field
    return None


def resource_findings(pod: V1Pod) -> list[Finding]:
    findings: list[Finding] = []
    for group, statuses_field, containers, statuses in (
        ("containers", "containerStatuses", pod.spec.containers, pod.status.container_statuses),
        ("initContainers", "initContainerStatuses", pod.spec.init_containers, pod.status.init_container_statuses),
    ):
        specs = {c.name: c for c in containers or []}
        for status in statuses or []:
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
