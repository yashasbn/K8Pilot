import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException
from kubernetes import client

from app.api.incidents import trigger_scan
from app.core.monitor import (
    ClusterHealConflict,
    ClusterScanError,
    _cluster_identity,
    execute_self_healing,
    scan_cluster_for_anomalies,
)


def kube_client(host="https://cluster.test"):
    configuration = client.Configuration(host=host)
    return SimpleNamespace(
        api_client=SimpleNamespace(configuration=configuration),
        list_pod_for_all_namespaces=Mock(),
        delete_namespaced_pod=Mock(),
    )


class MonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_cluster_scan_does_not_block_event_loop(self):
        started = threading.Event()
        release = threading.Event()

        def list_pods(**kwargs):
            started.set()
            if not release.wait(5):
                raise TimeoutError("test timed out")
            return SimpleNamespace(items=[])

        client = kube_client()
        client.list_pod_for_all_namespaces.side_effect = list_pods
        db = SimpleNamespace(commit=AsyncMock())
        with (
            patch("app.core.monitor.is_k8s_available", return_value=True),
            patch("app.core.monitor.get_k8s_client", return_value=client),
        ):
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
        client = kube_client()
        client.list_pod_for_all_namespaces.side_effect = TimeoutError("unreachable")
        with (
            patch("app.core.monitor.is_k8s_available", return_value=True),
            patch("app.core.monitor.get_k8s_client", return_value=client),
            self.assertLogs("k8pilot.monitor", level="ERROR"),
        ):
            with self.assertRaises(ClusterScanError):
                await scan_cluster_for_anomalies(Mock())

    async def test_manual_scan_returns_unavailable_without_cluster(self):
        with patch("app.core.monitor.is_k8s_available", return_value=False):
            with self.assertRaises(HTTPException) as raised:
                await trigger_scan(Mock())
        self.assertEqual(raised.exception.status_code, 503)

    async def test_heal_refuses_a_different_cluster(self):
        source = kube_client()
        current = kube_client("https://other-cluster.test")
        db, _ = self._heal_db(source)
        with self.assertRaises(ClusterHealConflict):
            await execute_self_healing(db, 17, v1=current)
        current.delete_namespaced_pod.assert_not_called()

    async def test_heal_refuses_an_incident_without_a_target_name(self):
        source = kube_client()
        db, incident = self._heal_db(source)
        del incident.details["pod_name"]
        with self.assertRaises(ClusterHealConflict):
            await execute_self_healing(db, 17, v1=source)
        source.delete_namespaced_pod.assert_not_called()

    async def test_pod_deletion_is_guarded_by_the_recorded_uid(self):
        source = kube_client()
        db, incident = self._heal_db(source)
        with (
            patch("app.core.monitor.record_audit_log", new_callable=AsyncMock),
            patch("app.core.monitor.send_webhook_notification", new_callable=AsyncMock),
        ):
            result = await execute_self_healing(db, 17, v1=source)

        kwargs = source.delete_namespaced_pod.call_args.kwargs
        self.assertEqual(kwargs["name"], "test-pod")
        self.assertEqual(kwargs["body"].preconditions.uid, "pod-uid")
        self.assertTrue(result["resolved"])
        self.assertEqual(incident.status, "resolved")

    def _heal_db(self, source):
        incident = SimpleNamespace(
            id=17,
            title="Example",
            status="open",
            namespace="default",
            details={
                "cluster_id": _cluster_identity(source),
                "pod_uid": "pod-uid",
                "pod_name": "test-pod",
                "recommended_action": "delete_pod",
            },
        )
        return (
            SimpleNamespace(
                execute=AsyncMock(return_value=Mock(scalar_one_or_none=Mock(return_value=incident))),
                commit=AsyncMock(),
            ),
            incident,
        )
