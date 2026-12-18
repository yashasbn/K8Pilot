import json
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import HTTPException
from pydantic import SecretStr, ValidationError

from app.api.incidents import MonitorSettingsUpdate, dismiss_incident, get_monitor_settings
from app.core.config import Settings
from app.main import app
from app.models.audit import ClusterIncident


class IncidentTests(unittest.IsolatedAsyncioTestCase):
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
