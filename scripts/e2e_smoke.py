"""End-to-end smoke test for a running K8Pilot backend and Kubernetes cluster.

Deploys two broken workloads into a throwaway namespace, then checks that K8Pilot
detects them and that core read/validate APIs work. Cross-platform: it needs only
Python with the backend requirements installed (httpx, kubernetes).

Environment:
  K8PILOT_URL        Backend base URL (default http://127.0.0.1:8000)
  K8PILOT_API_TOKEN  API token the backend was started with (required)
  KUBECONFIG / KUBE_CONTEXT  Cluster the backend is connected to
"""

from __future__ import annotations

import json
import os
import sys
import time

import httpx
from kubernetes import client, config
from kubernetes.client.rest import ApiException

BASE = os.environ.get("K8PILOT_URL", "http://127.0.0.1:8000").rstrip("/")
TOKEN = os.environ.get("K8PILOT_API_TOKEN", "")
NAMESPACE = "k8pilot-e2e"
TIMEOUT_S = int(os.environ.get("E2E_TIMEOUT", "180"))


def step(msg: str) -> None:
    print(f"==> {msg}", flush=True)


def fail(msg: str) -> None:
    print(f"FAIL: {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def deployment(name: str, image: str, command: list[str] | None = None) -> client.V1Deployment:
    labels = {"app": name}
    container = client.V1Container(name=name, image=image, command=command)
    return client.V1Deployment(
        metadata=client.V1ObjectMeta(name=name, labels=labels),
        spec=client.V1DeploymentSpec(
            replicas=1,
            selector=client.V1LabelSelector(match_labels=labels),
            template=client.V1PodTemplateSpec(
                metadata=client.V1ObjectMeta(labels=labels),
                spec=client.V1PodSpec(containers=[container]),
            ),
        ),
    )


def wait_for_health(http: httpx.Client) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            if http.get("/health").status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(2)
    fail(f"backend at {BASE} did not become healthy")


def wait_for_detection(api: httpx.Client, expected: set[str]) -> None:
    found: set[str] = set()
    deadline = time.monotonic() + TIMEOUT_S
    while time.monotonic() < deadline:
        resp = api.post("/api/incidents/scan")
        if resp.status_code != 200:
            fail(f"scan returned {resp.status_code}: {resp.text}")
        for anomaly in resp.json()["anomalies"]:
            if anomaly.get("namespace") == NAMESPACE:
                text = f"{anomaly.get('title', '')} {anomaly.get('details', {})}"
                found |= {name for name in expected if name in text}
        if found == expected:
            return
        time.sleep(5)
    fail(f"detected {sorted(found)}, expected {sorted(expected)}")


def check_field_ownership(core: client.CoreV1Api, api: httpx.Client) -> None:
    step("manifest apply respects field ownership until explicitly overridden")
    name = "e2e-ownership"
    live = core.create_namespaced_config_map(
        NAMESPACE, {"metadata": {"name": name}, "data": {"color": "blue"}}, field_manager="k8pilot-smoke"
    )
    manifest = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": name, "uid": live.metadata.uid, "resourceVersion": live.metadata.resource_version},
        "data": {"color": "green"},
    }
    request = {"manifest": json.dumps(manifest), "namespace": NAMESPACE}
    for dry_run in (True, False):
        result = api.post("/api/actions/apply-yaml", json={**request, "dry_run": dry_run})
        if result.status_code != 409 or not result.json().get("can_force_conflicts"):
            fail(f"expected ownership conflict (dry_run={dry_run}): {result.status_code} {result.text}")
        if core.read_namespaced_config_map(name, NAMESPACE).metadata.resource_version != live.metadata.resource_version:
            fail("manifest conflict modified the live ConfigMap")

    retry = api.post("/api/actions/apply-yaml", json={**request, "force_conflicts": True})
    if retry.status_code != 200 or core.read_namespaced_config_map(name, NAMESPACE).data != manifest["data"]:
        fail(f"explicit ownership override failed: {retry.status_code} {retry.text}")


def check_manifest_preview(core: client.CoreV1Api, api: httpx.Client) -> None:
    step("a forced dry-run previews a Service port change without modifying the live object")
    name = "e2e-preview"
    service = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": name},
        "spec": {"ports": [{"port": 80, "targetPort": 8080}]},
    }
    live = core.create_namespaced_service(NAMESPACE, service, field_manager="k8pilot-smoke")
    service["metadata"].update(uid=live.metadata.uid, resourceVersion=live.metadata.resource_version)
    service["spec"]["ports"][0]["targetPort"] = 9090
    result = api.post(
        "/api/actions/apply-yaml",
        json={
            "manifest": json.dumps(service),
            "namespace": NAMESPACE,
            "dry_run": True,
            "include_diff": True,
            "force_conflicts": True,
        },
    )
    change = {"path": "/spec/ports/0/targetPort", "before": "8080", "after": "9090"}
    if result.status_code != 200 or change not in result.json().get("preview", {}).get("changes", []):
        fail(f"expected the target port change: {result.status_code} {result.text}")
    if core.read_namespaced_service(name, NAMESPACE).metadata.resource_version != live.metadata.resource_version:
        fail("preview changed the live Service")


def run_checks(core: client.CoreV1Api, apps: client.AppsV1Api, anon: httpx.Client, api: httpx.Client) -> None:
    step("waiting for backend health")
    wait_for_health(anon)

    step("API rejects requests without the token")
    if anon.get("/api/incidents").status_code != 401:
        fail("API accepted a request without the token")

    step(f"deploying broken workloads into namespace {NAMESPACE}")
    try:
        core.create_namespace(client.V1Namespace(metadata=client.V1ObjectMeta(name=NAMESPACE)))
    except ApiException as e:
        if e.status != 409:
            raise
    apps.create_namespaced_deployment(
        NAMESPACE, deployment("crasher", "busybox:1.36", ["sh", "-c", "echo boom; exit 1"])
    )
    apps.create_namespaced_deployment(NAMESPACE, deployment("bad-image", "k8pilot.invalid/no-such-image:0"))

    step("waiting for K8Pilot to detect both failures")
    wait_for_detection(api, {"crasher", "bad-image"})

    step("incidents are persisted and listed")
    listed = api.get("/api/incidents", params={"status": "open"})
    if listed.status_code != 200 or not any(i["namespace"] == NAMESPACE for i in listed.json()):
        fail(f"open incidents missing for {NAMESPACE}: {listed.status_code} {listed.text[:300]}")

    step("pod listing reflects the namespace")
    pods = api.get("/api/cluster/pods", params={"namespace": NAMESPACE})
    if pods.status_code != 200 or len(pods.json().get("pods", [])) < 2:
        fail(f"pod listing incomplete: {pods.status_code} {pods.text[:300]}")

    step("manifest dry-run validates without creating anything")
    manifest = f"apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: e2e-dry-run\n  namespace: {NAMESPACE}\n"
    dry = api.post("/api/actions/apply-yaml", json={"manifest": manifest, "namespace": NAMESPACE, "dry_run": True})
    if dry.status_code != 200:
        fail(f"dry-run failed: {dry.status_code} {dry.text}")
    try:
        core.read_namespaced_config_map("e2e-dry-run", NAMESPACE)
        fail("dry-run created the ConfigMap")
    except ApiException as e:
        if e.status != 404:
            raise

    step("invalid YAML is rejected with 400")
    bad = api.post("/api/actions/apply-yaml", json={"manifest": "kind: [", "dry_run": True})
    if bad.status_code != 400:
        fail(f"invalid YAML returned {bad.status_code}")

    check_field_ownership(core, api)
    check_manifest_preview(core, api)


def main() -> None:
    if not TOKEN:
        fail("K8PILOT_API_TOKEN is required")

    config.load_kube_config(context=os.environ.get("KUBE_CONTEXT") or None)
    core = client.CoreV1Api()
    apps = client.AppsV1Api()
    auth = {"Authorization": f"Bearer {TOKEN}"}

    with httpx.Client(base_url=BASE, timeout=30) as anon, httpx.Client(base_url=BASE, timeout=30, headers=auth) as api:
        try:
            run_checks(core, apps, anon, api)
        finally:
            if os.environ.get("E2E_KEEP_NAMESPACE") != "1":
                step(f"deleting namespace {NAMESPACE}")
                try:
                    core.delete_namespace(NAMESPACE)
                except ApiException as e:
                    if e.status != 404:
                        print(f"warning: could not delete namespace: {e.reason}", file=sys.stderr)

    print("E2E smoke test passed", flush=True)


if __name__ == "__main__":
    main()
