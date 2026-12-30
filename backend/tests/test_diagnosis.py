import json
import shutil
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from kubernetes import client
from pydantic import SecretStr

from app.api.ai import AnalyzeRequest, stream_chat
from app.core.agent import (
    investigate_target,
    stream_gemini_tokens,
    stream_ollama_tokens,
    tool_get_pod_status,
    tool_get_pvc_status,
)
from app.core.diagnosis import resource_findings, selector_findings, storage_findings
from app.main import app
from evals.commands import check_kubectl_syntax


@patch("app.core.agent.is_k8s_available", return_value=True)
@patch("app.core.agent.get_k8s_client")
class ResourceEvidenceTests(unittest.TestCase):
    def test_previous_oom_uses_named_container_not_sidecar_or_exit_code(self, get_client, _available):
        def container(name, limit):
            return client.V1Container(
                name=name,
                resources=client.V1ResourceRequirements(limits={"memory": limit}, requests={"memory": "64Mi"}),
            )

        started = datetime(2026, 1, 1, tzinfo=UTC)

        def status(name, reason):
            return client.V1ContainerStatus(
                name=name,
                image="example",
                image_id="image-id",
                ready=False,
                restart_count=1,
                state=client.V1ContainerState(waiting=client.V1ContainerStateWaiting(reason="CrashLoopBackOff")),
                last_state=client.V1ContainerState(
                    terminated=client.V1ContainerStateTerminated(
                        exit_code=137,
                        reason=reason,
                        started_at=started,
                        finished_at=started + timedelta(seconds=42),
                    )
                ),
            )

        pod = client.V1Pod(
            spec=client.V1PodSpec(containers=[container("proxy", "1Gi"), container("jobs", "96Mi")]),
            status=client.V1PodStatus(container_statuses=[status("jobs", "OOMKilled"), status("proxy", "Error")]),
        )
        get_client.return_value.read_namespaced_pod.return_value = pod
        (finding,) = tool_get_pod_status("batch")["findings"]
        self.assertIn("lastState.terminated", finding["source"])
        self.assertEqual(
            finding["observation"],
            "Container jobs: previous termination OOMKilled (exit code 137, after running 42s); "
            "current memory limit 96Mi, request 64Mi.",
        )
        self.assertEqual(finding["kind"], "oom_killed")
        self.assertIn("does not establish whether", finding["caveat"])
        self.assertIn("may differ from the limit", finding["caveat"])
        self.assertIn("kubectl top shows only current usage", finding["caveat"])
        self.assertIn("137 is consistent with SIGKILL (signal 9), not SIGSEGV (signal 11)", finding["caveat"])
        self.assertIn("exit code alone does not prove", finding["caveat"])
        self.assertEqual(
            finding["verify"],
            ["kubectl describe pod batch -n default", "kubectl logs batch -n default -c jobs --previous"],
        )

        jobs = pod.status.container_statuses[0]
        jobs.state, jobs.last_state = jobs.last_state, None
        jobs.state.terminated.started_at = None
        pod.spec.containers[1].resources = None
        (finding,) = tool_get_pod_status("batch")["findings"]
        self.assertIn("state.terminated", finding["source"])
        self.assertEqual(
            finding["observation"],
            "Container jobs: current termination OOMKilled (exit code 137); current memory limit not set, "
            "request not set.",
        )
        self.assertIn("broader memory pressure", finding["caveat"])
        self.assertIn("may differ from the limit", finding["caveat"])
        self.assertEqual(finding["verify"][1], "kubectl logs batch -n default -c jobs")
        jobs.state.terminated.exit_code = 42
        (finding,) = tool_get_pod_status("batch")["findings"]
        self.assertNotIn("SIGKILL", finding["caveat"])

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


@unittest.skipUnless(shutil.which("kubectl"), "kubectl is not installed")
class VerifyCommandTests(unittest.TestCase):
    def test_every_verify_command_parses_with_kubectl(self):
        def status(name, state, last_state=None):
            return client.V1ContainerStatus(
                name=name, image="img", image_id="", ready=False, restart_count=0, state=state, last_state=last_state
            )

        oom = client.V1ContainerState(terminated=client.V1ContainerStateTerminated(exit_code=137, reason="OOMKilled"))
        waiting = client.V1ContainerStateWaiting
        pod = client.V1Pod(
            spec=client.V1PodSpec(
                containers=[client.V1Container(name=n, image="img") for n in ("app", "cfg", "pull")],
                init_containers=[client.V1Container(name="init", image="img")],
            ),
            status=client.V1PodStatus(
                container_statuses=[
                    status("app", client.V1ContainerState(waiting=waiting(reason="CrashLoopBackOff")), oom),
                    status(
                        "cfg",
                        client.V1ContainerState(
                            waiting=waiting(
                                reason="CreateContainerConfigError", message='configmap "app-cfg" not found'
                            )
                        ),
                    ),
                    status("pull", client.V1ContainerState(waiting=waiting(reason="ErrImagePull"))),
                ],
                init_container_statuses=[status("init", oom)],
                conditions=[
                    client.V1PodCondition(
                        type="PodScheduled", status="False", reason="Unschedulable", message="Insufficient cpu"
                    )
                ],
            ),
        )
        claim = client.V1PersistentVolumeClaim(
            metadata=client.V1ObjectMeta(name="data"),
            spec=client.V1PersistentVolumeClaimSpec(storage_class_name="fast"),
            status=client.V1PersistentVolumeClaimStatus(phase="Pending"),
        )
        event = client.CoreV1Event(
            involved_object=client.V1ObjectReference(),
            metadata=client.V1ObjectMeta(),
            reason="ProvisioningFailed",
            message='storageclass.storage.k8s.io "fast" not found',
        )
        findings = [
            *resource_findings(pod, "batch", "dev"),
            *storage_findings(claim, [event], "dev"),
            *selector_findings("web", {"app": "web", "tier": "front"}, "batch", {}, "dev"),
        ]
        commands = sorted({command for finding in findings for command in finding["verify"]})
        self.assertEqual(len(findings), 8)
        cluster_scoped = {"kubectl describe nodes", "kubectl get storageclass"}
        self.assertTrue(cluster_scoped < set(commands))
        self.assertTrue(all("-n dev" in command for command in set(commands) - cluster_scoped))
        check = check_kubectl_syntax("\n".join(f"`{command}`" for command in commands))
        self.assertEqual((check.status, check.checked, check.rejected), ("parsed", len(commands), []))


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

    @patch("app.core.agent.tool_get_pod_logs", return_value="")
    @patch("app.core.agent.tool_get_pod_events", return_value=[])
    @patch("app.core.agent.tool_get_pod_status")
    async def test_oom_metadata_requires_an_observed_finding(self, status, _events, _logs):
        status.return_value = {"phase": "Running", "findings": [{"kind": "oom_killed"}]}
        steps = [step async for step in investigate_target("Pod/batch in namespace dev")]
        self.assertEqual(steps[-1]["oom_pods"], ["batch"])
        status.return_value["findings"] = []
        steps = [step async for step in investigate_target("Pod/batch in namespace dev")]
        self.assertEqual(steps[-1]["oom_pods"], [])


class InferenceStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_providers_require_a_successful_completion_after_tokens(self):
        for provider, first, success, truncated in (
            ("ollama", '{"response":"draft"}', '{"done":true}', '{"done":true,"done_reason":"length"}'),
            (
                "gemini",
                'data: {"candidates":[{"content":{"parts":[{"text":"draft"}]}}]}',
                'data: {"candidates":[{"finishReason":"STOP"}]}',
                'data: {"candidates":[{"finishReason":"MAX_TOKENS"}]}',
            ),
        ):
            for last in (success, truncated, "", "data: invalid" if provider == "gemini" else "invalid"):
                with self.subTest(provider=provider, last=last), patch("app.core.agent.httpx.AsyncClient") as client:
                    stream = MagicMock()
                    client.return_value.__aenter__.return_value.stream = stream
                    response = httpx.Response(
                        200, request=httpx.Request("POST", "http://test"), text=first + "\n" + last
                    )
                    stream.return_value.__aenter__.return_value = response
                    tokens = (
                        stream_ollama_tokens("query", "model")
                        if provider == "ollama"
                        else stream_gemini_tokens("query", "model", "test")
                    )
                    self.assertEqual(await anext(tokens), "draft")
                    if last == success:
                        self.assertEqual([chunk async for chunk in tokens], [])
                    else:
                        with self.assertRaises((RuntimeError, json.JSONDecodeError)):
                            await anext(tokens)

    async def test_inference_failure_does_not_emit_or_save_partial_action(self):
        async def evidence(_query):
            yield {"type": "evidence_assembled", "evidence": ""}

        for fail in (True, False):
            with self.subTest(fail=fail):

                async def tokens(_prompt, _model, should_fail=fail):
                    yield '```action\n{"action":"scale","deployment":"api","namespace":"shop","replicas":1}\n```'
                    if should_fail:
                        raise RuntimeError("model disconnected")

                db = AsyncMock()
                db.add = MagicMock()
                result = MagicMock()
                result.scalar_one_or_none.return_value = SimpleNamespace(id="session", messages=[], updated_at=None)
                db.execute.return_value = result
                session = MagicMock()
                session.__aenter__ = AsyncMock(return_value=db)
                session.__aexit__ = AsyncMock(return_value=False)
                with (
                    patch("app.api.ai.AsyncSessionLocal", return_value=session),
                    patch("app.api.ai.investigate_target", side_effect=evidence),
                    patch("app.api.ai._get_cluster_context", return_value=""),
                    patch("app.api.ai.stream_ollama_tokens", side_effect=tokens),
                ):
                    response = await stream_chat(AnalyzeRequest(context="Investigate", session_id="session"))
                    events = [event async for event in response.body_iterator]

                action_events = [event for event in events if event.startswith("event: action")]
                saved = db.add.call_args_list[-1].args[0]
                done = next(event for event in events if event.startswith("event: done"))
                self.assertEqual(json.loads(done.split("data: ", 1)[1])["status"], "error" if fail else "completed")
                if fail:
                    self.assertEqual(action_events, [])
                    self.assertIsNone(saved.actions)
                    self.assertIn("[Inference Error: response incomplete", saved.content)
                    self.assertNotIn("model disconnected", saved.content)
                else:
                    self.assertEqual(len(action_events), 1)
                    self.assertEqual(saved.actions[0]["action"], "scale")


class OOMStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_oom_note_streams_before_model_and_is_saved_only_for_observed_oom(self):
        async def tokens(_prompt, _model):
            yield "The container exceeded its memory limit."

        for oom_pods in (["batch"], []):
            with self.subTest(oom_pods=oom_pods):

                async def evidence(_query, observed_pods=oom_pods):
                    yield {"type": "evidence_assembled", "evidence": "evidence", "oom_pods": observed_pods}

                db = AsyncMock()
                db.add = MagicMock()
                result = MagicMock()
                result.scalar_one_or_none.return_value = SimpleNamespace(id="session", messages=[], updated_at=None)
                db.execute.return_value = result
                session = MagicMock()
                session.__aenter__ = AsyncMock(return_value=db)
                session.__aexit__ = AsyncMock(return_value=False)
                with (
                    patch("app.api.ai.AsyncSessionLocal", return_value=session),
                    patch("app.api.ai.investigate_target", side_effect=evidence),
                    patch("app.api.ai._get_cluster_context", return_value=""),
                    patch("app.api.ai.stream_ollama_tokens", side_effect=tokens),
                ):
                    response = await stream_chat(AnalyzeRequest(context="Pod/batch", session_id="session"))
                    events = [event async for event in response.body_iterator]

                token_events = [e for e in events if e.startswith("event: token")]
                text = "".join(json.loads(e.split("data: ", 1)[1])["text"] for e in token_events)
                self.assertEqual("**Evidence note:**" in text, bool(oom_pods))
                if oom_pods:
                    self.assertTrue(text.startswith("**Evidence note:**"))
                    self.assertIn("does not by itself prove", text)
                self.assertTrue(text.endswith("The container exceeded its memory limit."))
                self.assertEqual(db.add.call_args_list[-1].args[0].content, text)

    async def test_http_stream_uses_actual_pod_finding(self):
        pod = client.V1Pod(
            spec=client.V1PodSpec(containers=[client.V1Container(name="worker")]),
            status=client.V1PodStatus(
                phase="Running",
                container_statuses=[
                    client.V1ContainerStatus(
                        name="worker",
                        image="worker",
                        image_id="worker",
                        ready=False,
                        restart_count=1,
                        state=client.V1ContainerState(
                            waiting=client.V1ContainerStateWaiting(reason="CrashLoopBackOff")
                        ),
                        last_state=client.V1ContainerState(
                            terminated=client.V1ContainerStateTerminated(exit_code=137, reason="OOMKilled")
                        ),
                    )
                ],
            ),
        )
        db = AsyncMock()
        db.add = MagicMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = SimpleNamespace(id="session", messages=[], updated_at=None)
        db.execute.return_value = result
        session = MagicMock()
        session.__aenter__ = AsyncMock(return_value=db)
        session.__aexit__ = AsyncMock(return_value=False)
        prompts = []

        async def tokens(prompt, _model):
            prompts.append(prompt)
            yield "Investigate the cause."

        with (
            patch("app.main.settings", k8pilot_api_token=SecretStr("")),
            patch("app.api.ai.AsyncSessionLocal", return_value=session),
            patch("app.api.ai._get_cluster_context", return_value=""),
            patch("app.api.ai.stream_ollama_tokens", side_effect=tokens),
            patch("app.core.agent.is_k8s_available", return_value=True),
            patch("app.core.agent.get_k8s_client") as k8s,
            patch("app.core.agent.tool_get_pod_events", return_value=[]),
            patch("app.core.agent.tool_get_pod_logs", return_value=""),
        ):
            k8s.return_value.read_namespaced_pod.return_value = pod
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as http:
                response = await http.post(
                    "/api/ai/stream", json={"context": "Pod/batch in namespace dev", "session_id": "session"}
                )
        self.assertEqual(response.status_code, 200)
        events = response.text.split("\n\n")
        tokens_sent = [json.loads(e.split("data: ", 1)[1])["text"] for e in events if e.startswith("event: token\n")]
        self.assertIn("does not by itself prove", tokens_sent[0])
        self.assertEqual(tokens_sent[-1], "Investigate the cause.")
        self.assertIn('"kind": "oom_killed"', prompts[0])
        self.assertEqual(db.add.call_args_list[-1].args[0].content, "".join(tokens_sent))
