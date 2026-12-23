from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from kubernetes import client
from kubernetes.client.exceptions import ApiException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from urllib3.exceptions import HTTPError as Urllib3HTTPError

from app.core.audit import record_audit_log
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.kubernetes import get_k8s_client, is_k8s_available
from app.models.audit import ClusterIncident

logger = logging.getLogger("k8pilot.monitor")

_RESTART_ANNOTATION = "kubectl.kubernetes.io/restartedAt"
_MIN_READY_SECONDS = 30
_AUTO_HEAL_AGENT = "auto_heal_agent"

# In-memory settings for background monitor
monitor_settings = {
    "auto_heal_enabled": False,
    "scan_interval_seconds": 30,
    "is_running": False,
}

_monitor_task: asyncio.Task | None = None


class ClusterScanError(Exception):
    """The cluster could not be scanned."""


class ClusterHealConflict(Exception):
    """The incident cannot be safely matched to a Kubernetes resource."""


def _namespace_review(namespace: str) -> dict[str, Any]:
    if namespace in ("kube-system", "kube-public", "kube-node-lease"):
        return {"recommended_action": "review_namespace", "action_payload": {}}
    return {}


def effective_incident_details(incident: ClusterIncident) -> dict[str, Any] | None:
    """Apply namespace protection to older open incidents even before a rescan."""
    if incident.status == "open" and (review := _namespace_review(incident.namespace)):
        return {**(incident.details or {}), **review}
    return incident.details


def _cluster_identity(v1: client.CoreV1Api) -> str:
    config = v1.api_client.configuration
    ca = Path(config.ssl_ca_cert).read_bytes() if config.ssl_ca_cert else b""
    return hashlib.sha256(config.host.encode() + b"\0" + ca).hexdigest()


async def send_webhook_notification(
    title: str,
    message: str,
    severity: str = "warning",
    namespace: str = "default",
) -> bool:
    """Send an incident or self-healing alert to a configured Slack/Discord/generic webhook."""
    url = settings.incident_webhook_url.get_secret_value()
    if not url:
        return False

    emoji = "🚨" if severity == "critical" else "✅" if severity == "resolved" else "⚠️"
    formatted = f"{emoji} **[K8Pilot | {severity.upper()}]** `{namespace}` — **{title}**\n{message}"
    payload = {
        "text": formatted,  # Slack / Mattermost
        "content": formatted,  # Discord
        "event": {
            "title": title,
            "message": message,
            "severity": severity,
            "namespace": namespace,
        },
    }
    try:
        async with httpx.AsyncClient(timeout=8.0, trust_env=False, follow_redirects=False) as client:
            resp = await client.post(url, json=payload)
            if not resp.is_success:
                logger.warning("Webhook delivery failed with HTTP %s", resp.status_code)
            return resp.is_success
    except httpx.HTTPError as e:
        logger.warning("Webhook delivery failed: %s", type(e).__name__)
        return False


def _deployment_name(replica_set: str) -> str:
    # A rollout changes the <pod-template-hash> suffix of the ReplicaSet name.
    return replica_set.rsplit("-", 1)[0]


def _controller_ref(metadata: client.V1ObjectMeta) -> dict[str, str] | None:
    for ref in metadata.owner_references or []:
        if ref.controller:
            return {"kind": ref.kind, "name": ref.name, "uid": ref.uid}
    return None


def _has_replacement_controller(details: dict[str, Any]) -> bool:
    controller = details.get("controller") or {}
    return bool(
        controller.get("kind") in ("ReplicaSet", "StatefulSet", "DaemonSet", "ReplicationController")
        and controller.get("name")
        and controller.get("uid")
    )


def _automatic_delete_preconditions(
    v1: client.CoreV1Api, namespace: str, details: dict[str, Any]
) -> client.V1Preconditions:
    if not _has_replacement_controller(details) or not details.get("pod_resource_version"):
        raise ClusterHealConflict("Automatic pod deletion requires a verified replacement controller and pod version.")

    controller = details["controller"]
    kind = controller["kind"]
    if kind == "ReplicationController":
        read_owner = v1.read_namespaced_replication_controller
    else:
        apps = client.AppsV1Api(v1.api_client)
        read_owner = {
            "ReplicaSet": apps.read_namespaced_replica_set,
            "StatefulSet": apps.read_namespaced_stateful_set,
            "DaemonSet": apps.read_namespaced_daemon_set,
        }[kind]
    owner = read_owner(name=controller["name"], namespace=namespace, _request_timeout=(3, 10))
    if not owner.metadata or owner.metadata.uid != controller["uid"] or owner.metadata.deletion_timestamp:
        raise ClusterHealConflict("The pod's replacement controller changed or is being deleted.")
    if kind == "DaemonSet":
        desired = owner.status and owner.status.desired_number_scheduled
    else:
        desired = owner.spec and owner.spec.replicas
    if desired is None or desired <= 0:
        raise ClusterHealConflict("The pod's controller is not requesting any replicas.")

    # A pod can lose its owner without changing UID. Reject any change since the scan.
    return client.V1Preconditions(uid=details["pod_uid"], resource_version=details["pod_resource_version"])


def _deployment_owner(apps: client.AppsV1Api, namespace: str, controller: dict[str, str]) -> dict[str, str]:
    replica_set = apps.read_namespaced_replica_set(
        name=controller["name"], namespace=namespace, _request_timeout=(3, 10)
    )
    if replica_set.metadata.uid != controller.get("uid"):
        raise ClusterHealConflict("The incident's ReplicaSet no longer matches.")
    return _controller_ref(replica_set.metadata) or {}


def _remediation_scope(details: dict[str, Any]) -> tuple[str, str]:
    # Pod deletions also need to block retries against the owning workload.
    controller = details.get("controller") or {}
    kind = controller.get("kind") or details.get("resource_kind") or "Pod"
    name = controller.get("name") or details.get("resource_name") or details.get("pod_name") or ""
    if kind == "ReplicaSet":
        return "Deployment", _deployment_name(name)
    return kind, name


def _extract_workload_owner(pod_name: str, controller: dict[str, str] | None) -> dict[str, str]:
    """Find the top-level workload owner for a pod (Deployment, StatefulSet, DaemonSet, Job, or Pod)."""
    if controller and controller["name"]:
        kind = controller["kind"]
        name = controller["name"]
        if kind == "ReplicaSet":
            return {"kind": "Deployment", "name": _deployment_name(name)}
        if kind in ("StatefulSet", "DaemonSet", "Job"):
            return {"kind": kind, "name": name}
    return {"kind": "Pod", "name": pod_name}


def _rollout_ready(
    v1: client.CoreV1Api,
    namespace: str,
    rollout: dict[str, Any],
    pods: list[client.V1Pod],
    original_uid: str,
    ready_before: datetime,
) -> bool:
    # A name match only selects candidates. Verify the real owner chain, including the new ReplicaSet.
    controller = _controller_ref(pods[0].metadata)
    if not controller or not controller.get("uid"):
        return False
    for pod in pods:
        if (
            not pod.metadata.uid
            or pod.metadata.uid == original_uid
            or pod.metadata.deletion_timestamp
            or _controller_ref(pod.metadata) != controller
            or (pod.metadata.annotations or {}).get(_RESTART_ANNOTATION) != rollout["restarted_at"]
            or pod.status.phase != "Running"
            or not any(
                condition.type == "Ready"
                and condition.status == "True"
                and condition.last_transition_time
                and condition.last_transition_time.tzinfo
                and condition.last_transition_time <= ready_before
                for condition in pod.status.conditions or []
            )
        ):
            return False

    apps = client.AppsV1Api(v1.api_client)
    if controller["kind"] == "ReplicaSet":
        controller = _deployment_owner(apps, namespace, controller)
    if any(controller.get(key) != rollout[key] for key in ("kind", "name", "uid")):
        return False

    kind = rollout["kind"]
    read_workload = {
        "Deployment": apps.read_namespaced_deployment,
        "StatefulSet": apps.read_namespaced_stateful_set,
        "DaemonSet": apps.read_namespaced_daemon_set,
    }.get(kind)
    if not read_workload:
        return False
    workload = read_workload(name=rollout["name"], namespace=namespace, _request_timeout=(3, 10))
    status = workload.status
    if (
        not status
        or workload.metadata.deletion_timestamp
        or workload.metadata.uid != rollout["uid"]
        or workload.metadata.generation != rollout["generation"]
        or status.observed_generation != rollout["generation"]
    ):
        return False

    if kind == "DaemonSet":
        return (
            status.number_misscheduled == 0
            and not status.number_unavailable
            and len(pods)
            == status.desired_number_scheduled
            == status.current_number_scheduled
            == status.updated_number_scheduled
            == status.number_ready
            == status.number_available
        )
    if kind == "StatefulSet" and (not status.current_revision or status.current_revision != status.update_revision):
        return False
    if kind == "Deployment" and (workload.spec.paused or status.unavailable_replicas):
        return False
    return (
        len(pods)
        == workload.spec.replicas
        == status.replicas
        == status.updated_replicas
        == status.ready_replicas
        == status.available_replicas
    )


async def _verify_rollouts(
    db: AsyncSession,
    v1: client.CoreV1Api,
    cluster_id: str,
    scan_started: datetime,
    rollout_pods: dict[tuple[str, str, str], list[client.V1Pod]],
) -> list[tuple[ClusterIncident, str]]:
    if not rollout_pods:
        return []
    stmt = select(ClusterIncident).where(
        ClusterIncident.status == "open",
        ClusterIncident.details["cluster_id"].as_string() == cluster_id,
        ClusterIncident.details["remediation_requested_at"].as_string() < scan_started.isoformat(),
        ClusterIncident.details["remediation_rollout"]["uid"].as_string().is_not(None),
    )
    result = await db.execute(stmt)
    ready_before = scan_started - timedelta(seconds=_MIN_READY_SECONDS)
    verified = []
    for incident in result.scalars().all():
        details = incident.details or {}
        rollout = details.get("remediation_rollout")
        if (
            not details.get("pod_uid")
            or not isinstance(rollout, dict)
            or not all(rollout.get(key) for key in ("kind", "name", "uid", "generation", "restarted_at"))
        ):
            logger.warning("Incomplete rollout evidence for incident %s; leaving it open", incident.id)
            continue
        pods = rollout_pods.get((incident.namespace, rollout["kind"], rollout["name"]))
        if not pods:
            continue
        try:
            ready = await asyncio.to_thread(
                _rollout_ready, v1, incident.namespace, rollout, pods, details["pod_uid"], ready_before
            )
        except (ApiException, ClusterHealConflict, Urllib3HTTPError, OSError) as exc:
            logger.warning("Cannot verify rollout for incident %s: %s", incident.id, type(exc).__name__)
            continue
        if not ready:
            continue

        # Lock only after the network reads. A dismissal, retry or competing scan may have won.
        current = await db.scalar(
            stmt.where(
                ClusterIncident.id == incident.id,
                ClusterIncident.details["remediation_requested_at"].as_string() == details["remediation_requested_at"],
            )
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if current is None:
            continue
        note = (
            f"Verified {rollout['kind']}/{rollout['name']} generation {rollout['generation']}: "
            f"all replacement pods Ready for at least {_MIN_READY_SECONDS} seconds."
        )
        current.status = "resolved"
        current.details = {
            **(current.details or {}),
            "healed_at": datetime.now(UTC).isoformat(),
            "resolution_note": note,
        }
        verified.append((current, note))
    return verified


async def scan_cluster_for_anomalies(db: AsyncSession) -> list[dict[str, Any]]:
    """Scan cluster pods and events for critical failures and persist incidents."""
    if not is_k8s_available():
        raise ClusterScanError("No Kubernetes cluster configured.")

    scan_started = datetime.now(UTC)
    anomalies: list[dict[str, Any]] = []
    try:
        v1 = get_k8s_client()
        cluster_id = _cluster_identity(v1)
        response = await asyncio.to_thread(v1.list_pod_for_all_namespaces, _request_timeout=(3, 10))
        pods = response.items
    except Exception as e:
        logger.exception("Failed to list pods for anomaly detection")
        raise ClusterScanError("Could not scan the Kubernetes cluster.") from e

    pod_identities = {}
    rollout_pods: dict[tuple[str, str, str], list[client.V1Pod]] = {}
    for pod in pods:
        ns = pod.metadata.namespace
        pod_name = pod.metadata.name
        controller = _controller_ref(pod.metadata)
        owner = _extract_workload_owner(pod_name, controller)
        pod_identities[ns, pod_name] = {
            "pod_uid": pod.metadata.uid,
            "pod_resource_version": pod.metadata.resource_version,
            "controller": controller,
        }
        if controller:
            scope = _remediation_scope(pod_identities[ns, pod_name])
            rollout_pods.setdefault((ns, *scope), []).append(pod)
        phase = pod.status.phase or "Unknown"

        # Check container statuses
        container_statuses = pod.status.container_statuses or []
        for cs in container_statuses:
            c_name = cs.name
            restarts = cs.restart_count or 0

            # 1. CrashLoopBackOff or Error
            state = cs.state
            if state and state.waiting:
                reason = state.waiting.reason or ""
                message = state.waiting.message or ""
                if reason in ("CrashLoopBackOff", "Error"):
                    anomalies.append(
                        {
                            "title": f"CrashLoopBackOff: {pod_name}",
                            "namespace": ns,
                            "severity": "critical",
                            "resource_kind": owner["kind"],
                            "resource_name": owner["name"],
                            "pod_name": pod_name,
                            "container_name": c_name,
                            "reason": reason,
                            "message": message or f"Container '{c_name}' is in {reason} with {restarts} restarts",
                            "restarts": restarts,
                            "recommended_action": "restart",
                            "action_payload": {
                                "kind": owner["kind"],
                                "name": owner["name"],
                                "pod_name": pod_name,
                                "namespace": ns,
                                "action": "restart",
                            },
                        }
                    )
                elif reason in ("ImagePullBackOff", "ErrImagePull"):
                    anomalies.append(
                        {
                            "title": f"Image Pull Failure: {pod_name}",
                            "namespace": ns,
                            "severity": "warning",
                            "resource_kind": owner["kind"],
                            "resource_name": owner["name"],
                            "pod_name": pod_name,
                            "container_name": c_name,
                            "reason": reason,
                            "message": message or f"Container '{c_name}' failed to pull image",
                            "restarts": restarts,
                            "recommended_action": "review_image",
                            "action_payload": {
                                "kind": owner["kind"],
                                "name": owner["name"],
                                "pod_name": pod_name,
                                "namespace": ns,
                                "action": "restart",
                            },
                        }
                    )

            # 2. Terminated with OOMKilled
            if state and state.terminated:
                term_reason = state.terminated.reason or ""
                exit_code = state.terminated.exit_code
                if term_reason == "OOMKilled" or exit_code == 137:
                    anomalies.append(
                        {
                            "title": f"OOMKilled: {pod_name}",
                            "namespace": ns,
                            "severity": "critical",
                            "resource_kind": owner["kind"],
                            "resource_name": owner["name"],
                            "pod_name": pod_name,
                            "container_name": c_name,
                            "reason": "OOMKilled",
                            "message": f"Container '{c_name}' exceeded memory limits (exit code {exit_code})",
                            "restarts": restarts,
                            "recommended_action": "restart",
                            "action_payload": {
                                "kind": owner["kind"],
                                "name": owner["name"],
                                "pod_name": pod_name,
                                "namespace": ns,
                                "action": "restart",
                            },
                        }
                    )

            # 3. Frequent Restarts (> 3 restarts and not running cleanly)
            if restarts >= 3 and not (
                state and state.waiting and state.waiting.reason in ("CrashLoopBackOff", "Error")
            ):
                if state and not (state.running and cs.ready):
                    anomalies.append(
                        {
                            "title": f"High Restarts ({restarts}): {pod_name}",
                            "namespace": ns,
                            "severity": "warning",
                            "resource_kind": owner["kind"],
                            "resource_name": owner["name"],
                            "pod_name": pod_name,
                            "container_name": c_name,
                            "reason": "HighRestarts",
                            "message": f"Container '{c_name}' has restarted {restarts} times",
                            "restarts": restarts,
                            "recommended_action": "restart",
                            "action_payload": {
                                "kind": owner["kind"],
                                "name": owner["name"],
                                "pod_name": pod_name,
                                "namespace": ns,
                                "action": "restart",
                            },
                        }
                    )

        # 4. Evicted or Failed Pods
        if phase in ("Failed", "Unknown"):
            pod_reason = pod.status.reason or phase
            pod_msg = pod.status.message or f"Pod {pod_name} is in phase {phase}"
            anomalies.append(
                {
                    "title": f"Pod {pod_reason}: {pod_name}",
                    "namespace": ns,
                    "severity": "critical" if pod_reason == "Evicted" else "warning",
                    "resource_kind": "Pod",
                    "resource_name": pod_name,
                    "pod_name": pod_name,
                    "container_name": "",
                    "reason": pod_reason,
                    "message": pod_msg,
                    "restarts": 0,
                    "recommended_action": "delete_pod",
                    "action_payload": {
                        "kind": "Pod",
                        "name": pod_name,
                        "pod_name": pod_name,
                        "namespace": ns,
                        "action": "delete_pod",
                    },
                }
            )

    # Deduplicate and sync to database
    for item in anomalies:
        identity = pod_identities[item["namespace"], item["pod_name"]]
        auto_heal = monitor_settings.get("auto_heal_enabled") and item["recommended_action"] in (
            "restart",
            "delete_pod",
        )
        if auto_heal:
            # Overlapping timer and API scans must see each other's committed requests.
            # A successful heal commits mid-scan, releasing this transaction lock.
            await db.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"k8pilot:scan:{cluster_id}"))))

        review = _namespace_review(item["namespace"])
        # Even image-review incidents can carry a restart payload that falls back to deletion.
        if not review and not _has_replacement_controller(identity):
            review = {"recommended_action": "review_pod", "action_payload": {}}
        if review:
            item.update(review)
            auto_heal = False

        # Deduplicate by pod and reason, but guard automatic actions across the workload.
        stmt = (
            select(ClusterIncident)
            .where(
                ClusterIncident.namespace == item["namespace"],
                ClusterIncident.status == "open",
            )
            .order_by(ClusterIncident.id.desc())
        )
        result = await db.execute(stmt)
        scope = _remediation_scope({**item, **identity})
        # Any current anomaly rules out recovery for this workload.
        rollout_pods.pop((item["namespace"], *scope), None)
        existing = None
        pending = None
        for inc in result.scalars().all():
            inc_details = inc.details or {}
            if inc_details.get("cluster_id") != cluster_id:
                continue
            if inc_details.get("pod_uid") == identity["pod_uid"] and inc_details.get("reason") == item["reason"]:
                existing = inc
                break
            if inc_details.get("remediation_requested_at") and _remediation_scope(inc_details) == scope:
                pending = inc

        if existing:
            # Update last seen details
            current_details = dict(existing.details or {})
            current_details.update(
                {
                    "last_seen": datetime.now(UTC).isoformat(),
                    "restarts": item["restarts"],
                    "message": item["message"],
                    **review,
                }
            )
            existing.details = current_details
        else:
            # Create new incident record
            now = datetime.now(UTC)
            new_incident = ClusterIncident(
                title=item["title"],
                namespace=item["namespace"],
                severity=item["severity"],
                source="AnomalyDetector",
                details={
                    "cluster_id": cluster_id,
                    **identity,
                    "resource_kind": item["resource_kind"],
                    "resource_name": item["resource_name"],
                    "pod_name": item["pod_name"],
                    "container_name": item["container_name"],
                    "reason": item["reason"],
                    "message": item["message"],
                    "restarts": item["restarts"],
                    "recommended_action": item["recommended_action"],
                    "action_payload": item["action_payload"],
                    "detected_at": now.isoformat(),
                    "last_seen": now.isoformat(),
                },
                status="open",
                created_at=now,
            )
            db.add(new_incident)
            await db.flush()

            await send_webhook_notification(
                title=item["title"],
                message=item["message"],
                severity=item["severity"],
                namespace=item["namespace"],
            )

            # Auto-healing execution if configured
            if auto_heal and monitor_settings.get("auto_heal_enabled"):
                if pending:
                    logger.info(
                        "Skipping auto-heal for incident %s: incident %s is awaiting verification",
                        new_incident.id,
                        pending.id,
                    )
                    continue
                try:
                    await execute_self_healing(db, new_incident.id, initiated_by=_AUTO_HEAL_AGENT, v1=v1)
                except Exception as ex:
                    logger.error(f"Auto-heal failed for incident {new_incident.id}: {ex}")

    verified = await _verify_rollouts(db, v1, cluster_id, scan_started, rollout_pods)
    await db.commit()
    for incident, note in verified:
        await send_webhook_notification(
            title=f"Recovery verified: {incident.title}",
            message=note,
            severity="resolved",
            namespace=incident.namespace,
        )
    return anomalies


async def execute_self_healing(
    db: AsyncSession,
    incident_id: int,
    initiated_by: str = "user",
    *,
    v1: client.CoreV1Api | None = None,
) -> dict[str, Any]:
    """Execute automated remediation action for a detected incident."""
    stmt = select(ClusterIncident).where(ClusterIncident.id == incident_id).with_for_update()
    result = await db.execute(stmt)
    incident = result.scalar_one_or_none()

    if not incident:
        raise ValueError(f"Incident with ID {incident_id} not found")

    if incident.status == "resolved":
        return {
            "status": "already_resolved",
            "message": "Incident is already resolved",
            "incident_id": incident_id,
        }
    if incident.status != "open":
        raise ClusterHealConflict("Only open incidents can be healed.")

    details = dict(effective_incident_details(incident) or {})
    if details.get("recommended_action") == "review_namespace":
        raise ClusterHealConflict(f"Auto-Heal is disabled in protected namespace '{incident.namespace}'.")
    if details.get("recommended_action") == "review_pod":
        raise ClusterHealConflict("No supported replacement controller. Review the pod instead of auto-healing it.")
    action_payload = details.get("action_payload") or {}
    action = action_payload.get("action") or details.get("recommended_action") or "restart"
    target_kind = (action_payload.get("kind") or details.get("resource_kind") or "Pod").capitalize()
    target_name = action_payload.get("name") or details.get("resource_name") or details.get("pod_name")
    namespace = incident.namespace or "default"

    if not target_name or not details.get("cluster_id") or not details.get("pod_uid"):
        raise ClusterHealConflict("This incident has no verified resource identity. Scan the cluster again.")
    if v1 is None:
        if not is_k8s_available():
            raise ClusterHealConflict("No Kubernetes cluster configured.")
        v1 = get_k8s_client()
    if details["cluster_id"] != _cluster_identity(v1):
        raise ClusterHealConflict("Switch to the Kubernetes cluster that reported this incident.")

    heal_message = ""
    success = False
    rollout = None

    try:
        now_ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

        if action == "restart" and target_kind in ("Deployment", "Statefulset", "Daemonset"):
            apps = client.AppsV1Api(v1.api_client)
            kind, patch_workload = {
                "Deployment": ("Deployment", apps.patch_namespaced_deployment),
                "Statefulset": ("StatefulSet", apps.patch_namespaced_stateful_set),
                "Daemonset": ("DaemonSet", apps.patch_namespaced_daemon_set),
            }[target_kind]
            controller = details.get("controller") or {}
            if kind == "Deployment" and controller.get("kind") == "ReplicaSet":
                controller = await asyncio.to_thread(_deployment_owner, apps, namespace, controller)
            if controller.get("kind") != kind or controller.get("name") != target_name or not controller.get("uid"):
                raise ClusterHealConflict("The incident's workload owner could not be verified.")
            patched = await asyncio.to_thread(
                patch_workload,
                name=target_name,
                namespace=namespace,
                _request_timeout=(3, 10),
                body={
                    "metadata": {"uid": controller["uid"]},
                    "spec": {"template": {"metadata": {"annotations": {_RESTART_ANNOTATION: now_ts}}}},
                },
            )
            metadata = patched.metadata if patched else None
            if metadata and metadata.uid == controller["uid"] and metadata.generation:
                rollout = {**controller, "generation": metadata.generation, "restarted_at": now_ts}
            else:
                logger.warning("Restart accepted without a verifiable workload revision for incident %s", incident_id)
            heal_message = f"Triggered rolling restart for {kind} '{target_name}' in namespace '{namespace}'"
            success = True

        elif action in ("restart", "delete_pod"):
            pod_to_del = details["pod_name"]
            if initiated_by == _AUTO_HEAL_AGENT:
                preconditions = await asyncio.to_thread(_automatic_delete_preconditions, v1, namespace, details)
            else:
                preconditions = client.V1Preconditions(uid=details["pod_uid"])
            await asyncio.to_thread(
                v1.delete_namespaced_pod,
                name=pod_to_del,
                namespace=namespace,
                _request_timeout=(3, 10),
                body=client.V1DeleteOptions(preconditions=preconditions),
            )
            heal_message = f"Deleted failed Pod '{pod_to_del}' in namespace '{namespace}'"
            success = True

        else:
            raise ValueError(f"Unsupported healing action: {action}")

    except ClusterHealConflict:
        raise
    except ApiException as e:
        heal_message = f"Kubernetes API error during self-healing: {e.reason}"
        success = False
    except Exception as e:
        heal_message = f"Error during self-healing: {str(e)}"
        success = False

    # Record in audit trail
    await record_audit_log(
        action_type="auto_heal",
        resource_kind=target_kind,
        resource_name=target_name,
        namespace=namespace,
        initiated_by=initiated_by,
        payload={"incident_id": incident_id, "action": action, "heal_message": heal_message},
        status="success" if success else "failed",
        message=heal_message,
    )

    if success:
        details["remediation_requested_at"] = datetime.now(UTC).isoformat()
        details["remediation_requested_by"] = initiated_by
        details["remediation_message"] = heal_message
        if rollout:
            details["remediation_rollout"] = rollout
        else:
            details.pop("remediation_rollout", None)
        incident.details = details
        await db.commit()

        message = (
            f"{heal_message}. The monitor will check rollout health on later scans."
            if rollout
            else f"{heal_message}. Verify recovery before dismissing the incident."
        )
        await send_webhook_notification(
            title=f"Remediation requested: {incident.title}",
            message=message,
            severity="warning",
            namespace=namespace,
        )

        return {
            "status": "success",
            "message": message,
            "incident_id": incident_id,
            "resolved": False,
        }
    else:
        await db.commit()
        raise RuntimeError(heal_message)


async def background_monitor_worker():
    """Background task running periodic anomaly scans."""
    monitor_settings["is_running"] = True
    logger.info("Autonomous Anomaly Detection & Self-Healing monitor started.")

    while monitor_settings["is_running"]:
        try:
            interval = monitor_settings.get("scan_interval_seconds", 30)
            await asyncio.sleep(interval)
            if not is_k8s_available():
                continue
            async with AsyncSessionLocal() as session:
                await scan_cluster_for_anomalies(session)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.warning(f"Error in background monitor tick: {e}")
            await asyncio.sleep(10)

    logger.info("Autonomous Anomaly Detection monitor stopped.")


def start_monitor():
    """Start the background monitor task."""
    global _monitor_task
    if _monitor_task is None or _monitor_task.done():
        _monitor_task = asyncio.create_task(background_monitor_worker())


def stop_monitor():
    """Stop the background monitor task."""
    global _monitor_task
    monitor_settings["is_running"] = False
    if _monitor_task and not _monitor_task.done():
        _monitor_task.cancel()
