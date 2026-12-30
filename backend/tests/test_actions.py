import json
import unittest
from unittest.mock import Mock, patch

import httpx
from kubernetes import client
from kubernetes.client.exceptions import ApiException
from kubernetes.config.config_exception import ConfigException
from kubernetes.utils import FailToCreateError
from pydantic import SecretStr
from websocket import WebSocketBadStatusException

from app.api.actions import _apply_docs, _ManifestApplyError
from app.api.ai import extract_actions_from_response
from app.core.agent import get_cluster_context
from app.core.config import settings
from app.core.kubernetes import cluster_identity
from app.core.manifest_diff import manifest_diff
from app.main import app

CONFIGMAP = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "probe"}}
LIVE_MANIFEST = """apiVersion: v1
kind: ConfigMap
metadata:
  name: probe
  uid: original
  resourceVersion: "42"
data:
  color: green
"""
SERVICE = {
    "apiVersion": "v1",
    "kind": "Service",
    "metadata": {"name": "web", "namespace": "shop", "uid": "original", "resourceVersion": "42"},
    "spec": {"ports": [{"port": 80, "targetPort": 8080}]},
}


def _api_client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")


class ApplyDocsTests(unittest.TestCase):
    def test_preview_shows_added_and_removed_fields_without_echoing_environment_values(self):
        workload = {"kind": "Deployment", "metadata": {"name": "web", "namespace": "shop"}}
        container = {"image": "web:v2", "env": [{"name": "SETTING", "value": "not-for-preview"}]}
        live = {**workload, "spec": {"replicas": 2}}
        proposed = {**workload, "spec": {"template": {"spec": {"containers": [container]}}}}
        changes = manifest_diff(live, proposed)["changes"]
        self.assertIn({"path": "/spec/replicas", "before": "2", "after": None}, changes)
        self.assertIn({"path": "/spec/template/spec/containers/0/image", "before": None, "after": "web:v2"}, changes)
        self.assertNotIn("not-for-preview", json.dumps(changes))

    def test_preview_ignores_bookkeeping_and_flags_only_incomplete_results(self):
        live = {**SERVICE, "metadata": {**SERVICE["metadata"], "managedFields": [{"manager": "sync"}]}}
        self.assertEqual(manifest_diff(live, SERVICE)["changes"], [])
        for count in (100, 101):
            labels = {f"key-{i}": "test" for i in range(count)}
            preview = manifest_diff(live, {**SERVICE, "metadata": {**SERVICE["metadata"], "labels": labels}})
            self.assertEqual(len(preview["changes"]), 100)
            self.assertEqual(preview["truncated"], count > 100)

    def test_create_only_leaves_existing_objects_unchanged(self):
        conflict = FailToCreateError([ApiException(status=409, reason="Conflict")])
        with patch("app.api.actions.utils.create_from_dict", side_effect=conflict):
            results, _ = _apply_docs(Mock(), [CONFIGMAP], "default", dry_run=False, create_only=True)

        self.assertEqual(results, ["ConfigMap/probe (already exists, unchanged)"])

    def test_apply_strips_status_and_uses_server_dry_run(self):
        dyn = Mock()
        dyn.resources.get.return_value = Mock(namespaced=True)
        obj = {**CONFIGMAP, "metadata": {"name": "probe", "managedFields": []}, "status": {}}

        with patch("app.api.actions.DynamicClient", return_value=dyn):
            results, _ = _apply_docs(Mock(), [obj], "team-a", dry_run=True)

        body = dyn.server_side_apply.call_args.kwargs["body"]
        self.assertNotIn("status", body)
        self.assertNotIn("managedFields", body["metadata"])
        self.assertEqual(body["metadata"]["namespace"], "team-a")
        self.assertEqual(dyn.server_side_apply.call_args.kwargs["dry_run"], "All")
        self.assertEqual(results, ["ConfigMap/probe (dry-run valid)"])

    def test_failure_reports_resources_already_applied(self):
        dyn = Mock()
        dyn.resources.get.return_value = Mock(namespaced=True)
        dyn.server_side_apply.side_effect = [None, ApiException(status=422, reason="Invalid")]
        second = {**CONFIGMAP, "metadata": {"name": "broken"}}

        with patch("app.api.actions.DynamicClient", return_value=dyn):
            with self.assertRaises(_ManifestApplyError) as raised:
                _apply_docs(Mock(), [CONFIGMAP, second], "default", dry_run=False)

        self.assertEqual(raised.exception.status, 422)
        self.assertIn("already applied before failure: ConfigMap/probe (applied)", raised.exception.message)


class ActionExtractionTests(unittest.TestCase):
    def test_optional_scale_example_is_not_an_approval_request(self):
        action = {"action": "scale", "deployment": "api", "namespace": "shop", "replicas": 1}
        block = f"```action\n{json.dumps(action)}\n```"
        suggested = "If you want to scale your deployment, use this JSON action block:\n\n" + block
        self.assertEqual(extract_actions_from_response(suggested), [])
        self.assertEqual(extract_actions_from_response(suggested + "\n\nRequested change:\n" + block), [action])


class ActionEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.settings = patch("app.main.settings", k8pilot_api_token=SecretStr(""))
        self.settings.start()

    async def asyncTearDown(self):
        self.settings.stop()

    async def test_delete_proposals_use_only_the_pods_observed_before_inference(self):
        core = Mock()
        core.api_client.configuration = client.Configuration(host="https://cluster.test")
        pod = client.V1Pod(
            metadata=client.V1ObjectMeta(name="web-0", namespace="shop", uid="original"),
            status=client.V1PodStatus(phase="Running"),
        )
        core.list_namespaced_pod.side_effect = [client.V1PodList(items=[pod]), client.V1PodList(items=[])]
        observed = {}
        with patch("app.core.agent.get_k8s_client", return_value=core):
            prompt = get_cluster_context("Inspect namespace shop", observed)
        self.assertNotIn("original", prompt)
        pod.metadata.uid = "replacement"
        forged = {"pod_uid": "replacement", "cluster_id": "invented"}
        action = {"action": "delete_pod", "name": "web-0", **forged, "observed_pod": forged}
        response = json.dumps({**action, "namespace": "shop"}) + "\n" + json.dumps(action)
        shop, missing = extract_actions_from_response(response, observed)
        self.assertEqual(shop["observed_pod"], {"pod_uid": "original", "cluster_id": cluster_identity(core)})
        self.assertNotIn("observed_pod", missing)
        for candidate in (shop, missing):
            self.assertNotIn("pod_uid", candidate)
            self.assertNotIn("cluster_id", candidate)

    async def test_pod_review_is_read_only_and_rejects_unavailable_or_terminating_targets(self):
        api = await self.enterAsyncContext(_api_client())
        target = {"name": "web-0", "namespace": "shop"}
        with patch("app.api.actions.get_k8s_client") as get_client, patch("app.api.actions.record_audit_log") as audit:
            core = get_client.return_value
            core.api_client.configuration = client.Configuration(host="https://cluster.test")
            read = core.read_namespaced_pod
            metadata = client.V1ObjectMeta(**target)
            read.return_value.metadata = metadata
            path = "/api/actions/pod-deletion-preview"
            self.assertEqual((await api.post(path, json=target)).status_code, 409)
            metadata.uid = "original"
            result = await api.post(path, json=target)
            self.assertEqual(result.json(), {**target, "pod_uid": "original", "cluster_id": cluster_identity(core)})
            read.assert_called_with(**target, _request_timeout=(3, 10))
            metadata.deletion_timestamp = "2026-01-01T00:00:00Z"
            self.assertEqual((await api.post(path, json=target)).status_code, 409)
            for code in (403, 404):
                read.side_effect = ApiException(status=code, reason="Unavailable")
                self.assertEqual((await api.post(path, json=target)).status_code, code)
            core.delete_namespaced_pod.assert_not_called()
            audit.assert_not_awaited()

    async def test_manual_and_ai_deletion_pin_reviewed_cluster_and_uid_through_the_delete(self):
        api = await self.enterAsyncContext(_api_client())
        target = {"name": "web-0", "namespace": "shop"}
        for path, actor in (("/api/actions/delete-pod", "user"), ("/api/ai/execute-action", "ai")):
            with (
                self.subTest(path=path),
                patch("app.api.actions.get_k8s_client") as get_client,
                patch("app.api.ai.get_k8s_client", get_client),
                patch("app.api.actions.record_audit_log") as audit,
                patch("app.api.ai.record_audit_log", audit),
            ):
                core = get_client.return_value
                core.api_client.configuration = client.Configuration(host="https://cluster.test")
                metadata = client.V1ObjectMeta(**target, uid="first", resource_version="15")
                core.read_namespaced_pod.return_value.metadata = metadata
                request = {**target, "action": "delete_pod"} if actor == "ai" else target
                identity = {"cluster_id": cluster_identity(core), "pod_uid": "first"}
                for fields in (
                    {},
                    {"observed_pod": identity},
                    {**identity, "observed_pod": {**identity, "pod_uid": "other"}},
                    {**identity, "deployment": "other"},
                    {**identity, "pod_uid": " "},
                    {**identity, "cluster_id": None},
                ):
                    rejected = await api.post(path, json={**request, **fields})
                    self.assertIn(rejected.status_code, (400, 422))
                get_client.assert_not_called()
                body = {**request, **identity}
                core.api_client.configuration.host = "https://other.test"
                self.assertEqual((await api.post(path, json=body)).status_code, 409)
                core.read_namespaced_pod.assert_not_called()
                core.api_client.configuration.host = "https://cluster.test"
                metadata.uid = "replacement"
                self.assertEqual((await api.post(path, json=body)).status_code, 409)
                core.delete_namespaced_pod.assert_not_called()
                metadata.uid = "first"
                metadata.resource_version = "22"
                for code in (409, 403, 404):
                    core.delete_namespaced_pod.side_effect = ApiException(status=code, reason="Rejected at delete")
                    self.assertEqual((await api.post(path, json=body)).status_code, code)
                    self.assertEqual(audit.await_args.kwargs["status"], "failed")
                    self.assertEqual(audit.await_args.kwargs["resource_name"], "web-0")
                    self.assertEqual(audit.await_args.kwargs["namespace"], "shop")
                core.delete_namespaced_pod.side_effect = None
                result = await api.post(path, json=body)
                self.assertEqual(result.status_code, 200)
                self.assertIn("requested", result.json()["message"])
                self.assertEqual(audit.await_args.kwargs["initiated_by"], actor)
                self.assertEqual(audit.await_args.kwargs["status"], "success")
                self.assertEqual(audit.await_args.kwargs["payload"]["pod_uid"], "first")
                self.assertEqual(core.delete_namespaced_pod.call_count, 4)
                for call in core.delete_namespaced_pod.call_args_list:
                    self.assertEqual(call.kwargs["name"], "web-0")
                    self.assertEqual(call.kwargs["namespace"], "shop")
                    self.assertEqual(call.kwargs["body"].preconditions, client.V1Preconditions(uid="first"))

    async def test_workload_access_reviews_exact_resource_and_scale_subresource(self):
        api = await self.enterAsyncContext(_api_client())
        with (
            patch.object(settings, "k8pilot_read_only", False),
            patch("app.api.cluster.get_k8s_client") as core,
            patch("app.api.cluster.client.AuthorizationV1Api") as auth,
        ):
            review = auth.return_value.create_self_subject_access_review
            review.side_effect = lambda body, **kw: Mock(
                status=client.V1SubjectAccessReviewStatus(allowed=body.spec.resource_attributes.subresource == "scale")
            )
            for kind, resource in (
                ("Deployment", "deployments"),
                ("StatefulSet", "statefulsets"),
                ("DaemonSet", "daemonsets"),
            ):
                with self.subTest(kind=kind):
                    review.reset_mock()
                    response = await api.get(
                        "/api/cluster/workload-access", params={"kind": kind, "namespace": "shop", "name": "web"}
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), {"scale": kind != "DaemonSet", "restart": False})
                    auth.assert_called_with(core.return_value.api_client)
                    attrs = [call.args[0].spec.resource_attributes for call in review.call_args_list]
                    self.assertCountEqual(
                        [a.subresource for a in attrs], [None] if kind == "DaemonSet" else [None, "scale"]
                    )
                    for a in attrs:
                        self.assertEqual((a.verb, a.group, a.version, a.resource), ("patch", "apps", "v1", resource))
                        self.assertEqual((a.namespace, a.name), ("shop", "web"))

    async def test_workload_access_does_not_turn_review_failures_into_grants(self):
        api = await self.enterAsyncContext(_api_client())
        url = "/api/cluster/workload-access?kind=Deployment&namespace=shop&name=web"
        with (
            patch.object(settings, "k8pilot_read_only", False),
            patch("app.api.cluster.get_k8s_client"),
            patch("app.api.cluster.client.AuthorizationV1Api") as auth,
        ):
            review = auth.return_value.create_self_subject_access_review
            review.return_value.status = None
            self.assertEqual((await api.get(url)).status_code, 503)
            review.return_value.status = client.V1SubjectAccessReviewStatus(allowed=True, evaluation_error="incomplete")
            self.assertEqual((await api.get(url)).status_code, 503)
            review.side_effect = ApiException(status=403, reason="Cannot create self reviews")
            self.assertEqual((await api.get(url)).status_code, 503)

    async def test_workload_access_rejects_ambiguous_targets_and_skips_reviews_in_read_only_mode(self):
        api = await self.enterAsyncContext(_api_client())
        params = {"kind": "Deployment", "namespace": "shop", "name": "web"}
        with patch.object(settings, "k8pilot_read_only", True), patch("app.api.cluster.get_k8s_client") as core:
            for invalid in ({"kind": "Pod"}, {"namespace": "_all"}, {"name": ""}, {"name": "web/scale"}):
                response = await api.get("/api/cluster/workload-access", params=params | invalid)
                self.assertEqual(response.status_code, 422)
            response = await api.get("/api/cluster/workload-access", params=params)
            self.assertEqual(response.json(), {"scale": False, "restart": False})
            core.assert_not_called()

    async def test_pod_access_reviews_named_delete_and_both_websocket_permissions(self):
        api = await self.enterAsyncContext(_api_client())
        with (
            patch.object(settings, "k8pilot_read_only", False),
            patch("app.api.cluster.get_k8s_client") as core,
            patch("app.api.cluster.client.AuthorizationV1Api") as auth,
        ):
            review = auth.return_value.create_self_subject_access_review
            for grants, delete, execute in (
                ({"delete"}, True, False),
                ({"get"}, False, False),
                ({"create"}, False, False),
                ({"get", "create"}, False, True),
            ):
                with self.subTest(grants=grants):
                    review.reset_mock()
                    review.side_effect = lambda body, grants=grants, **kw: Mock(
                        status=client.V1SubjectAccessReviewStatus(allowed=body.spec.resource_attributes.verb in grants)
                    )
                    response = await api.get("/api/cluster/pod-access?namespace=shop&name=web.0")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers["cache-control"], "no-store")
                    self.assertEqual(response.json(), {"delete": delete, "exec": execute})
                    auth.assert_called_with(core.return_value.api_client)
                    attrs = [call.args[0].spec.resource_attributes for call in review.call_args_list]
                    for a in attrs:
                        self.assertEqual(
                            (a.group, a.version, a.resource, a.namespace, a.name), ("", "v1", "pods", "shop", "web.0")
                        )
                    if execute:
                        self.assertCountEqual(
                            [(a.verb, a.subresource) for a in attrs],
                            [("delete", None), ("get", "exec"), ("create", "exec")],
                        )

    async def test_pod_access_fails_closed_on_incomplete_reviews(self):
        api = await self.enterAsyncContext(_api_client())
        with (
            patch.object(settings, "k8pilot_read_only", False),
            patch("app.api.cluster.get_k8s_client"),
            patch("app.api.cluster.client.AuthorizationV1Api") as auth,
        ):
            allowed = Mock(status=client.V1SubjectAccessReviewStatus(allowed=True))
            for failure in (Mock(status=None), ApiException(status=403), Mock(status=Mock(evaluation_error="timeout"))):
                auth.return_value.create_self_subject_access_review.side_effect = [allowed, allowed, failure]
                response = await api.get("/api/cluster/pod-access?namespace=shop&name=web")
                self.assertEqual(response.status_code, 503)

    async def test_pod_access_validates_targets_and_skips_reviews_in_read_only_mode(self):
        api = await self.enterAsyncContext(_api_client())
        url = "/api/cluster/pod-access"
        params = {"namespace": "shop", "name": "web"}
        with patch.object(settings, "k8pilot_read_only", True), patch("app.api.cluster.get_k8s_client") as core:
            for invalid in ({"namespace": "_all"}, {"namespace": "a.b"}, {"name": "web/exec"}, {"name": ""}):
                response = await api.get(url, params=params | invalid)
                self.assertEqual(response.status_code, 422)
            response = await api.get(url, params=params)
            self.assertEqual(response.json(), {"delete": False, "exec": False})
            core.assert_not_called()

    async def test_exec_preserves_forbidden_websocket_handshake_after_access_is_revoked(self):
        api = await self.enterAsyncContext(_api_client())
        core = client.CoreV1Api(client.ApiClient(client.Configuration()))
        error = WebSocketBadStatusException("Handshake failed with transport details", 403)
        with (
            patch.object(settings, "k8pilot_read_only", False),
            patch("app.api.actions.get_k8s_client", return_value=core),
            patch("kubernetes.stream.ws_client.create_websocket", side_effect=error),
        ):
            response = await api.post("/api/actions/exec", json={"namespace": "shop", "name": "web", "command": "pwd"})
            self.assertEqual(response.status_code, 403)
            self.assertNotIn("transport details", response.text)

    async def test_read_only_blocks_live_actions_before_contacting_kubernetes(self):
        api = await self.enterAsyncContext(_api_client())
        with (
            patch.object(settings, "k8pilot_read_only", True),
            patch("app.api.actions.get_k8s_client") as core,
            patch("app.api.actions.get_apps_client") as apps,
            patch("app.api.actions.record_audit_log"),
            patch("app.api.ai._execute_action", return_value={"status": "success"}) as execute,
            patch("app.api.ai.record_audit_log"),
            patch("app.main.record_audit_log") as denied,
        ):
            for path, body in (
                ("delete-pod", {"name": "web"}),
                ("exec", {"name": "web", "command": "private-command"}),
                ("scale", {"name": "web", "kind": "StatefulSet", "replicas": 0}),
                ("restart", {"name": "web", "kind": "DaemonSet"}),
                ("apply-yaml", {"manifest": LIVE_MANIFEST}),
                ("apply-yaml", {"manifest": LIVE_MANIFEST, "force_conflicts": True}),
            ):
                with self.subTest(path=path, body=body):
                    response = await api.post(f"/api/actions/{path}", json=body)
                    self.assertEqual(response.status_code, 403)
                    self.assertIn("read-only", response.json()["detail"])
            for action in ("delete_pod", "restart", "scale", "delete_namespace", "create"):
                with self.subTest(action=action):
                    response = await api.post(
                        "/api/ai/execute-action",
                        json={"action": action, "name": "web", "manifest": LIVE_MANIFEST, "dry_run": True},
                        headers={"X-Confirm-Namespace": "web"},
                    )
                    self.assertEqual(response.status_code, 403)
            core.assert_not_called()
            apps.assert_not_called()
            execute.assert_not_called()
            self.assertEqual(denied.await_count, 11)
            self.assertNotIn("private-command", str(denied.await_args_list))
            self.assertNotIn("color: green", str(denied.await_args_list))

    async def test_read_only_keeps_logs_and_server_side_dry_run_available(self):
        api = await self.enterAsyncContext(_api_client())
        with (
            patch.object(settings, "k8pilot_read_only", True),
            patch("app.api.cluster.list_kube_contexts", return_value={"contexts": []}),
            patch("app.api.actions.get_k8s_client") as core,
            patch("app.api.ai.get_k8s_client", core),
            patch("app.api.ai.record_audit_log"),
            patch("app.api.actions.DynamicClient") as dynamic,
        ):
            core.return_value.read_namespaced_pod_log.return_value = "sample logs"
            self.assertTrue((await api.get("/api/cluster/contexts")).json()["read_only"])
            logs = await api.post("/api/actions/logs", json={"name": "web"})
            self.assertEqual(logs.json()["logs"], "sample logs")
            ai_logs = await api.post("/api/ai/execute-action", json={"action": "get_logs", "name": "web"})
            self.assertIn("sample logs", ai_logs.json()["message"])
            dyn = dynamic.return_value
            dyn.get.return_value.to_dict.return_value = SERVICE
            dyn.server_side_apply.return_value.to_dict.return_value = SERVICE
            result = await api.post(
                "/api/actions/apply-yaml",
                json={"manifest": json.dumps(SERVICE), "dry_run": True, "include_diff": True, "force_conflicts": True},
            )
            self.assertEqual(result.json()["preview"]["changes"], [])
            self.assertEqual(dyn.server_side_apply.call_args.kwargs["dry_run"], "All")

    async def test_non_object_manifest_is_rejected(self):
        with patch("app.api.actions.get_k8s_client"):
            async with _api_client() as http_client:
                response = await http_client.post("/api/actions/apply-yaml", json={"manifest": "just text"})

        self.assertEqual(response.status_code, 400)

    async def test_dry_run_compares_live_and_server_results_without_returning_whole_objects(self):
        live = {
            **SERVICE,
            "metadata": {**SERVICE["metadata"], "annotations": {"example.io/key": "private-old"}, "generation": 1},
            "status": {"loadBalancer": {}},
        }
        proposed = {
            **SERVICE,
            "metadata": {**SERVICE["metadata"], "annotations": {"example.io/key": "private-new"}, "generation": 2},
            "spec": {"ports": [{"port": 80, "targetPort": 9090}]},
        }
        with (
            patch("app.api.actions.get_k8s_client"),
            patch("app.api.actions.DynamicClient") as dynamic,
            patch("app.api.actions.record_audit_log") as audit,
        ):
            dyn = dynamic.return_value
            dyn.get.return_value.to_dict.return_value = live
            dyn.server_side_apply.return_value.to_dict.return_value = proposed
            async with _api_client() as api:
                response = await api.post(
                    "/api/actions/apply-yaml",
                    json={"manifest": json.dumps(SERVICE), "dry_run": True, "include_diff": True},
                )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(dyn.server_side_apply.call_args.kwargs["dry_run"], "All")
            self.assertEqual(dyn.get.call_args.kwargs["namespace"], "shop")
            self.assertEqual(dyn.get.call_args.kwargs["name"], "web")
            self.assertNotIn("private-", response.text)
            self.assertEqual(
                response.json()["preview"],
                {
                    "resource": "Service/web",
                    "namespace": "shop",
                    "truncated": False,
                    "changes": [
                        {"path": "/metadata/annotations/example.io~1key", "before": "Hidden", "after": "Hidden"},
                        {"path": "/spec/ports/0/targetPort", "before": "8080", "after": "9090"},
                    ],
                },
            )
            audit.assert_not_awaited()

    async def test_diff_rejects_live_apply_and_a_changed_resource_version(self):
        with patch("app.api.actions.get_k8s_client"), patch("app.api.actions.DynamicClient") as dynamic:
            dyn = dynamic.return_value
            dyn.server_side_apply.return_value.to_dict.return_value = SERVICE
            request = {"manifest": json.dumps(SERVICE), "include_diff": True}
            async with _api_client() as api:
                rejected = await api.post("/api/actions/apply-yaml", json=request)
                self.assertEqual(rejected.status_code, 400)
                invalid_kind = json.dumps({**SERVICE, "kind": ["Service"]})
                invalid = await api.post(
                    "/api/actions/apply-yaml", json={**request, "manifest": invalid_kind, "dry_run": True}
                )
                self.assertEqual(invalid.status_code, 400)
                dyn.server_side_apply.assert_not_called()
                for changed in ({"resourceVersion": "43"}, {"uid": "replacement"}):
                    dyn.get.return_value.to_dict.return_value = {
                        **SERVICE,
                        "metadata": {**SERVICE["metadata"], **changed},
                    }
                    result = await api.post("/api/actions/apply-yaml", json={**request, "dry_run": True})
                    self.assertEqual(result.status_code, 409)
                    self.assertNotIn("preview", result.json())
                    self.assertNotIn("can_force_conflicts", result.json())

    async def test_unsupported_or_unrequested_previews_only_validate_without_reading_objects(self):
        with patch("app.api.actions.get_k8s_client"), patch("app.api.actions.DynamicClient") as dynamic:
            async with _api_client() as api:
                for manifest, include_diff in (
                    (json.dumps(SERVICE), False),
                    (LIVE_MANIFEST.replace("ConfigMap", "Secret"), True),
                    (json.dumps({**SERVICE, "metadata": {"name": "new"}}), True),
                    (json.dumps(SERVICE) + "\n---\n" + LIVE_MANIFEST, True),
                ):
                    response = await api.post(
                        "/api/actions/apply-yaml",
                        json={"manifest": manifest, "dry_run": True, "include_diff": include_diff},
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertNotIn("preview", response.json())
            dynamic.return_value.get.assert_not_called()

    async def test_manifest_apply_respects_ownership_until_explicit_override(self):
        conflict = ApiException(status=409, reason="Conflict")
        conflict.body = json.dumps(
            {
                "message": 'Apply failed with 1 conflict: conflict with "fixture-manager": .data.color',
                "details": {"causes": [{"reason": "FieldManagerConflict", "field": ".data.color"}]},
            }
        )
        with (
            patch("app.api.actions.get_k8s_client"),
            patch("app.api.actions.DynamicClient") as dynamic,
            patch("app.api.actions.record_audit_log") as audit,
        ):
            apply = dynamic.return_value.server_side_apply
            apply.side_effect = [conflict, conflict, None]
            request = {"manifest": LIVE_MANIFEST, "namespace": "shop"}
            async with _api_client() as api:
                for dry_run in (True, False):
                    result = await api.post("/api/actions/apply-yaml", json={**request, "dry_run": dry_run})
                    self.assertEqual(result.status_code, 409)
                    self.assertIn('conflict with "fixture-manager": .data.color', result.json()["detail"])
                    self.assertTrue(result.json()["can_force_conflicts"])
                    self.assertFalse(apply.call_args.kwargs["force_conflicts"])
                    if dry_run:
                        audit.assert_not_awaited()
                self.assertEqual(audit.await_args.kwargs["status"], "failed")
                self.assertFalse(audit.await_args.kwargs["payload"]["force_conflicts"])
                retry = await api.post("/api/actions/apply-yaml", json={**request, "force_conflicts": True})
                self.assertEqual(retry.status_code, 200)
                self.assertTrue(apply.call_args.kwargs["force_conflicts"])
                self.assertEqual(apply.call_args.kwargs["body"]["metadata"]["resourceVersion"], "42")
                self.assertEqual(apply.call_args.kwargs["body"]["metadata"]["uid"], "original")
                self.assertEqual(audit.await_args.kwargs["status"], "success")
                self.assertTrue(audit.await_args.kwargs["payload"]["force_conflicts"])
                self.assertEqual(audit.await_count, 2)

    async def test_manifest_override_requires_an_explicit_boolean_and_one_versioned_object(self):
        with patch("app.api.actions.get_k8s_client"), patch("app.api.actions.DynamicClient") as dynamic:
            async with _api_client() as api:
                for manifest, force, expected in (
                    (LIVE_MANIFEST, "true", 422),
                    (LIVE_MANIFEST + "---\n" + LIVE_MANIFEST, True, 400),
                    (LIVE_MANIFEST.replace("  uid: original\n", ""), True, 400),
                    (LIVE_MANIFEST.replace('  resourceVersion: "42"\n', ""), True, 400),
                    (LIVE_MANIFEST.replace('"42"', '"0"'), True, 400),
                ):
                    with self.subTest(manifest=manifest, force=force):
                        result = await api.post(
                            "/api/actions/apply-yaml",
                            json={"manifest": manifest, "force_conflicts": force, "dry_run": True},
                        )
                        self.assertEqual(result.status_code, expected)
        dynamic.return_value.server_side_apply.assert_not_called()

    async def test_stale_manifest_conflict_does_not_offer_an_ownership_override(self):
        with patch("app.api.actions.get_k8s_client"), patch("app.api.actions.DynamicClient") as dynamic:
            dynamic.return_value.server_side_apply.side_effect = ApiException(status=409, reason="Object modified")
            async with _api_client() as api:
                result = await api.post("/api/actions/apply-yaml", json={"manifest": LIVE_MANIFEST, "dry_run": True})
        self.assertEqual(result.status_code, 409)
        self.assertIn("Object modified", result.json()["detail"])
        self.assertNotIn("can_force_conflicts", result.json())
        self.assertFalse(dynamic.return_value.server_side_apply.call_args.kwargs["force_conflicts"])

    async def test_unknown_ai_action_is_a_client_error(self):
        with patch("app.api.ai.record_audit_log") as audit:
            async with _api_client() as http_client:
                response = await http_client.post("/api/ai/execute-action", json={"action": "rm_rf"})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(audit.call_args.kwargs["status"], "failed")

    async def test_namespace_deletion_rejects_protected_and_invalid_targets_before_contacting_kubernetes(self):
        with patch("app.api.ai.get_k8s_client") as get_client, patch("app.api.ai.record_audit_log") as audit:
            async with _api_client() as api:
                for name, expected in (
                    ("default", 403),
                    ("kube-system", 403),
                    ("kube-public", 403),
                    ("kube-node-lease", 403),
                    ("bad/name", 400),
                    ("", 400),
                    (None, 400),
                ):
                    with self.subTest(name=name):
                        preview = await api.post("/api/ai/namespace-deletion-preview", json={"name": name})
                        result = await api.post(
                            "/api/ai/execute-action",
                            json={"action": "delete_namespace", "name": name, "namespace_uid": "abc"},
                            headers={"X-Confirm-Namespace": name or ""},
                        )
                        self.assertEqual(preview.status_code, expected)
                        self.assertEqual(result.status_code, expected)
                        self.assertEqual(audit.await_args.kwargs["status"], "failed")
        get_client.assert_not_called()

    async def test_namespace_deletion_requires_separate_exact_confirmation_and_reviewed_uid(self):
        action = {
            "action": "delete_namespace",
            "name": "shop",
            "namespace_uid": "abc",
            "cluster_id": "cluster",
            "confirmation": "shop",
        }
        with patch("app.api.ai.get_k8s_client") as get_client, patch("app.api.ai.record_audit_log") as audit:
            async with _api_client() as api:
                for headers, fields in (
                    ({}, {}),
                    ({"X-Confirm-Namespace": "Shop"}, {}),
                    ({"X-Confirm-Namespace": "shop"}, {"namespace_uid": None}),
                    ({"X-Confirm-Namespace": "shop"}, {"cluster_id": None}),
                    ({"X-Confirm-Namespace": "shop"}, {"namespace": "other"}),
                ):
                    with self.subTest(headers=headers, fields=fields):
                        result = await api.post("/api/ai/execute-action", json={**action, **fields}, headers=headers)
                        self.assertEqual(result.status_code, 400)
                        self.assertEqual(audit.await_args.kwargs["status"], "failed")
                        self.assertEqual(audit.await_args.kwargs["namespace"], "shop")
                        self.assertNotIn("confirmation", audit.await_args.kwargs["payload"])
        get_client.assert_not_called()

    async def test_namespace_preview_rejects_unidentified_targets_and_reports_read_errors(self):
        core = Mock()
        with patch("app.api.ai.get_k8s_client", return_value=core):
            async with _api_client() as api:
                core.read_namespace.return_value.metadata = client.V1ObjectMeta(name="shop")
                result = await api.post("/api/ai/namespace-deletion-preview", json={"name": "shop"})
                self.assertEqual(result.status_code, 409)
                core.read_namespace.side_effect = ApiException(status=403, reason="Read denied")
                denied = await api.post("/api/ai/namespace-deletion-preview", json={"name": "shop"})
                self.assertEqual(denied.status_code, 403)
                self.assertIn("Read denied", denied.json()["detail"])
                core.delete_namespace.assert_not_called()

    async def test_namespace_delete_previews_then_requests_only_the_reviewed_namespace(self):
        core = Mock()
        core.api_client.configuration = client.Configuration(host="https://cluster.test")
        core.read_namespace.return_value.metadata = client.V1ObjectMeta(name="shop", uid="original")
        with patch("app.api.ai.get_k8s_client", return_value=core), patch("app.api.ai.record_audit_log") as audit:
            async with _api_client() as api:
                preview = await api.post("/api/ai/namespace-deletion-preview", json={"name": "shop"})
                self.assertEqual(preview.status_code, 200)
                self.assertEqual(preview.json()["server"], "cluster.test")
                self.assertEqual(preview.json()["name"], "shop")
                self.assertEqual(preview.json()["uid"], "original")
                core.delete_namespace.assert_not_called()
                audit.assert_not_awaited()

                action = {
                    "action": "delete_namespace",
                    "name": "shop",
                    "namespace_uid": preview.json()["uid"],
                    "cluster_id": preview.json()["cluster_id"],
                }
                headers = {"X-Confirm-Namespace": "shop"}
                core.api_client.configuration.host = "https://other.test"
                switched = await api.post("/api/ai/execute-action", json=action, headers=headers)
                self.assertEqual(switched.status_code, 409)
                core.delete_namespace.assert_not_called()

                core.api_client.configuration.host = "https://cluster.test"
                result = await api.post("/api/ai/execute-action", json=action, headers=headers)
                self.assertEqual(result.status_code, 200)
                self.assertIn("requested", result.json()["message"])
                deletion = core.delete_namespace.call_args.kwargs
                self.assertEqual(deletion["name"], "shop")
                self.assertEqual(deletion["body"].preconditions.uid, "original")
                self.assertIsNone(deletion.get("dry_run"))
                self.assertEqual(audit.await_args.kwargs["namespace"], "shop")
                self.assertEqual(audit.await_args.kwargs["status"], "success")

                core.delete_namespace.side_effect = ApiException(status=409, reason="UID conflict")
                conflict = await api.post("/api/ai/execute-action", json=action, headers=headers)
                self.assertEqual(conflict.status_code, 409)
                self.assertEqual(audit.await_args.kwargs["status"], "failed")
                self.assertEqual(core.delete_namespace.call_count, 2)

    async def test_unconfigured_cluster_returns_service_unavailable(self):
        with patch("app.api.actions.get_k8s_client", side_effect=ConfigException("no cluster")):
            async with _api_client() as http_client:
                response = await http_client.post(
                    "/api/actions/apply-yaml",
                    json={"manifest": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: x\n"},
                )

        self.assertEqual(response.status_code, 503)
