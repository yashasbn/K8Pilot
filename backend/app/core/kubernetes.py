import hashlib
import logging
from pathlib import Path
from typing import Annotated

from kubernetes import client, config
from kubernetes.config.config_exception import ConfigException
from pydantic import StringConstraints

from app.core.config import settings

logger = logging.getLogger(__name__)

SYSTEM_NAMESPACES = frozenset({"kube-system", "kube-public", "kube-node-lease"})
_DNS_LABEL = r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?"
NamespaceName = Annotated[str, StringConstraints(max_length=63, pattern=rf"^{_DNS_LABEL}$")]
ResourceName = Annotated[str, StringConstraints(max_length=253, pattern=rf"^{_DNS_LABEL}(?:\.{_DNS_LABEL})*$")]

_k8s_configured = False
_k8s_available = False
_active_context: str | None = settings.kube_context


class ClusterReadOnlyError(Exception):
    """The backend is configured to prevent changes to any cluster."""


def require_cluster_write() -> None:
    if settings.k8pilot_read_only:
        raise ClusterReadOnlyError("K8Pilot is in read-only mode. Cluster changes and pod exec are disabled.")


def cluster_identity(v1: client.CoreV1Api) -> str:
    configuration = v1.api_client.configuration
    ca = Path(configuration.ssl_ca_cert).read_bytes() if configuration.ssl_ca_cert else b""
    return hashlib.sha256(configuration.host.encode() + b"\0" + ca).hexdigest()


def _ensure_config():
    """Attempt to load kubeconfig once. If no cluster is available, mark as unavailable."""
    global _k8s_configured, _k8s_available
    if _k8s_configured:
        return _k8s_available

    _k8s_configured = True
    try:
        if settings.kube_config_path:
            config.load_kube_config(
                config_file=settings.kube_config_path,
                context=_active_context,
            )
        else:
            try:
                config.load_incluster_config()
            except ConfigException:
                config.load_kube_config(context=_active_context)

        configuration = client.Configuration.get_default_copy()
        configuration.verify_ssl = True
        client.Configuration.set_default(configuration)

        _k8s_available = True
    except (ConfigException, OSError) as exc:
        logger.info("Kubernetes configuration unavailable: %s", exc)
        _k8s_available = False

    return _k8s_available


def is_k8s_available() -> bool:
    """Check if a Kubernetes cluster is reachable."""
    return _ensure_config()


def get_k8s_client() -> client.CoreV1Api:
    """Load kubeconfig and return a CoreV1Api client."""
    if not _ensure_config():
        raise ConfigException("No Kubernetes cluster configured or reachable.")
    return client.CoreV1Api()


def get_apps_client() -> client.AppsV1Api:
    """Return an AppsV1Api client."""
    if not _ensure_config():
        raise ConfigException("No Kubernetes cluster configured or reachable.")
    get_k8s_client()  # ensures config is loaded
    return client.AppsV1Api()


def get_custom_objects_client() -> client.CustomObjectsApi:
    """Return a CustomObjectsApi client."""
    if not _ensure_config():
        raise ConfigException("No Kubernetes cluster configured or reachable.")
    get_k8s_client()  # ensures config is loaded
    return client.CustomObjectsApi()


def get_networking_client() -> client.NetworkingV1Api:
    """Return a NetworkingV1Api client."""
    if not _ensure_config():
        raise ConfigException("No Kubernetes cluster configured or reachable.")
    get_k8s_client()  # ensures config is loaded
    return client.NetworkingV1Api()


def list_kube_contexts() -> dict:
    """List available kubeconfig contexts and the currently active context."""
    global _active_context
    try:
        contexts, current = config.list_kube_config_contexts(config_file=settings.kube_config_path or None)
        names = [c["name"] for c in contexts]
        active = _active_context or (current["name"] if current else (names[0] if names else None))
        return {"contexts": names, "active_context": active}
    except Exception:
        return {"contexts": [_active_context] if _active_context else [], "active_context": _active_context}


def switch_kube_context(context_name: str) -> dict:
    """Switch the active Kubernetes context and reload client configuration."""
    global _k8s_configured, _k8s_available, _active_context
    _active_context = context_name
    _k8s_configured = False
    _k8s_available = False
    available = _ensure_config()
    return {"active_context": _active_context, "connected": available}
