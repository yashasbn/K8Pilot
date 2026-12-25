from __future__ import annotations

import asyncio
import datetime
import json
from typing import Any

import yaml
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from kubernetes import utils
from kubernetes.client.exceptions import ApiException
from kubernetes.dynamic import DynamicClient
from kubernetes.dynamic.exceptions import ResourceNotFoundError
from kubernetes.stream import stream
from kubernetes.utils import FailToCreateError
from pydantic import BaseModel, Field

from app.core.audit import record_audit_log
from app.core.kubernetes import get_apps_client, get_k8s_client

router = APIRouter(prefix="/actions", tags=["actions"])


class DeletePodRequest(BaseModel):
    name: str
    namespace: str = "default"
    initiated_by: str = "user"


class ScaleRequest(BaseModel):
    deployment: str | None = None
    name: str | None = None
    kind: str = "Deployment"
    namespace: str = "default"
    replicas: int = Field(ge=0, le=1000)
    initiated_by: str = "user"


class RestartDeploymentRequest(BaseModel):
    deployment: str | None = None
    name: str | None = None
    kind: str = "Deployment"
    namespace: str = "default"
    initiated_by: str = "user"


class PodLogsRequest(BaseModel):
    name: str
    namespace: str = "default"
    tail_lines: int = Field(default=100, ge=1, le=10000)


@router.post("/delete-pod")
async def delete_pod(req: DeletePodRequest):
    """Delete (stop) a pod by name."""
    try:
        v1 = get_k8s_client()
        await asyncio.to_thread(v1.delete_namespaced_pod, name=req.name, namespace=req.namespace)
        msg = f"Pod '{req.name}' deleted from namespace '{req.namespace}'"
        await record_audit_log(
            action_type="delete_pod",
            resource_kind="Pod",
            resource_name=req.name,
            namespace=req.namespace,
            initiated_by=req.initiated_by,
            payload={},
            status="success",
            message=msg,
        )
        return {"status": "success", "message": msg}
    except ApiException as e:
        err_msg = f"Pod '{req.name}' not found in namespace '{req.namespace}'" if e.status == 404 else e.reason
        await record_audit_log(
            action_type="delete_pod",
            resource_kind="Pod",
            resource_name=req.name,
            namespace=req.namespace,
            initiated_by=req.initiated_by,
            payload={},
            status="failed",
            message=err_msg,
        )
        if e.status == 404:
            raise HTTPException(status_code=404, detail=err_msg)
        raise HTTPException(status_code=e.status, detail=e.reason)


@router.post("/scale")
async def scale_workload(req: ScaleRequest):
    """Scale a Deployment or StatefulSet to a specific number of replicas."""
    target_name = req.name or req.deployment
    if not target_name:
        raise HTTPException(status_code=400, detail="Missing resource name/deployment")

    kind_lower = req.kind.lower()
    try:
        apps = get_apps_client()
        if kind_lower in ("statefulset", "statefulsets"):
            await asyncio.to_thread(
                apps.patch_namespaced_stateful_set_scale,
                name=target_name,
                namespace=req.namespace,
                body={"spec": {"replicas": req.replicas}},
            )
            msg = f"StatefulSet '{target_name}' scaled to {req.replicas} replicas"
            await record_audit_log(
                action_type="scale",
                resource_kind="StatefulSet",
                resource_name=target_name,
                namespace=req.namespace,
                initiated_by=req.initiated_by,
                payload={"replicas": req.replicas},
                status="success",
                message=msg,
            )
            return {"status": "success", "message": msg}
        else:
            await asyncio.to_thread(
                apps.patch_namespaced_deployment_scale,
                name=target_name,
                namespace=req.namespace,
                body={"spec": {"replicas": req.replicas}},
            )
            msg = f"Deployment '{target_name}' scaled to {req.replicas} replicas"
            await record_audit_log(
                action_type="scale",
                resource_kind="Deployment",
                resource_name=target_name,
                namespace=req.namespace,
                initiated_by=req.initiated_by,
                payload={"replicas": req.replicas},
                status="success",
                message=msg,
            )
            return {"status": "success", "message": msg}
    except ApiException as e:
        err_msg = (
            f"{req.kind} '{target_name}' not found in namespace '{req.namespace}'" if e.status == 404 else e.reason
        )
        await record_audit_log(
            action_type="scale",
            resource_kind=req.kind,
            resource_name=target_name,
            namespace=req.namespace,
            initiated_by=req.initiated_by,
            payload={"replicas": req.replicas},
            status="failed",
            message=err_msg,
        )
        if e.status == 404:
            raise HTTPException(status_code=404, detail=err_msg)
        raise HTTPException(status_code=e.status, detail=e.reason)


@router.post("/restart")
async def restart_workload(req: RestartDeploymentRequest):
    """Restart a Deployment, StatefulSet, or DaemonSet via rollout restart."""
    target_name = req.name or req.deployment
    if not target_name:
        raise HTTPException(status_code=400, detail="Missing resource name/deployment")

    now = datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")
    body = {"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": now}}}}}

    kind_lower = req.kind.lower()
    try:
        apps = get_apps_client()
        if kind_lower in ("statefulset", "statefulsets"):
            await asyncio.to_thread(
                apps.patch_namespaced_stateful_set,
                name=target_name,
                namespace=req.namespace,
                body=body,
            )
            msg = f"StatefulSet '{target_name}' restarting (rollout restart)"
            await record_audit_log(
                action_type="restart",
                resource_kind="StatefulSet",
                resource_name=target_name,
                namespace=req.namespace,
                initiated_by=req.initiated_by,
                payload={},
                status="success",
                message=msg,
            )
            return {"status": "success", "message": msg}
        elif kind_lower in ("daemonset", "daemonsets"):
            await asyncio.to_thread(
                apps.patch_namespaced_daemon_set,
                name=target_name,
                namespace=req.namespace,
                body=body,
            )
            msg = f"DaemonSet '{target_name}' restarting (rollout restart)"
            await record_audit_log(
                action_type="restart",
                resource_kind="DaemonSet",
                resource_name=target_name,
                namespace=req.namespace,
                initiated_by=req.initiated_by,
                payload={},
                status="success",
                message=msg,
            )
            return {"status": "success", "message": msg}
        else:
            await asyncio.to_thread(
                apps.patch_namespaced_deployment,
                name=target_name,
                namespace=req.namespace,
                body=body,
            )
            msg = f"Deployment '{target_name}' restarting (rollout restart)"
            await record_audit_log(
                action_type="restart",
                resource_kind="Deployment",
                resource_name=target_name,
                namespace=req.namespace,
                initiated_by=req.initiated_by,
                payload={},
                status="success",
                message=msg,
            )
            return {"status": "success", "message": msg}
    except ApiException as e:
        err_msg = (
            f"{req.kind} '{target_name}' not found in namespace '{req.namespace}'" if e.status == 404 else e.reason
        )
        await record_audit_log(
            action_type="restart",
            resource_kind=req.kind,
            resource_name=target_name,
            namespace=req.namespace,
            initiated_by=req.initiated_by,
            payload={},
            status="failed",
            message=err_msg,
        )
        if e.status == 404:
            raise HTTPException(status_code=404, detail=err_msg)
        raise HTTPException(status_code=e.status, detail=e.reason)


@router.post("/logs")
def get_pod_logs(req: PodLogsRequest):
    """Get logs from a pod."""
    try:
        v1 = get_k8s_client()
        logs = v1.read_namespaced_pod_log(
            name=req.name,
            namespace=req.namespace,
            tail_lines=req.tail_lines,
        )
        return {"pod": req.name, "namespace": req.namespace, "logs": logs}
    except ApiException as e:
        if e.status == 404:
            raise HTTPException(status_code=404, detail=f"Pod '{req.name}' not found")
        raise HTTPException(status_code=e.status, detail=e.reason)


@router.get("/pod-names")
def list_pod_names(namespace: str = "default"):
    """List pod names in a namespace (for UI autocomplete)."""
    try:
        v1 = get_k8s_client()
        pods = v1.list_namespaced_pod(namespace=namespace)
        return {"pods": [pod.metadata.name for pod in pods.items]}
    except ApiException as e:
        raise HTTPException(status_code=e.status, detail=e.reason)


@router.get("/deployment-names")
def list_deployment_names(namespace: str = "default"):
    """List deployment names in a namespace."""
    try:
        apps = get_apps_client()
        deps = apps.list_namespaced_deployment(namespace=namespace)
        return {"deployments": [d.metadata.name for d in deps.items]}
    except ApiException as e:
        raise HTTPException(status_code=e.status, detail=e.reason)


class PodExecRequest(BaseModel):
    name: str
    namespace: str = "default"
    container: str | None = None
    command: str


@router.post("/exec")
def exec_in_pod(req: PodExecRequest):
    """Execute a shell command inside a running pod container."""
    try:
        v1 = get_k8s_client()
        exec_cmd = ["/bin/sh", "-c", req.command]
        kwargs = {
            "name": req.name,
            "namespace": req.namespace,
            "command": exec_cmd,
            "stderr": True,
            "stdin": False,
            "stdout": True,
            "tty": False,
        }
        if req.container:
            kwargs["container"] = req.container

        output = stream(v1.connect_get_namespaced_pod_exec, **kwargs)
        return {
            "status": "success",
            "pod": req.name,
            "namespace": req.namespace,
            "command": req.command,
            "output": output or "",
        }
    except ApiException as e:
        raise HTTPException(status_code=e.status or 500, detail=e.reason or str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class ApplyYamlRequest(BaseModel):
    manifest: str
    namespace: str = "default"
    dry_run: bool = False
    force_conflicts: bool = Field(default=False, strict=True)
    initiated_by: str = "user"


def _api_error_message(exc: ApiException) -> str:
    try:
        return json.loads(exc.body).get("message") or exc.reason
    except (TypeError, ValueError, AttributeError):
        return exc.reason or str(exc)


class _ManifestApplyError(Exception):
    def __init__(self, status: int, message: str, *, field_conflict: bool = False):
        super().__init__(message)
        self.status = status
        self.message = message
        self.field_conflict = field_conflict


def _is_field_conflict(exc: ApiException) -> bool:
    if exc.status != 409:
        return False
    try:
        body = json.loads(exc.body)
    except (TypeError, ValueError):
        return False
    details = body.get("details") if isinstance(body, dict) else None
    causes = details.get("causes") if isinstance(details, dict) else None
    return isinstance(causes, list) and any(
        isinstance(cause, dict) and cause.get("reason") == "FieldManagerConflict" for cause in causes
    )


def _load_manifest_docs(manifest: str) -> list[dict[str, Any]]:
    try:
        docs = [d for d in yaml.safe_load_all(manifest) if d is not None]
    except yaml.YAMLError as e:
        raise HTTPException(status_code=400, detail=f"Invalid YAML syntax: {e}")
    if not docs:
        raise HTTPException(status_code=400, detail="No valid YAML documents found")
    for index, doc in enumerate(docs, start=1):
        if not isinstance(doc, dict):
            raise HTTPException(status_code=400, detail=f"Document {index} is not a Kubernetes object")
        metadata = doc.get("metadata")
        if (
            not doc.get("apiVersion")
            or not doc.get("kind")
            or not isinstance(metadata, dict)
            or not metadata.get("name")
        ):
            raise HTTPException(
                status_code=400,
                detail=f"Document {index} must define apiVersion, kind and metadata.name",
            )
    return docs


def _server_side_apply(
    dyn: DynamicClient, obj: dict[str, Any], namespace: str, dry_run: bool, *, force_conflicts: bool
) -> str:
    body = {k: v for k, v in obj.items() if k != "status"}
    body["metadata"] = {k: v for k, v in obj["metadata"].items() if k != "managedFields"}
    resource = dyn.resources.get(api_version=obj["apiVersion"], kind=obj["kind"])
    if resource.namespaced:
        body["metadata"]["namespace"] = body["metadata"].get("namespace") or namespace
    else:
        body["metadata"].pop("namespace", None)
    dyn.server_side_apply(
        resource,
        body=body,
        namespace=body["metadata"].get("namespace"),
        field_manager="k8pilot",
        force_conflicts=force_conflicts,
        dry_run="All" if dry_run else None,
    )
    return "dry-run valid" if dry_run else "applied"


def _apply_docs(
    api_client,
    docs: list[dict[str, Any]],
    namespace: str,
    dry_run: bool,
    create_only: bool = False,
    *,
    force_conflicts: bool = False,
) -> list[str]:
    """Apply manifests with server-side apply, or create them only (existing objects are left unchanged)."""
    results = []
    dyn = None if create_only else DynamicClient(api_client)
    for obj in docs:
        kind = obj["kind"]
        name = obj["metadata"]["name"]
        ns = obj["metadata"].get("namespace") or namespace
        field_conflict = False
        try:
            if create_only:
                utils.create_from_dict(api_client, obj, namespace=ns, **({"dry_run": "All"} if dry_run else {}))
                outcome = "dry-run valid" if dry_run else "created"
            else:
                outcome = _server_side_apply(dyn, obj, namespace, dry_run, force_conflicts=force_conflicts)
        except FailToCreateError as e:
            exc = e.api_exceptions[0]
            if exc.status == 409:
                results.append(f"{kind}/{name} (already exists, unchanged)")
                continue
            message = f"{kind}/{name}: {_api_error_message(exc)}"
            status = exc.status or 400
        except ApiException as exc:
            message = f"{kind}/{name}: {_api_error_message(exc)}"
            status = exc.status or 400
            field_conflict = _is_field_conflict(exc)
        except (AttributeError, ResourceNotFoundError):
            message = f"{kind}/{name}: unsupported resource kind '{obj['apiVersion']}/{kind}'"
            status = 400
        else:
            results.append(f"{kind}/{name} ({outcome})")
            continue
        if results and not dry_run:
            message += f" (already applied before failure: {', '.join(results)})"
        raise _ManifestApplyError(status, message, field_conflict=field_conflict)
    return results


@router.post("/apply-yaml")
async def apply_yaml_manifest(req: ApplyYamlRequest):
    """Validate (server-side dry-run) or apply a YAML manifest to the cluster."""
    docs = _load_manifest_docs(req.manifest)
    metadata = docs[0]["metadata"]
    # Kubernetes accepts zero as an unconditional update, not a version precondition.
    versioned_target = (
        len(docs) == 1
        and all(isinstance(metadata.get(key), str) and metadata[key].strip() for key in ("uid", "resourceVersion"))
        and metadata["resourceVersion"].strip().strip("0") != ""
    )
    audit_payload = {"dry_run": req.dry_run, "force_conflicts": req.force_conflicts}

    try:
        if req.force_conflicts and not versioned_target:
            raise _ManifestApplyError(
                400, "Force Apply requires one live object with metadata.uid and metadata.resourceVersion."
            )
        api_client = get_k8s_client().api_client
        applied = await asyncio.to_thread(
            _apply_docs, api_client, docs, req.namespace, req.dry_run, force_conflicts=req.force_conflicts
        )
    except _ManifestApplyError as e:
        if not req.dry_run:
            await record_audit_log(
                action_type="create",
                resource_kind="Manifest",
                resource_name="yaml",
                namespace=req.namespace,
                initiated_by=req.initiated_by,
                payload=audit_payload,
                status="failed",
                message=e.message,
            )
        if e.field_conflict and versioned_target and not req.force_conflicts:
            return JSONResponse(status_code=409, content={"detail": e.message, "can_force_conflicts": True})
        raise HTTPException(status_code=e.status, detail=e.message)

    msg = (
        f"Dry-run validation passed for: {', '.join(applied)}"
        if req.dry_run
        else f"Applied manifest(s): {', '.join(applied)}"
    )
    if not req.dry_run:
        await record_audit_log(
            action_type="create",
            resource_kind="Manifest",
            resource_name=", ".join(applied),
            namespace=req.namespace,
            initiated_by=req.initiated_by,
            payload=audit_payload,
            status="success",
            message=msg,
        )
    return {"status": "success", "dry_run": req.dry_run, "message": msg, "resources": applied}
