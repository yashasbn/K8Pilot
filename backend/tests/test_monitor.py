import asyncio
import threading
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException
from kubernetes import client

from app.api.incidents import trigger_scan
from app.core.config import settings
from app.core.kubernetes import cluster_identity
from app.core.monitor import (
    ClusterHealConflict,
    ClusterScanError,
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
    async def test_read_only_scans_still_record_and_notify_without_automatic_healing(self):
        source = kube_client()
        db, incident = self._heal_db(source)
        with patch.object(settings, "k8pilot_read_only", True):
            heal, webhook = await self._scan_crash_loop(db, incident, source, "ReplicaSet", "shop-api-new")
        db.add.assert_called_once()
        webhook.assert_awaited_once()
        heal.assert_not_awaited()
        db.commit.assert_awaited_once()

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

    async def test_automatic_heal_never_deletes_a_standalone_pod(self):
        for action in ("delete_pod", "restart"):
            with self.subTest(action=action):
                source = kube_client()
                db, incident = self._heal_db(source)
                incident.details.update(action_payload={"kind": "Pod", "action": action}, pod_resource_version="23")
                with (
                    patch("app.core.monitor.record_audit_log", new_callable=AsyncMock),
                    patch("app.core.monitor.send_webhook_notification", new_callable=AsyncMock),
                    self.assertRaises(ClusterHealConflict),
                ):
                    await execute_self_healing(db, 17, initiated_by="auto_heal_agent", v1=source)
                source.delete_namespaced_pod.assert_not_called()
                self.assertNotIn("remediation_requested_at", incident.details)

    async def test_automatic_deletion_requires_a_live_matching_controller_and_unchanged_pod(self):
        source = kube_client()
        db, incident = self._heal_db(source)
        incident.details["controller"] = {"kind": "ReplicaSet", "name": "worker-rs", "uid": "rs-uid"}
        apps = Mock()
        owner = apps.read_namespaced_replica_set.return_value
        with (
            patch("app.core.monitor.client.AppsV1Api", return_value=apps),
            patch("app.core.monitor.record_audit_log", new_callable=AsyncMock),
            patch("app.core.monitor.send_webhook_notification", new_callable=AsyncMock),
        ):
            for version, uid, deleting, replicas in (
                (None, "rs-uid", None, 1),
                ("23", "other-uid", None, 1),
                ("23", "rs-uid", datetime.now(UTC), 1),
                ("23", "rs-uid", None, 0),
            ):
                with self.subTest(version=version, uid=uid, deleting=deleting, replicas=replicas):
                    incident.details["pod_resource_version"] = version
                    owner.metadata = client.V1ObjectMeta(uid=uid, deletion_timestamp=deleting)
                    owner.spec.replicas = replicas
                    with self.assertRaises(ClusterHealConflict):
                        await execute_self_healing(db, 17, initiated_by="auto_heal_agent", v1=source)
            source.delete_namespaced_pod.assert_not_called()
            incident.details["pod_resource_version"] = "23"
            owner.metadata = client.V1ObjectMeta(uid="rs-uid")
            owner.spec.replicas = 1
            await execute_self_healing(db, 17, initiated_by="auto_heal_agent", v1=source)
        preconditions = source.delete_namespaced_pod.call_args.kwargs["body"].preconditions
        self.assertEqual(preconditions.uid, "pod-uid")
        self.assertEqual(preconditions.resource_version, "23")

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
                "controller": {"kind": "ReplicaSet", "name": "worker-old", "uid": "old-rs"},
            }
        )
        apps = Mock()
        apps.read_namespaced_replica_set.return_value.metadata = SimpleNamespace(
            uid="old-rs",
            owner_references=[SimpleNamespace(controller=True, kind="Deployment", name="worker", uid="deployment-uid")],
        )
        apps.patch_namespaced_deployment.return_value.metadata = client.V1ObjectMeta(uid="deployment-uid", generation=5)
        with (
            patch("app.core.monitor.client.AppsV1Api", return_value=apps),
            patch("app.core.monitor.record_audit_log", new_callable=AsyncMock),
            patch("app.core.monitor.send_webhook_notification", new_callable=AsyncMock),
        ):
            result = await execute_self_healing(db, 17, initiated_by="auto_heal_agent", v1=source)
        body = apps.patch_namespaced_deployment.call_args.kwargs["body"]
        self.assertEqual(body["metadata"]["uid"], "deployment-uid")
        self.assertEqual(incident.status, "open")
        self.assertFalse(result["resolved"])
        self.assertEqual(incident.details["remediation_requested_by"], "auto_heal_agent")
        rollout = incident.details["remediation_rollout"]
        self.assertEqual(rollout["uid"], "deployment-uid")
        self.assertEqual(rollout["generation"], 5)
        annotations = body["spec"]["template"]["metadata"]["annotations"]
        self.assertEqual(rollout["restarted_at"], annotations["kubectl.kubernetes.io/restartedAt"])

    async def test_later_scan_resolves_only_verified_rollouts_even_with_auto_heal_off(self):
        for kind in ("Deployment", "StatefulSet", "DaemonSet"):
            with self.subTest(kind=kind):
                case = self._pending_rollout(kind)
                webhook = await self._scan_rollout(case)
                self.assertEqual(case.incident.status, "resolved")
                self.assertIn(f"{kind}/worker", case.incident.details["resolution_note"])
                self.assertEqual(datetime.fromisoformat(case.incident.details["healed_at"]).tzinfo, UTC)
                self.assertIn("remediation_requested_at", case.incident.details)
                self.assertEqual(webhook.await_args.kwargs["severity"], "resolved")

    async def test_rollout_needs_stable_replacements_and_the_exact_healthy_revision(self):
        case = self._pending_rollout("Deployment")
        for obj, field, value in (
            (case.source.list_pod_for_all_namespaces.return_value, "items", []),
            (case.pod.metadata, "uid", "pod-uid"),
            (case.pod.metadata, "annotations", {}),
            (case.pod.metadata, "deletion_timestamp", datetime.now(UTC)),
            (case.pod.status.conditions[0], "status", "False"),
            (case.pod.status.conditions[0], "last_transition_time", datetime.now(UTC)),
            (case.apps.read_namespaced_replica_set.return_value.metadata, "owner_references", []),
            (case.workload.metadata, "uid", "different-workload"),
            (case.workload.metadata, "generation", 6),
            (case.workload.status, "observed_generation", 4),
            (case.workload.status, "available_replicas", 0),
            (case.workload.spec, "replicas", 2),
            (case.db.scalar, "return_value", None),  # Request changed or was dismissed during verification.
        ):
            with self.subTest(field=field, value=value):
                original = getattr(obj, field)
                try:
                    setattr(obj, field, value)
                    webhook = await self._scan_rollout(case)
                finally:
                    setattr(obj, field, original)
                self.assertEqual(case.incident.status, "open")
                self.assertNotIn("resolution_note", case.incident.details)
                webhook.assert_not_awaited()

    async def test_unverifiable_rollouts_do_not_interrupt_scans(self):
        incomplete = self._pending_rollout("DaemonSet")
        del incomplete.incident.details["remediation_rollout"]["generation"]
        replaced = self._pending_rollout("Deployment")
        replaced.apps.read_namespaced_replica_set.return_value.metadata.uid = "different-rs"
        forbidden = self._pending_rollout("StatefulSet")
        forbidden.apps.read_namespaced_stateful_set.side_effect = client.exceptions.ApiException(status=403)
        for case in (incomplete, replaced, forbidden):
            with self.subTest(kind=case.incident.details["resource_kind"]):
                with self.assertLogs("k8pilot.monitor", level="WARNING"):
                    webhook = await self._scan_rollout(case)
                self.assertEqual(case.incident.status, "open")
                webhook.assert_not_awaited()

    def _pending_rollout(self, kind):
        source = kube_client()
        db, incident = self._heal_db(source)
        restarted_at = "2026-01-01T00:00:00Z"
        target = {"kind": kind, "name": "worker", "uid": "worker-uid"}
        incident.details.update(
            recommended_action="restart",
            resource_kind=kind,
            resource_name="worker",
            remediation_requested_at=restarted_at,
            remediation_rollout={**target, "generation": 5, "restarted_at": restarted_at},
        )
        db.execute.return_value.scalars.return_value.all.return_value = [incident]
        db.scalar = AsyncMock(return_value=incident)
        apps = Mock()
        owner = SimpleNamespace(controller=True, **target)
        workload = SimpleNamespace(
            metadata=client.V1ObjectMeta(uid="worker-uid", generation=5),
            spec=SimpleNamespace(replicas=1, paused=False),
            status=client.V1DeploymentStatus(
                observed_generation=5, replicas=1, updated_replicas=1, ready_replicas=1, available_replicas=1
            ),
        )
        if kind == "Deployment":
            apps.read_namespaced_deployment.return_value = workload
            apps.read_namespaced_replica_set.return_value.metadata = client.V1ObjectMeta(
                uid="rs-uid", owner_references=[owner]
            )
            owner = SimpleNamespace(controller=True, kind="ReplicaSet", name="worker-new", uid="rs-uid")
        elif kind == "StatefulSet":
            workload.status = client.V1StatefulSetStatus(
                observed_generation=5,
                replicas=1,
                updated_replicas=1,
                ready_replicas=1,
                available_replicas=1,
                current_revision="new",
                update_revision="new",
            )
            apps.read_namespaced_stateful_set.return_value = workload
        else:
            workload.status = client.V1DaemonSetStatus(
                observed_generation=5,
                desired_number_scheduled=1,
                current_number_scheduled=1,
                updated_number_scheduled=1,
                number_ready=1,
                number_available=1,
                number_misscheduled=0,
            )
            apps.read_namespaced_daemon_set.return_value = workload
        ready = client.V1PodCondition(
            type="Ready", status="True", last_transition_time=datetime.now(UTC) - timedelta(minutes=1)
        )
        pod = client.V1Pod(
            metadata=client.V1ObjectMeta(
                namespace="default",
                name="worker-new-1",
                uid="replacement-uid",
                owner_references=[owner],
                annotations={"kubectl.kubernetes.io/restartedAt": restarted_at},
            ),
            status=client.V1PodStatus(phase="Running", conditions=[ready]),
        )
        source.list_pod_for_all_namespaces.return_value.items = [pod]
        return SimpleNamespace(db=db, incident=incident, source=source, apps=apps, workload=workload, pod=pod)

    async def _scan_rollout(self, case):
        with (
            patch("app.core.monitor.is_k8s_available", return_value=True),
            patch("app.core.monitor.get_k8s_client", return_value=case.source),
            patch("app.core.monitor.client.AppsV1Api", return_value=case.apps),
            patch.dict("app.core.monitor.monitor_settings", {"auto_heal_enabled": False}),
            patch("app.core.monitor.send_webhook_notification", new_callable=AsyncMock) as webhook,
        ):
            self.assertEqual(await scan_cluster_for_anomalies(case.db), [])
        return webhook

    async def test_scan_deduplicates_an_unverified_remediation_for_the_same_pod(self):
        source = kube_client()
        db, incident = self._heal_db(source)
        incident.details.update({"reason": "CrashLoopBackOff", "remediation_requested_at": "2026-01-01T00:00:00+00:00"})
        heal, webhook = await self._scan_crash_loop(db, incident, source, None, "test-pod", uid="pod-uid")
        self.assertEqual(incident.status, "open")
        self.assertEqual(incident.details["message"], "still failing")
        self.assertEqual(incident.details["recommended_action"], "review_pod")
        self.assertEqual(incident.details["action_payload"], {})
        self.assertIn("remediation_requested_at", incident.details)
        db.add.assert_not_called()
        webhook.assert_not_awaited()
        heal.assert_not_awaited()

    async def test_scan_reports_unmanaged_pods_for_review_without_auto_healing(self):
        for phase, waiting_reason, refs in (
            ("Running", "CrashLoopBackOff", []),
            ("Pending", "ImagePullBackOff", []),
            ("Failed", None, []),
            ("Unknown", None, [SimpleNamespace(controller=False, kind="ReplicaSet", name="old", uid="rs-uid")]),
            ("Failed", None, [SimpleNamespace(controller=True, kind="Job", name="batch", uid="job-uid")]),
            ("Failed", None, [SimpleNamespace(controller=True, kind="ReplicaSet", name="worker", uid=None)]),
        ):
            with self.subTest(phase=phase, refs=refs):
                source = kube_client()
                db, incident = self._heal_db(source)
                statuses = []
                if waiting_reason:
                    state = client.V1ContainerState(waiting=client.V1ContainerStateWaiting(reason=waiting_reason))
                    statuses.append(SimpleNamespace(name="worker", restart_count=0, state=state))
                pod = client.V1Pod(
                    metadata=client.V1ObjectMeta(
                        name="standalone",
                        namespace="default",
                        uid="other-uid",
                        resource_version="23",
                        owner_references=refs,
                    ),
                    status=client.V1PodStatus(phase=phase, container_statuses=statuses),
                )
                heal, webhook = await self._scan_pod(db, incident, source, pod)
                heal.assert_not_awaited()
                webhook.assert_awaited_once()
                saved = db.add.call_args.args[0]
                self.assertEqual(saved.status, "open")
                self.assertEqual(saved.details["recommended_action"], "review_pod")
                self.assertFalse(saved.details["action_payload"])
                self.assertNotIn("remediation_requested_at", saved.details)
                db.execute.return_value.scalar_one_or_none.return_value = saved
                with self.assertRaises(ClusterHealConflict):
                    await execute_self_healing(db, saved.id, v1=source)
                source.delete_namespaced_pod.assert_not_called()

    async def test_system_namespace_failures_are_reported_without_restarting_managed_workloads(self):
        for namespace in ("kube-system", "kube-public", "kube-node-lease"):
            with self.subTest(namespace=namespace):
                source = kube_client()
                db, incident = self._heal_db(source)
                heal, webhook = await self._scan_crash_loop(
                    db, incident, source, "DaemonSet", "agent", namespace=namespace
                )

                heal.assert_not_awaited()
                webhook.assert_awaited_once()
                self.assertEqual(webhook.await_args.kwargs["namespace"], namespace)
                saved = db.add.call_args.args[0]
                self.assertEqual(saved.status, "open")
                self.assertEqual(saved.details["reason"], "CrashLoopBackOff")
                self.assertEqual(saved.details["recommended_action"], "review_namespace")
                self.assertEqual(saved.details["action_payload"], {})
                self.assertNotIn("remediation_requested_at", saved.details)

    async def test_rescan_retires_a_protected_pod_deletion_without_losing_request_history(self):
        source = kube_client()
        db, incident = self._heal_db(source)
        incident.namespace = "kube-system"
        incident.details.update(
            reason="Failed",
            action_payload={"action": "delete_pod", "name": "test-pod"},
            remediation_requested_at="2026-01-01T00:00:00Z",
        )
        pod = client.V1Pod(
            metadata=client.V1ObjectMeta(
                name="test-pod",
                namespace=incident.namespace,
                uid="pod-uid",
                owner_references=[SimpleNamespace(controller=True, kind="ReplicaSet", name="worker-rs", uid="rs-uid")],
            ),
            status=client.V1PodStatus(phase="Failed"),
        )
        heal, webhook = await self._scan_pod(db, incident, source, pod)

        db.add.assert_not_called()
        webhook.assert_not_awaited()
        heal.assert_not_awaited()
        self.assertEqual(incident.details["recommended_action"], "review_namespace")
        self.assertEqual(incident.details["action_payload"], {})
        self.assertEqual(incident.details["remediation_requested_at"], "2026-01-01T00:00:00Z")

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

    async def _scan_crash_loop(self, db, incident, source, kind, name, *, uid="replacement-uid", namespace="default"):
        refs = [SimpleNamespace(controller=True, kind=kind, name=name, uid=name)] if kind else []
        waiting = SimpleNamespace(reason="CrashLoopBackOff", message="still failing")
        status = SimpleNamespace(
            name="worker", restart_count=4, state=SimpleNamespace(waiting=waiting, terminated=None)
        )
        pod = SimpleNamespace(
            metadata=SimpleNamespace(
                namespace=namespace,
                name="new-pod" if kind else name,
                uid=uid,
                resource_version="23",
                owner_references=refs,
            ),
            status=SimpleNamespace(phase="Running", container_statuses=[status]),
        )
        return await self._scan_pod(db, incident, source, pod)

    async def _scan_pod(self, db, incident, source, pod):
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
                "cluster_id": cluster_identity(source),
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
