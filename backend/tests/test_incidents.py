import json
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import HTTPException
from pydantic import SecretStr, ValidationError

from app.api.incidents import MonitorSettingsUpdate, dismiss_incident, get_monitor_settings
from app.core.config import Settings, settings
from app.core.database import get_db
from app.core.monitor import monitor_settings
from app.main import app
from app.models.audit import ClusterIncident


class IncidentTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_only_rejects_healing_and_cannot_be_disabled_by_monitor_settings(self):
        db = SimpleNamespace(execute=AsyncMock(), scalar=AsyncMock(return_value=0))
        api = await self.enterAsyncContext(
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost")
        )
        with (
            patch.object(settings, "k8pilot_read_only", True),
            patch.dict(monitor_settings, auto_heal_enabled=True, scan_interval_seconds=30),
            patch.dict(app.dependency_overrides, {get_db: lambda: db}),
            patch("app.main.settings", k8pilot_api_token=SecretStr("")),
            patch("app.main.record_audit_log"),
        ):
            self.assertEqual((await api.post("/api/incidents/17/heal")).status_code, 403)
            db.execute.assert_not_awaited()
            for path in ("settings", "stats"):
                self.assertFalse((await api.get(f"/api/incidents/{path}")).json()["auto_heal_enabled"])
            response = await api.post(
                "/api/incidents/settings", json={"auto_heal_enabled": True, "scan_interval_seconds": 5}
            )
            self.assertEqual(response.status_code, 403)
            self.assertEqual(monitor_settings["scan_interval_seconds"], 30)
            change = await api.post("/api/incidents/settings", json={"k8pilot_read_only": False})
            self.assertEqual(change.status_code, 422)
            allowed = await api.post(
                "/api/incidents/settings", json={"auto_heal_enabled": False, "scan_interval_seconds": 7}
            )
            self.assertEqual(allowed.json()["scan_interval_seconds"], 7)

    async def test_legacy_system_incident_is_review_only_even_before_a_rescan(self):
        incident = ClusterIncident(
            id=17,
            status="open",
            namespace="kube-system",
            details={
                "cluster_id": "old-cluster",
                "pod_uid": "pod-uid",
                "pod_name": "agent",
                "recommended_action": "delete_pod",
                "action_payload": {"action": "delete_pod", "namespace": "default"},
            },
        )
        result = Mock()
        result.scalars.return_value.all.return_value = [incident]
        result.scalar_one_or_none.return_value = incident
        db = SimpleNamespace(execute=AsyncMock(return_value=result))
        with (
            patch.dict(app.dependency_overrides, {get_db: lambda: db}),
            patch("app.main.settings", k8pilot_api_token=SecretStr("")),
            patch("app.core.monitor.is_k8s_available", return_value=False) as cluster,
        ):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as api:
                listed = await api.get("/api/incidents")
                for initiator in ("user", "auto_heal_agent"):
                    with self.subTest(initiator=initiator):
                        response = await api.post("/api/incidents/17/heal", json={"initiated_by": initiator})
                        self.assertEqual(response.status_code, 409)
                        self.assertIn("protected namespace", response.json()["detail"])

        cluster.assert_not_called()
        self.assertEqual(listed.status_code, 200)
        details = listed.json()[0]["details"]
        self.assertEqual(details["recommended_action"], "review_namespace")
        self.assertEqual(details["action_payload"], {})
        self.assertEqual(incident.details["recommended_action"], "delete_pod")

    async def test_dismiss_records_a_serializable_utc_timestamp(self):
        incident = ClusterIncident(id=17, status="open", details={"message": "Existing detail"})
        db = SimpleNamespace(
            execute=AsyncMock(return_value=Mock(scalar_one_or_none=Mock(return_value=incident))),
            commit=AsyncMock(side_effect=lambda: json.dumps(incident.details)),
        )

        await dismiss_incident(17, db)

        self.assertEqual(incident.status, "dismissed")
        self.assertEqual(incident.details["message"], "Existing detail")
        self.assertEqual(datetime.fromisoformat(incident.details["dismissed_at"]).tzinfo, UTC)
        db.commit.assert_awaited_once()

    async def test_dismiss_missing_incident_returns_not_found(self):
        db = SimpleNamespace(
            execute=AsyncMock(return_value=Mock(scalar_one_or_none=Mock(return_value=None))),
            commit=AsyncMock(),
        )

        with self.assertRaises(HTTPException) as raised:
            await dismiss_incident(17, db)

        self.assertEqual(raised.exception.status_code, 404)
        db.commit.assert_not_awaited()

    async def test_reading_settings_reports_webhook_presence_only(self):
        with patch("app.api.incidents.settings", incident_webhook_url=SecretStr("https://example.test/")):
            response = await get_monitor_settings()

        self.assertTrue(response["webhook_configured"])
        self.assertNotIn("webhook_url", response)

    def test_api_cannot_change_webhook_destination(self):
        with self.assertRaises(ValidationError):
            MonitorSettingsUpdate.model_validate({"webhook_url": "https://example.test/"})

    def test_webhook_configuration_requires_https(self):
        with self.assertRaises(ValidationError):
            Settings(incident_webhook_url=SecretStr("http://example.test/"))

    async def test_configured_api_token_is_required_for_incident_settings(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://localhost",
        ) as http_client:
            with patch("app.main.settings", k8pilot_api_token=SecretStr("test-token")):
                rejected = await http_client.get("/api/incidents/settings")
                accepted = await http_client.get(
                    "/api/incidents/settings",
                    headers={"Authorization": "Bearer test-token"},
                )

        self.assertEqual(rejected.status_code, 401)
        self.assertEqual(accepted.status_code, 200)
