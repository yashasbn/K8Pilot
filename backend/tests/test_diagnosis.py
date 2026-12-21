import unittest
from unittest.mock import patch

from kubernetes import client

from app.core.agent import investigate_target, tool_get_pod_status, tool_get_pvc_status


@patch("app.core.agent.is_k8s_available", return_value=True)
@patch("app.core.agent.get_k8s_client")
class ResourceEvidenceTests(unittest.TestCase):
    def test_previous_oom_uses_named_container_not_sidecar_or_exit_code(self, get_client, _available):
        def container(name, limit):
            return client.V1Container(name=name, resources=client.V1ResourceRequirements(limits={"memory": limit}))

        def status(name, reason):
            return client.V1ContainerStatus(
                name=name,
                image="example",
                image_id="image-id",
                ready=False,
                restart_count=1,
                state=client.V1ContainerState(waiting=client.V1ContainerStateWaiting(reason="CrashLoopBackOff")),
                last_state=client.V1ContainerState(
                    terminated=client.V1ContainerStateTerminated(exit_code=137, reason=reason)
                ),
            )

        pod = client.V1Pod(
            spec=client.V1PodSpec(containers=[container("proxy", "1Gi"), container("jobs", "96Mi")]),
            status=client.V1PodStatus(container_statuses=[status("jobs", "OOMKilled"), status("proxy", "Error")]),
        )
        get_client.return_value.read_namespaced_pod.return_value = pod
        (finding,) = tool_get_pod_status("batch")["findings"]
        self.assertIn("lastState.terminated.reason", finding["source"])
        self.assertIn("jobs", finding["observation"])
        self.assertIn("96Mi", finding["observation"])
        self.assertNotIn("1Gi", finding["observation"])
        self.assertIn("not prove", finding["caveat"])

        jobs = pod.status.container_statuses[0]
        jobs.state, jobs.last_state = jobs.last_state, None
        pod.spec.containers[1].resources = None
        (finding,) = tool_get_pod_status("batch")["findings"]
        self.assertIn("state.terminated.reason", finding["source"])
        self.assertIn("not set", finding["observation"])

    def test_unscheduled_pod_has_requests_even_without_container_statuses(self, get_client, _available):
        condition = client.V1PodCondition(
            type="PodScheduled", status="False", reason="Unschedulable", message="0/2 nodes: 2 Insufficient cpu."
        )
        pod = client.V1Pod(
            spec=client.V1PodSpec(
                containers=[
                    client.V1Container(
                        name="etl",
                        resources=client.V1ResourceRequirements(requests={"cpu": "850m"}, limits={"cpu": "2"}),
                    )
                ],
                init_containers=[
                    client.V1Container(name="load", resources=client.V1ResourceRequirements(requests={"cpu": "100k"}))
                ],
            ),
            status=client.V1PodStatus(phase="Pending", conditions=[condition]),
        )
        get_client.return_value.read_namespaced_pod.return_value = pod
        (finding,) = tool_get_pod_status("batch")["findings"]
        self.assertIn("etl=850m", finding["observation"])
        self.assertEqual(finding["kind"], "insufficient_cpu")
        self.assertIn("load=100k (100000 cores)", finding["observation"])
        self.assertNotIn("etl=2", finding["observation"])
        self.assertIn("allocatable", finding["caveat"])
        condition.message = "pod has unbound immediate PersistentVolumeClaims"
        self.assertFalse(tool_get_pod_status("batch").get("findings"))

    def test_waiting_container_findings_distinguish_configmap_and_pull_errors(self, get_client, _available):
        pod = client.V1Pod(
            spec=client.V1PodSpec(containers=[client.V1Container(name="worker", image="registry/app:bad")]),
            status=client.V1PodStatus(
                container_statuses=[
                    client.V1ContainerStatus(
                        name="worker",
                        image="registry/app:bad",
                        image_id="",
                        ready=False,
                        restart_count=0,
                        state=client.V1ContainerState(
                            waiting=client.V1ContainerStateWaiting(
                                reason="CreateContainerConfigError", message='configmap "settings-v2" not found'
                            )
                        ),
                    )
                ]
            ),
        )
        get_client.return_value.read_namespaced_pod.return_value = pod
        waiting = pod.status.container_statuses[0].state.waiting
        (finding,) = tool_get_pod_status("batch")["findings"]
        self.assertIn("settings-v2", finding["observation"])
        self.assertIn("state.waiting.message", finding["source"])
        waiting.message = 'key "token" not found in ConfigMap settings-v2'
        self.assertEqual(tool_get_pod_status("batch")["findings"], [])
        waiting.reason, waiting.message = "ErrImagePull", "manifest unknown: not found"
        (finding,) = tool_get_pod_status("batch")["findings"]
        self.assertIn("registry/app:bad", finding["observation"])
        self.assertIn("manifest or image reference not found", finding["observation"])
        self.assertIn("tag", finding["caveat"])
        waiting.message = "unauthorized: authentication required"
        (finding,) = tool_get_pod_status("batch")["findings"]
        self.assertIn("authentication", finding["observation"])
        self.assertNotIn("not found", finding["observation"])
        waiting.message = "denied: access forbidden"
        (finding,) = tool_get_pod_status("batch")["findings"]
        self.assertIn("access denied", finding["observation"])
        waiting.message = "unauthorized: manifest unknown"
        (finding,) = tool_get_pod_status("batch")["findings"]
        self.assertIn("not established", finding["observation"])
        waiting.message = "connection timed out"
        (finding,) = tool_get_pod_status("batch")["findings"]
        self.assertIn("network", finding["observation"])
        waiting.reason, waiting.message = "ImagePullBackOff", 'Back-off pulling image "registry/app:bad"'
        (finding,) = tool_get_pod_status("batch")["findings"]
        self.assertIn("not established", finding["observation"])

    def test_pvc_warning_requires_matching_class_pending_and_provision_failure(self, get_client, _available):
        v1 = get_client.return_value
        v1.read_namespaced_persistent_volume_claim.return_value = client.V1PersistentVolumeClaim(
            metadata=client.V1ObjectMeta(name="cache", uid="claim-uid"),
            spec=client.V1PersistentVolumeClaimSpec(access_modes=["ReadWriteOnce"], storage_class_name="fast-old"),
            status=client.V1PersistentVolumeClaimStatus(phase="Pending"),
        )
        event = client.CoreV1Event(
            involved_object=client.V1ObjectReference(uid="claim-uid"),
            metadata=client.V1ObjectMeta(name="warning"),
            reason="ProvisioningFailed",
            message='storageclass.storage.k8s.io "fast-old" not found',
        )
        v1.list_namespaced_event.return_value.items = [event]
        (finding,) = tool_get_pvc_status("cache", "dev")["findings"]
        self.assertIn("fast-old", finding["observation"])
        self.assertIn("historical", finding["caveat"])
        self.assertIn("involvedObject.uid=claim-uid", v1.list_namespaced_event.call_args.kwargs["field_selector"])
        event.message = 'storageclass.storage.k8s.io "different" not found'
        self.assertFalse(tool_get_pvc_status("cache", "dev")["findings"])
        event.message, event.reason = 'storageclass.storage.k8s.io "fast-old" not found', "Other"
        self.assertFalse(tool_get_pvc_status("cache", "dev")["findings"])
        event.reason = "ProvisioningFailed"
        v1.read_namespaced_persistent_volume_claim.return_value.status.phase = "Bound"
        self.assertFalse(tool_get_pvc_status("cache", "dev")["findings"])


class SelectorEvidenceTests(unittest.IsolatedAsyncioTestCase):
    @patch("app.core.agent.tool_get_pod_logs", return_value="")
    @patch("app.core.agent.tool_get_pod_events", return_value=[])
    @patch("app.core.agent.tool_get_pod_status", return_value={"phase": "Running"})
    @patch("app.core.agent.tool_get_service_status")
    async def test_only_compare_targeted_pods_and_preserve_selector_direction(self, service, _pod, _events, _logs):
        service.return_value = {
            "ready_endpoints": [],
            "selector": {"tier": "public", "track": "stable"},
            "pods": [
                {"name": "other", "labels": {"tier": "unrelated"}},
                {"name": "edge", "labels": {"tier": "internal"}},
            ],
        }

        async def investigate():
            steps = [
                step async for step in investigate_target("Compare Service/gateway with Pod/edge in namespace dev")
            ]
            return steps[-1]["evidence"]

        evidence = await investigate()
        self.assertIn("Service/gateway requires tier=public; Pod/edge has tier=internal", evidence)
        self.assertIn("Service/gateway requires track=stable; Pod/edge lacks label track", evidence)
        self.assertNotIn("Pod/other", evidence)
        steps = [step async for step in investigate_target("Compare Service/gateway with Pod/edge in namespace dev")]
        self.assertEqual(
            steps[-1]["selector_comparisons"],
            [
                {
                    "service": "gateway",
                    "pod": "edge",
                    "key": "tier",
                    "service_value": "public",
                    "pod_value": "internal",
                },
                {"service": "gateway", "pod": "edge", "key": "track", "service_value": "stable", "pod_value": None},
            ],
        )
        service.return_value["pods"][1]["labels"] = {"tier": "public", "track": "stable"}
        self.assertNotIn("Service/gateway requires", await investigate())

    @patch("app.core.agent.tool_get_pod_logs", return_value="")
    @patch("app.core.agent.tool_get_pod_events", return_value=[])
    @patch("app.core.agent.tool_get_pod_status")
    async def test_cpu_scheduling_metadata_comes_only_from_inspected_findings(self, status, _events, _logs):
        status.return_value = {"phase": "Pending", "findings": [{"kind": "insufficient_cpu"}]}
        steps = [step async for step in investigate_target("Pod/batch in namespace dev")]
        self.assertEqual(steps[-1]["cpu_scheduling_pods"], ["batch"])
        self.assertTrue(steps[-1]["evidence"].startswith("Target namespace: dev (use -n dev"))
        status.return_value["findings"] = []
        steps = [step async for step in investigate_target("Pod/batch in namespace dev")]
        self.assertEqual(steps[-1]["cpu_scheduling_pods"], [])
