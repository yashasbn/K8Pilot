import unittest
from unittest.mock import Mock, patch

import httpx
from kubernetes.client.exceptions import ApiException
from kubernetes.config.config_exception import ConfigException
from kubernetes.utils import FailToCreateError
from pydantic import SecretStr

from app.api.actions import _apply_docs, _ManifestApplyError
from app.main import app

CONFIGMAP = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "probe"}}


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

    async def test_unknown_ai_action_is_a_client_error(self):
        with patch("app.api.ai.record_audit_log") as audit:
            async with _api_client() as http_client:
                response = await http_client.post("/api/ai/execute-action", json={"action": "rm_rf"})

        self.assertEqual(response.status_code, 400)
        self.assertEqual(audit.call_args.kwargs["status"], "failed")

    async def test_unconfigured_cluster_returns_service_unavailable(self):
        with patch("app.api.actions.get_k8s_client", side_effect=ConfigException("no cluster")):
            async with _api_client() as http_client:
                response = await http_client.post(
                    "/api/actions/apply-yaml",
                    json={"manifest": "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: x\n"},
                )

        self.assertEqual(response.status_code, 503)
