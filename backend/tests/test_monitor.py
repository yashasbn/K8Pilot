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

    async def test_accepted_pod_deletion_stays_open_until_manually_reviewed(self):
        source = kube_client()
        db, incident = self._heal_db(source)
        with (
            patch("app.core.monitor.record_audit_log", new_callable=AsyncMock) as audit,
            patch("app.core.monitor.send_webhook_notification", new_callable=AsyncMock) as webhook,
        ):
            result = await execute_self_healing(db, 17, v1=source)

        kwargs = source.delete_namespaced_pod.call_args.kwargs
        self.assertEqual(kwargs["name"], "test-pod")
        self.assertEqual(kwargs["body"].preconditions.uid, "pod-uid")
        self.assertFalse(result["resolved"])
        self.assertEqual(incident.status, "open")
        self.assertIn("verify", result["message"].lower())
        self.assertIn("remediation_requested_at", incident.details)
        self.assertNotIn("resolution_note", incident.details)
        self.assertEqual(audit.await_args.kwargs["status"], "success")
        self.assertNotEqual(webhook.await_args.kwargs["severity"], "resolved")

    async def test_failed_heal_does_not_mark_incident_resolved_or_requested(self):
        source = kube_client()
        source.delete_namespaced_pod.side_effect = client.exceptions.ApiException(status=403, reason="Forbidden")
        db, incident = self._heal_db(source)
        with (
            patch("app.core.monitor.record_audit_log", new_callable=AsyncMock) as audit,
            patch("app.core.monitor.send_webhook_notification", new_callable=AsyncMock) as webhook,
            self.assertRaises(RuntimeError),
        ):
            await execute_self_healing(db, 17, v1=source)
        self.assertEqual(incident.status, "open")
        self.assertNotIn("remediation_requested_at", incident.details)
        self.assertEqual(audit.await_args.kwargs["status"], "failed")
        webhook.assert_not_awaited()

    async def test_accepted_workload_restart_also_remains_open(self):
        source = kube_client()
        db, incident = self._heal_db(source)
        incident.details.update(
            {
                "recommended_action": "restart",
                "resource_kind": "Deployment",
                "resource_name": "worker",
                "controller": {"kind": "Deployment", "name": "worker", "uid": "deployment-uid"},
            }
        )
        apps = Mock()
        with (
            patch("app.core.monitor.client.AppsV1Api", return_value=apps),
            patch("app.core.monitor.record_audit_log", new_callable=AsyncMock),
            patch("app.core.monitor.send_webhook_notification", new_callable=AsyncMock),
        ):
            result = await execute_self_healing(db, 17, initiated_by="auto_heal_agent", v1=source)
        self.assertEqual(apps.patch_namespaced_deployment.call_args.kwargs["body"]["metadata"]["uid"], "deployment-uid")
        self.assertEqual(incident.status, "open")
        self.assertFalse(result["resolved"])
        self.assertEqual(incident.details["remediation_requested_by"], "auto_heal_agent")

    async def test_scan_deduplicates_an_unverified_remediation_for_the_same_pod(self):
        source = kube_client()
        db, incident = self._heal_db(source)
        incident.details.update({"reason": "CrashLoopBackOff", "remediation_requested_at": "2026-01-01T00:00:00+00:00"})
        heal, webhook = await self._scan_crash_loop(db, incident, source, None, "test-pod", uid="pod-uid")
        self.assertEqual(incident.status, "open")
        self.assertEqual(incident.details["message"], "still failing")
        self.assertIn("remediation_requested_at", incident.details)
        db.add.assert_not_called()
        webhook.assert_not_awaited()
        heal.assert_not_awaited()

    async def test_replacement_pod_is_reported_without_repeating_pending_remediation(self):
        for kind, previous, replacement in (
            ("ReplicaSet", "shop-api-old", "shop-api-new"),
            ("StatefulSet", "worker", "worker"),
            ("DaemonSet", "agent", "agent"),
            ("Job", "batch", "batch"),
            (None, "test-pod", "test-pod"),
        ):
            with self.subTest(kind=kind):
                source = kube_client()
                db, incident = self._heal_db(source)
                incident.details.update(
                    reason="Evicted",
                    resource_kind="Pod",
                    resource_name="test-pod",
                    controller={"kind": kind, "name": previous, "uid": previous} if kind else None,
                    remediation_requested_at="2026-01-01T00:00:00+00:00",
                )
                heal, webhook = await self._scan_crash_loop(db, incident, source, kind, replacement)
                new_incident = db.add.call_args.args[0]
                self.assertEqual(new_incident.details["pod_uid"], "replacement-uid")
                self.assertEqual(new_incident.status, "open")
                self.assertNotIn("remediation_requested_at", new_incident.details)
                webhook.assert_awaited_once()
                heal.assert_not_awaited()

    async def test_auto_healing_is_not_blocked_by_unrelated_or_unremediated_incidents(self):
        for change in (
            {"cluster_id": "other-cluster"},
            {"controller": {"kind": "ReplicaSet", "name": "other-old", "uid": "other-uid"}},
            {"controller": {"kind": "StatefulSet", "name": "shop-api", "uid": "other-uid"}},
            {"remediation_requested_at": None},
        ):
            with self.subTest(change=change):
                source = kube_client()
                db, incident = self._heal_db(source)
                incident.details.update(
                    controller={"kind": "ReplicaSet", "name": "shop-api-old", "uid": "old-uid"},
                    remediation_requested_at="2026-01-01T00:00:00+00:00",
                )
                incident.details.update(change)
                heal, _ = await self._scan_crash_loop(db, incident, source, "ReplicaSet", "shop-api-new")
                heal.assert_awaited_once()

    async def _scan_crash_loop(self, db, incident, source, kind, name, *, uid="replacement-uid"):
        refs = [SimpleNamespace(controller=True, kind=kind, name=name, uid=name)] if kind else []
        waiting = SimpleNamespace(reason="CrashLoopBackOff", message="still failing")
        status = SimpleNamespace(
            name="worker", restart_count=4, state=SimpleNamespace(waiting=waiting, terminated=None)
        )
        pod = SimpleNamespace(
            metadata=SimpleNamespace(
                namespace="default", name="new-pod" if kind else name, uid=uid, owner_references=refs
            ),
            status=SimpleNamespace(phase="Running", container_statuses=[status]),
        )
        source.list_pod_for_all_namespaces.return_value.items = [pod]
        db.execute.return_value = Mock(scalars=Mock(return_value=Mock(all=Mock(return_value=[incident]))))
        db.add = Mock()
        db.flush = AsyncMock()
        with (
            patch("app.core.monitor.is_k8s_available", return_value=True),
            patch("app.core.monitor.get_k8s_client", return_value=source),
            patch.dict("app.core.monitor.monitor_settings", {"auto_heal_enabled": True}),
            patch("app.core.monitor.send_webhook_notification", new_callable=AsyncMock) as webhook,
            patch("app.core.monitor.execute_self_healing", new_callable=AsyncMock) as heal,
        ):
            anomalies = await scan_cluster_for_anomalies(db)
        self.assertEqual(len(anomalies), 1)
        return heal, webhook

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
