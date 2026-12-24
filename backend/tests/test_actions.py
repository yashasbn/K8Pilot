import json
import unittest
from unittest.mock import Mock, patch

import httpx
from kubernetes import client
from kubernetes.client.exceptions import ApiException
from kubernetes.config.config_exception import ConfigException
from kubernetes.utils import FailToCreateError
from pydantic import SecretStr

from app.api.actions import _apply_docs, _ManifestApplyError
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


def _api_client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")


class ApplyDocsTests(unittest.TestCase):
    def test_create_only_leaves_existing_objects_unchanged(self):
        conflict = FailToCreateError([ApiException(status=409, reason="Conflict")])
        with patch("app.api.actions.utils.create_from_dict", side_effect=conflict):
            results = _apply_docs(Mock(), [CONFIGMAP], "default", dry_run=False, create_only=True)

        self.assertEqual(results, ["ConfigMap/probe (already exists, unchanged)"])

    def test_apply_strips_status_and_uses_server_dry_run(self):
        dyn = Mock()
        dyn.resources.get.return_value = Mock(namespaced=True)
        obj = {**CONFIGMAP, "metadata": {"name": "probe", "managedFields": []}, "status": {}}

        with patch("app.api.actions.DynamicClient", return_value=dyn):
            results = _apply_docs(Mock(), [obj], "team-a", dry_run=True)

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


class ActionEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.settings = patch("app.main.settings", k8pilot_api_token=SecretStr(""))
        self.settings.start()

    async def asyncTearDown(self):
        self.settings.stop()

    async def test_non_object_manifest_is_rejected(self):
        with patch("app.api.actions.get_k8s_client"):
            async with _api_client() as http_client:
                response = await http_client.post("/api/actions/apply-yaml", json={"manifest": "just text"})

        self.assertEqual(response.status_code, 400)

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
