import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

from app.api.incidents import trigger_scan
from app.core.monitor import ClusterScanError, scan_cluster_for_anomalies


class MonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_cluster_scan_does_not_block_event_loop(self):
        started = threading.Event()
        release = threading.Event()

        def list_pods(**kwargs):
            started.set()
            if not release.wait(5):
                raise TimeoutError("test timed out")
            return SimpleNamespace(items=[])

        client = SimpleNamespace(list_pod_for_all_namespaces=Mock(side_effect=list_pods))
        db = SimpleNamespace(commit=AsyncMock())
        with patch("app.core.monitor.is_k8s_available", return_value=True), \
             patch("app.core.monitor.get_k8s_client", return_value=client):
            task = asyncio.create_task(scan_cluster_for_anomalies(db))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                self.assertFalse(task.done())
            finally:
                release.set()
            self.assertEqual(await asyncio.wait_for(task, 2), [])

        client.list_pod_for_all_namespaces.assert_called_once_with(_request_timeout=(3, 10))
        db.commit.assert_awaited_once()

    async def test_scan_failure_is_reported(self):
        client = SimpleNamespace(list_pod_for_all_namespaces=Mock(side_effect=TimeoutError("unreachable")))
        with patch("app.core.monitor.is_k8s_available", return_value=True), \
             patch("app.core.monitor.get_k8s_client", return_value=client), \
             self.assertLogs("k8pilot.monitor", level="ERROR"):
            with self.assertRaises(ClusterScanError):
                await scan_cluster_for_anomalies(Mock())

    async def test_manual_scan_returns_unavailable_without_cluster(self):
        with patch("app.core.monitor.is_k8s_available", return_value=False):
            with self.assertRaises(HTTPException) as raised:
                await trigger_scan(Mock())
        self.assertEqual(raised.exception.status_code, 503)
