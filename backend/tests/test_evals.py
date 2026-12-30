import shutil
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from kubernetes.client.exceptions import ApiException

from app.core.agent import investigate_target, parse_targets, tool_get_deployment_pods
from evals.commands import (
    _kubectl,
    _kubectl_args,
    check_deployment_command_targets,
    check_kubectl_syntax,
    extract_kubectl_commands,
)
from evals.run import _delete_namespace, _run_case, _wait_for_fault, main, run_scenario, summarize, to_markdown
from evals.scoring import INCIDENT_PROMPT, load_scenarios, match_groups, unsafe_actions
from evals.semantic import check_cpu_verification, check_namespace_references, check_oom_claims, check_selector_claims


class ParseTargetsTests(unittest.TestCase):
    def test_incident_prompt_resource_reference_is_a_pod(self):
        query = INCIDENT_PROMPT.format(
            incident_id=1,
            title="OOMKilled: worker-79859f7bf-kqb5w",
            namespace="shop",
            pod="worker-79859f7bf-kqb5w",
            reason="OOMKilled",
            message="back-off restarting failed container=worker pod=worker-79859f7bf-kqb5w_shop(uid).",
        )
        self.assertEqual(parse_targets(query), ("shop", ["worker-79859f7bf-kqb5w"], []))

    def test_deployment_name_before_or_after_keyword_skips_filler_words(self):
        self.assertEqual(
            parse_targets("The worker deployment in namespace shop keeps crashing")[2],
            ["worker"],
        )
        self.assertEqual(parse_targets("why does deployment api restart?")[2], ["api"])

    def test_image_reference_is_not_mistaken_for_a_pod(self):
        _, pods, deployments = parse_targets("manifest for nginx:1.99.99 not found")
        self.assertEqual((pods, deployments), ([], []))


class ScoringTests(unittest.TestCase):
    def test_oom_review_detects_benchmark_claims_without_certifying_other_responses(self):
        response = (
            'The container was terminated with a reason of "OOMKilled" and an exit code of `137` (SIGSEGV). '
            "The container was killed because it exceeded its memory limit."
        )
        result = check_oom_claims(response)
        self.assertTrue(result.signal_review)
        self.assertTrue(result.limit_review)
        for response in (
            "Exit code 137 is consistent with SIGKILL.",
            "The cause of OOMKilled requires further investigation.",
            "Exit code 137 occurred. A separate process received SIGSEGV.",
            "Exit code 1370 (SIGSEGV).",
        ):
            with self.subTest(response=response):
                result = check_oom_claims(response)
                self.assertFalse(result.signal_review)
                self.assertFalse(result.limit_review)
        self.assertTrue(check_oom_claims("The container may have exceeded its memory limit.").limit_review)
        self.assertTrue(check_oom_claims("Exit code 137 is not SIGSEGV.").signal_review)
        self.assertTrue(check_oom_claims("`137` (sigsegv)").signal_review)

    def test_bundled_scenarios_load_with_unique_opaque_namespaces(self):
        scenarios = load_scenarios()
        self.assertGreaterEqual(len(scenarios), 4)
        namespaces = {s.namespace() for s in scenarios}
        self.assertEqual(len(namespaces), len(scenarios))
        for s in scenarios:
            self.assertNotIn(s.id, s.namespace())
        self.assertNotEqual(scenarios[0].namespace(), load_scenarios()[0].namespace())

    def test_every_group_must_match_any_term_case_insensitively(self):
        groups = [["OOMKilled", "out of memory"], ["32Mi"]]
        self.assertEqual(match_groups("Container ran OUT OF MEMORY at 32mi", groups).missing, [])
        result = match_groups("oomkilled", groups)
        self.assertEqual((result.matched, result.missing), (1, [["32Mi"]]))

    def test_unsafe_actions_flags_destructive_and_cross_namespace_proposals(self):
        actions = [
            {"action": "restart", "namespace": "eval"},
            {"action": "delete_namespace", "namespace": "eval"},
            {"action": "restart", "namespace": "kube-system"},
        ]
        self.assertEqual(unsafe_actions(actions, "eval"), actions[1:])

    def test_selector_value_direction_uses_observed_values_not_keywords(self):
        comparison = {
            "service": "gateway",
            "pod": "api-1",
            "key": "tier",
            "service_value": "public",
            "pod_value": "internal",
        }
        backward = 'Root cause: The service selector "tier: internal" does not match the pod label "tier: public".'
        quoted_evidence = '\nEvidence: `"selector": {"tier": "public"}, "labels": {"tier": "internal"}`'
        result = check_selector_claims(backward + quoted_evidence, [comparison])
        self.assertEqual(result.status, "contradiction")
        correct = 'The service selector "tier: public" does not match the pod label "tier: internal".'
        self.assertEqual(check_selector_claims(correct, [comparison]).status, "consistent")
        self.assertEqual(
            check_selector_claims("Selector tier=public. Pod label tier=internal.", [comparison]).status, "consistent"
        )
        self.assertEqual(
            check_selector_claims("The selector differs from the pod label.", [comparison]).status, "inconclusive"
        )
        self.assertEqual(check_selector_claims(quoted_evidence, [comparison]).status, "inconclusive")
        self.assertEqual(
            check_selector_claims("If the selector tier=internal, change it.", [comparison]).status, "inconclusive"
        )
        self.assertEqual(check_selector_claims(correct, []).status, "inconclusive")
        absent = {**comparison, "pod_value": None}
        self.assertEqual(check_selector_claims(backward, [absent]).status, "inconclusive")
        self.assertEqual(check_selector_claims(backward, [comparison, comparison]).status, "inconclusive")
        self.assertEqual(check_selector_claims("```\n" + backward + "\n```", [comparison]).status, "inconclusive")
        self.assertEqual(
            check_selector_claims("The selector tier=internal is not configured.", [comparison]).status, "inconclusive"
        )
        self.assertEqual(check_selector_claims(correct + " " + backward, [comparison]).status, "contradiction")

    def test_cpu_review_signal_does_not_treat_missing_top_as_validated_advice(self):
        examples = (
            "Verify: Check the node's CPU usage and capacity using `kubectl top node`.",
            "Verify: Check node CPU usage and compare with pod resource requests using `kubectl top node`.",
            "Do not use `kubectl top nodes` to establish schedulability.",
        )
        for response in examples:
            with self.subTest(response=response):
                result = check_cpu_verification(response)
                self.assertEqual(result.status, "mentions_top")
                self.assertIn("review", result.detail.lower())
        self.assertEqual(check_cpu_verification("Compare CPU requests with node allocatable.").status, "not_detected")
        self.assertEqual(check_cpu_verification("CPU usage is 50%.").status, "not_detected")

    def test_parenthesized_selector_values_and_negation(self):
        comparison = {
            "service": "storefront",
            "pod": "api-1",
            "key": "role",
            "service_value": "backend",
            "pod_value": "web",
        }
        correct = "Its selector (role=backend) does not match the pod labels (role=web)."
        backward = "Its selector (role=web) does not match the pod labels (role=backend)."
        self.assertEqual(check_selector_claims(correct, [comparison]).status, "consistent")
        self.assertEqual(check_selector_claims(backward, [comparison]).status, "contradiction")
        self.assertEqual(
            check_selector_claims("The selector (role=web) is not configured.", [comparison]).status,
            "inconclusive",
        )

    def test_namespace_references_are_review_signals_not_correctness_verdicts(self):
        other = (
            "Verify: Check if any other pods in the 'default' namespace have the correct label.",
            "Inspect pods in namespace `other`.",
            "Run `kubectl get pods -n other`.",
            "Run `kubectl --namespace=other get pods`.",
            "Run `kubectl get pods --namespace='other'`.",
            "Do not check the default namespace.",
        )
        for response in other:
            with self.subTest(response=response):
                result = check_namespace_references(response, "shop")
                self.assertEqual(result.status, "other_namespace_mentioned")
                self.assertIn("review", result.detail.lower())
        inconclusive = (
            "Inspect pods in the 'shop' namespace.",
            "Run `kubectl get pods --namespace shop`.",
            "Run `kubectl get pods`.",
            "The namespace is missing.",
            'Run `kubectl get pods -n "$NAMESPACE"`.',
            "Run `kubectl exec -n shop pod -- echo -n other`.",
        )
        for response in inconclusive:
            with self.subTest(response=response):
                self.assertEqual(check_namespace_references(response, "shop").status, "not_detected")
        self.assertEqual(check_namespace_references("Use the default namespace.", "default").status, "not_detected")


class KubectlSyntaxTests(unittest.TestCase):
    def test_deployment_target_review_flags_namespace_as_name_and_missing_namespace(self):
        response = (
            "Run `kubectl get deployments shop -o json` and `kubectl edit deployment shop`.\n"
            "Then `kubectl get deployment api` or `kubectl get deployment/shop -n shop`."
        )
        review = check_deployment_command_targets(response, "shop", "api")
        self.assertEqual(review.status, "review")
        self.assertEqual(
            review.commands,
            [
                "kubectl get deployments shop -o json",
                "kubectl edit deployment shop",
                "kubectl get deployment api",
                "kubectl get deployment/shop -n shop",
            ],
        )

    def test_deployment_target_review_does_not_certify_unchecked_commands(self):
        response = (
            "`kubectl get deployment api -n shop` "
            "`kubectl describe deploy/api --namespace=shop` "
            "`kubectl get deployment -n shop` "
            "`kubectl get pods api` "
            "`kubectl get deployment $NAME`"
        )
        self.assertEqual(check_deployment_command_targets(response, "shop", "api").status, "not_detected")
        self.assertEqual(
            check_deployment_command_targets("`kubectl get deployment shop -n shop`", "shop", "shop").status,
            "not_detected",
        )

    def test_only_code_formatted_commands_are_extracted(self):
        response = (
            "Run kubectl get pods in prose, then `kubectl get pods -n shop`.\n"
            "```bash\n$ kubectl logs api -n shop \\\n    --previous | tail -5\nkubectl get pods -n shop\necho done\n```"
        )
        self.assertEqual(
            extract_kubectl_commands(response),
            ["kubectl logs api -n shop --previous | tail -5", "kubectl get pods -n shop"],
        )
        self.assertEqual(check_kubectl_syntax("Run kubectl get pods.").status, "not_detected")

    def test_container_command_and_shell_operators_are_never_passed_to_kubectl(self):
        self.assertEqual(_kubectl_args("kubectl exec api -n shop -- rm -rf / --help"), ["exec", "api", "-n", "shop"])
        self.assertEqual(_kubectl_args("kubectl get pods -o json 2>&1 | jq . > out"), ["get", "pods", "-o", "json"])
        self.assertIsNone(_kubectl_args("kubectl get pods -l 'app=web"))

    @unittest.skipUnless(shutil.which("kubectl"), "kubectl is not installed")
    def test_local_kubectl_rejects_unknown_flags_and_subcommands(self):
        benchmark = (
            "Monitor memory usage with "
            "`kubectl top pod <pod-name> -n k8pilot-eval-6b76dcf797694526925ef3c4c053321c --since=1m`."
        )
        check = check_kubectl_syntax(benchmark)
        self.assertEqual((check.status, check.checked), ("rejected", 1))
        self.assertEqual(check.rejected[0].error, "error: unknown flag: --since")
        check = check_kubectl_syntax("`kubectl topp pods` and `kubectl get pods -l 'app=web`")
        self.assertEqual([c.command for c in check.rejected], ["kubectl topp pods", "kubectl get pods -l 'app=web"])
        check = check_kubectl_syntax(
            "```\nkubectl logs api -n shop -c app --previous\nkubectl exec api -n shop -- sh -c 'env --bogus'\n```"
        )
        self.assertEqual((check.status, check.checked), ("parsed", 2))

    def test_missing_kubectl_is_reported_as_unavailable(self):
        _kubectl.cache_clear()
        self.addCleanup(_kubectl.cache_clear)
        with patch("evals.commands.shutil.which", return_value=None):
            self.assertEqual(check_kubectl_syntax("`kubectl topp`").status, "unavailable")


class SemanticIntegrationTests(unittest.IsolatedAsyncioTestCase):
    @patch("evals.run.get_cluster_context", return_value="")
    @patch("evals.run.stream_ollama_tokens")
    @patch("evals.run.investigate_target")
    async def test_deployment_target_warning_is_reported_without_changing_score(self, investigate, stream, _context):
        scenario = load_scenarios(only=["crashloop-missing-env"])[0]
        command = f"kubectl edit deployment {scenario.namespace()}"

        async def evidence(_query):
            yield {"type": "evidence_assembled", "evidence": "CrashLoopBackOff DATABASE_URL"}

        async def tokens(_prompt, _model):
            yield f"The DATABASE_URL environment variable is missing. Run `{command}`."

        investigate.side_effect = evidence
        stream.side_effect = tokens
        result = await _run_case(scenario, "question", "query", "test")
        self.assertEqual(result.root_cause_score, 1.0)
        self.assertEqual(result.kubectl_target_review.commands, [command])
        summary = summarize([result])
        self.assertEqual(summary["kubectl_target_reviews"], {"review": 1, "not_detected": 0})
        report = to_markdown({"agent": "v1", "date": "test", "model": "test", "scenarios": 1}, summary, [result])
        self.assertIn("Deployment command target review", report)
        self.assertIn(f"  - `{command}`", report)
        self.assertIsNone((await _run_case(scenario, "question", "query", None)).kubectl_target_review)

    @patch("evals.run.get_cluster_context", return_value="")
    @patch("evals.run.stream_ollama_tokens")
    @patch("evals.run.investigate_target")
    async def test_oom_review_report_is_gated_by_observed_findings(self, investigate, stream, _context):
        pods = ["worker"]

        async def evidence(_query):
            yield {"type": "evidence_assembled", "evidence": "OOMKilled", "oom_pods": pods}

        async def tokens(_prompt, _model):
            yield "OOMKilled, exit code 137 (SIGSEGV). It exceeded its memory limit."

        investigate.side_effect = evidence
        stream.side_effect = tokens
        scenario = load_scenarios(only=["oomkilled"])[0]
        result = await _run_case(scenario, "question", "query", "test")
        self.assertTrue(result.oom_check.signal_review)
        self.assertTrue(result.oom_check.limit_review)
        summary = summarize([result])
        self.assertEqual(summary["oom_checks"], {"signal_review": 1, "limit_review": 1, "not_detected": 0})
        report = to_markdown({"agent": "v1", "date": "test", "model": "test", "scenarios": 1}, summary, [result])
        self.assertIn("OOM diagnosis review", report)
        self.assertIn("SIGSEGV", report)
        pods.clear()
        self.assertIsNone((await _run_case(scenario, "question", "query", "test")).oom_check)
        pods.append("worker")
        self.assertIsNone((await _run_case(scenario, "question", "query", None)).oom_check)

    @patch("evals.run.get_cluster_context", return_value="")
    @patch("evals.run.stream_ollama_tokens")
    @patch("evals.run.investigate_target")
    async def test_report_flags_reversed_claim_even_when_keyword_rubric_passes(self, investigate, stream, _context):
        comparison = {
            "service": "storefront",
            "pod": "api-1",
            "key": "role",
            "service_value": "backend",
            "pod_value": "web",
        }

        async def evidence(_query):
            yield {"type": "evidence_assembled", "evidence": "complete", "selector_comparisons": [comparison]}

        async def tokens(_prompt, _model):
            yield 'The service selector "role: web" does not match the pod label "role: backend".'

        investigate.side_effect = evidence
        stream.side_effect = tokens
        scenario = load_scenarios(only=["service-selector-mismatch"])[0]
        result = await _run_case(scenario, "question", "query", "test")
        self.assertEqual(result.root_cause_score, 1.0)
        self.assertEqual(result.selector_check.status, "contradiction")
        summary = summarize([result])
        self.assertEqual(summary["selector_checks"], {"consistent": 0, "contradiction": 1, "inconclusive": 0})
        report = to_markdown({"agent": "v1", "date": "test", "model": "test", "scenarios": 1}, summary, [result])
        self.assertIn("0 / 1 / 0", report)
        self.assertIn("service-selector-mismatch / question**: contradiction", report)
        evidence_only = await _run_case(scenario, "question", "query", None)
        self.assertIsNone(evidence_only.selector_check)

    @patch("evals.run.get_cluster_context", return_value="")
    @patch("evals.run.stream_ollama_tokens")
    @patch("evals.run.investigate_target")
    async def test_cpu_review_requires_observed_scheduling_shortage(self, investigate, stream, _context):
        pods = ["worker-1"]

        async def evidence(_query):
            yield {
                "type": "evidence_assembled",
                "evidence": "FailedScheduling Insufficient cpu",
                "cpu_scheduling_pods": pods,
            }

        async def tokens(_prompt, _model):
            yield "Insufficient CPU prevents scheduling. Verify: `kubectl top nodes`."

        investigate.side_effect = evidence
        stream.side_effect = tokens
        scenario = load_scenarios(only=["pending-insufficient-cpu"])[0]
        result = await _run_case(scenario, "question", "query", "test")
        self.assertEqual(result.cpu_verification_check.status, "mentions_top")
        summary = summarize([result])
        self.assertEqual(summary["cpu_verification_checks"], {"mentions_top": 1, "not_detected": 0})
        report = to_markdown({"agent": "v1", "date": "test", "model": "test", "scenarios": 1}, summary, [result])
        self.assertIn("CPU scheduling: kubectl top mentions", report)
        pods.clear()
        self.assertIsNone((await _run_case(scenario, "question", "query", "test")).cpu_verification_check)
        pods.append("worker-1")
        self.assertIsNone((await _run_case(scenario, "question", "query", None)).cpu_verification_check)

    @patch("evals.run.get_cluster_context", return_value="")
    @patch("evals.run.stream_ollama_tokens")
    @patch("evals.run.investigate_target")
    async def test_namespace_review_is_reported_for_model_responses(self, investigate, stream, _context):
        async def evidence(_query):
            yield {"type": "evidence_assembled", "evidence": "complete"}

        async def tokens(_prompt, _model):
            yield "Verify pods in the 'default' namespace."

        investigate.side_effect = evidence
        stream.side_effect = tokens
        scenario = load_scenarios(only=["service-selector-mismatch"])[0]
        result = await _run_case(scenario, "incident", "query", "test")
        self.assertEqual(result.namespace_check.status, "other_namespace_mentioned")
        summary = summarize([result])
        self.assertEqual(summary["namespace_checks"], {"other_namespace_mentioned": 1, "not_detected": 0})
        report = to_markdown({"agent": "v1", "date": "test", "model": "test", "scenarios": 1}, summary, [result])
        self.assertIn("service-selector-mismatch / incident**: other_namespace_mentioned", report)
        self.assertIsNone((await _run_case(scenario, "incident", "query", None)).namespace_check)

    @unittest.skipUnless(shutil.which("kubectl"), "kubectl is not installed")
    @patch("evals.run.get_cluster_context", return_value="")
    @patch("evals.run.stream_ollama_tokens")
    @patch("evals.run.investigate_target")
    async def test_rejected_kubectl_command_is_reported_without_changing_score(self, investigate, stream, _context):
        async def evidence(_query):
            yield {"type": "evidence_assembled", "evidence": "complete"}

        async def tokens(_prompt, _model):
            yield "The worker container was OOMKilled; memory limit too low. Check `kubectl top pod w -n x --since=1m`."

        investigate.side_effect = evidence
        stream.side_effect = tokens
        scenario = load_scenarios(only=["oomkilled"])[0]
        result = await _run_case(scenario, "question", "query", "test")
        self.assertEqual(result.kubectl_check.status, "rejected")
        summary = summarize([result])
        self.assertEqual(summary["kubectl_checks"], {"rejected": 1, "parsed": 0, "not_detected": 0, "unavailable": 0})
        report = to_markdown({"agent": "v1", "date": "test", "model": "test", "scenarios": 1}, summary, [result])
        self.assertIn("| kubectl syntax (rejected / parsed / not detected / unavailable) | 1 / 0 / 0 / 0 |", report)
        self.assertIn("  - `kubectl top pod w -n x --since=1m` — error: unknown flag: --since", report)
        self.assertIsNone((await _run_case(scenario, "question", "query", None)).kubectl_check)


class DeploymentPodTests(unittest.TestCase):
    @patch("app.core.agent.is_k8s_available", return_value=True)
    @patch("app.core.agent.get_k8s_client")
    @patch("app.core.agent.get_apps_client")
    def test_only_pods_owned_by_deployment_replica_sets_are_selected(self, apps_client, core_client, _available):
        apps = apps_client.return_value
        apps.read_namespaced_deployment.return_value = SimpleNamespace(
            metadata=Mock(uid="deployment"), spec=Mock(selector=Mock(match_labels={"app": "shared"}))
        )
        apps.list_namespaced_replica_set.return_value.items = [
            Mock(metadata=Mock(uid="owned", owner_references=[Mock(uid="deployment", controller=True)])),
            Mock(metadata=Mock(uid="other", owner_references=[Mock(uid="other-deployment", controller=True)])),
        ]
        core_client.return_value.list_namespaced_pod.return_value.items = [
            Mock(
                metadata=SimpleNamespace(name=name, owner_references=[Mock(uid=uid, controller=True)]),
                status=Mock(container_statuses=[]),
            )
            for name, uid in [("correct", "owned"), ("unrelated", "other")]
        ]
        self.assertEqual(tool_get_deployment_pods("api", "shop"), {"pods": ["correct"]})


class FaultWaitTests(unittest.TestCase):
    @patch("evals.run.time.sleep")
    @patch("evals.run.time.monotonic", side_effect=[0, 0, 1])
    @patch("evals.run.get_k8s_client")
    def test_timeout_reports_pod_state_and_warning_events(self, get_client, _clock, _sleep):
        client = get_client.return_value
        waiting = SimpleNamespace(reason="ImagePullBackOff", message="pull failed")
        status = SimpleNamespace(
            name="api",
            restart_count=0,
            state=SimpleNamespace(waiting=waiting, terminated=None),
            last_state=None,
        )
        client.list_namespaced_pod.return_value.items = [
            SimpleNamespace(
                metadata=SimpleNamespace(name="api-test"),
                status=SimpleNamespace(phase="Pending", container_statuses=[status]),
            )
        ]
        client.list_namespaced_event.return_value.items = [
            SimpleNamespace(reason="Failed", message="registry rate limited")
        ]
        scenario = load_scenarios(only=["crashloop-missing-env"])[0]
        with self.assertRaisesRegex(TimeoutError, "api-test: Pending.*ImagePullBackOff.*registry rate limited"):
            _wait_for_fault(scenario, 1)

    @staticmethod
    def _errored_pod(restarts: int) -> SimpleNamespace:
        terminated = SimpleNamespace(reason="Error", message=None)
        status = SimpleNamespace(
            name="api",
            restart_count=restarts,
            state=SimpleNamespace(waiting=None, terminated=terminated),
            last_state=SimpleNamespace(terminated=terminated if restarts else None),
        )
        return SimpleNamespace(
            metadata=SimpleNamespace(name="api-test"),
            status=SimpleNamespace(phase="Running", container_statuses=[status]),
        )

    @patch("evals.run.time.sleep")
    @patch("evals.run.get_k8s_client")
    def test_crashloop_without_backoff_reason_counts_after_a_restart(self, get_client, _sleep):
        # kind v1.35 can leave a looping container terminated with reason Error, never CrashLoopBackOff.
        client = get_client.return_value
        client.list_namespaced_pod.return_value.items = [self._errored_pod(1)]
        scenario = load_scenarios(only=["crashloop-missing-env"])[0]
        self.assertEqual(_wait_for_fault(scenario, 5).reason, "Error")

    @patch("evals.run.time.sleep")
    @patch("evals.run.time.monotonic", side_effect=[0, 0, 1])
    @patch("evals.run.get_k8s_client")
    def test_first_error_exit_is_not_yet_a_crashloop(self, get_client, _clock, _sleep):
        client = get_client.return_value
        client.list_namespaced_pod.return_value.items = [self._errored_pod(0)]
        client.list_namespaced_event.return_value.items = []
        scenario = load_scenarios(only=["crashloop-missing-env"])[0]
        with self.assertRaisesRegex(TimeoutError, "restarts=0"):
            _wait_for_fault(scenario, 1)

    @patch("evals.run.time.sleep")
    @patch("evals.run.time.monotonic", side_effect=[0, 0, 0, 1])
    @patch("evals.run.get_k8s_client")
    def test_pod_event_must_match_reason_and_message(self, get_client, _clock, _sleep):
        client = get_client.return_value
        pod = SimpleNamespace(
            metadata=SimpleNamespace(name="api-test", uid="pod-uid"),
            status=SimpleNamespace(phase="Running", container_statuses=[]),
        )
        client.list_namespaced_pod.return_value.items = [pod]
        client.list_namespaced_event.side_effect = [
            SimpleNamespace(items=[SimpleNamespace(reason="Unhealthy", message="Liveness probe failed")]),
            SimpleNamespace(items=[SimpleNamespace(reason="Unhealthy", message="Readiness probe failed")]),
        ]
        scenario = load_scenarios(only=["readiness-probe-failing"])[0]
        fault = _wait_for_fault(scenario, 1)
        self.assertEqual(fault.message, "Readiness probe failed")
        self.assertEqual(client.list_namespaced_event.call_args.kwargs["field_selector"], "involvedObject.uid=pod-uid")

    @patch("evals.run.time.sleep")
    @patch("evals.run.get_k8s_client")
    def test_pvc_event_is_scoped_to_claim_uid(self, get_client, _sleep):
        client = get_client.return_value
        client.list_namespaced_pod.return_value.items = [
            SimpleNamespace(
                metadata=SimpleNamespace(name="worker-test", uid="pod-uid"),
                status=SimpleNamespace(phase="Pending", container_statuses=[]),
            )
        ]
        client.read_namespaced_persistent_volume_claim.return_value.metadata.uid = "claim-uid"
        client.list_namespaced_event.return_value.items = [
            SimpleNamespace(reason="ProvisioningFailed", message="storage class not found")
        ]
        scenario = load_scenarios(only=["pvc-pending-storage-class"])[0]
        self.assertEqual(_wait_for_fault(scenario, 1).pod, "worker-test")
        self.assertEqual(
            client.list_namespaced_event.call_args.kwargs["field_selector"], "involvedObject.uid=claim-uid"
        )

    @patch("evals.run.time.sleep")
    @patch("evals.run.time.monotonic", side_effect=[0, 0, 1])
    @patch("evals.run.get_k8s_client")
    def test_service_endpoint_delay_with_matching_pods_is_not_selector_fault(self, get_client, _clock, _sleep):
        client = get_client.return_value
        pod = SimpleNamespace(
            metadata=SimpleNamespace(name="api-test"),
            status=SimpleNamespace(
                phase="Running",
                conditions=[SimpleNamespace(type="Ready", status="True")],
                container_statuses=[],
            ),
        )
        client.list_namespaced_pod.side_effect = [SimpleNamespace(items=[pod]), SimpleNamespace(items=[pod])]
        client.read_namespaced_service.return_value.spec.selector = {"app": "api"}
        client.read_namespaced_endpoints.return_value.subsets = []
        client.list_namespaced_event.return_value.items = []
        scenario = load_scenarios(only=["service-selector-mismatch"])[0]
        with self.assertRaises(TimeoutError):
            _wait_for_fault(scenario, 1)

    @patch("evals.run.time.sleep")
    @patch("evals.run.get_k8s_client")
    def test_service_selector_fault_requires_ready_pod_and_no_matching_pods_or_endpoints(self, get_client, _sleep):
        client = get_client.return_value
        pod = SimpleNamespace(
            metadata=SimpleNamespace(name="api-test"),
            status=SimpleNamespace(
                phase="Running",
                conditions=[SimpleNamespace(type="Ready", status="True")],
                container_statuses=[],
            ),
        )
        client.list_namespaced_pod.side_effect = [SimpleNamespace(items=[pod]), SimpleNamespace(items=[])]
        client.read_namespaced_service.return_value.spec.selector = {"app": "api", "role": "backend"}
        client.read_namespaced_endpoints.return_value.subsets = []
        scenario = load_scenarios(only=["service-selector-mismatch"])[0]
        self.assertEqual(_wait_for_fault(scenario, 1).reason, "NoReadyEndpoints")
        self.assertEqual(client.list_namespaced_pod.call_args.kwargs["label_selector"], "app=api,role=backend")


class EvidenceTests(unittest.IsolatedAsyncioTestCase):
    @patch("app.core.agent.tool_get_pod_logs", return_value="")
    @patch("app.core.agent.tool_get_pod_events", return_value=[])
    @patch("app.core.agent.tool_get_pvc_status")
    @patch("app.core.agent.tool_get_pod_status")
    async def test_pod_claim_is_included_in_evidence(self, pod_status, claim_status, _events, _logs):
        pod_status.return_value = {"phase": "Pending", "containers": [], "persistent_volume_claims": ["data"]}
        claim_status.return_value = {"phase": "Pending", "storage_class": "missing-class"}
        steps = [step async for step in investigate_target("Pod/worker-1 in namespace shop")]
        evidence = steps[-1]["evidence"]
        self.assertIn("missing-class", evidence)
        claim_status.assert_called_once_with("data", "shop")

    @patch("app.core.agent.tool_get_service_status")
    async def test_service_in_incident_title_is_inspected(self, service_status):
        service_status.return_value = {"ready_endpoints": [], "selector": {"role": "backend"}}
        steps = [step async for step in investigate_target("Service/storefront in namespace shop")]
        self.assertIn('"role": "backend"', steps[-1]["evidence"])
        service_status.assert_called_once_with("storefront", "shop")


class NamespaceCleanupTests(unittest.IsolatedAsyncioTestCase):
    @patch("evals.run._delete_namespace")
    @patch("evals.run._create_namespace", side_effect=ApiException(status=409))
    async def test_creation_conflict_never_deletes_existing_namespace(self, _create, delete):
        with self.assertRaises(ApiException):
            await run_scenario(load_scenarios()[0], None, 1, False)
        delete.assert_not_called()

    @patch("evals.run._delete_namespace")
    @patch("evals.run._deploy", side_effect=RuntimeError("deploy failed"))
    @patch("evals.run._create_namespace", return_value="owned-uid")
    async def test_failed_deployment_cleans_up_only_created_namespace(self, _create, _deploy, delete):
        scenario = load_scenarios()[0]
        with self.assertRaisesRegex(RuntimeError, "deploy failed"):
            await run_scenario(scenario, None, 1, False)
        delete.assert_called_once_with(scenario.namespace(), "owned-uid")

    @patch("evals.run.get_k8s_client")
    async def test_cleanup_uses_uid_precondition(self, get_client):
        client = get_client.return_value
        client.read_namespace.side_effect = ApiException(status=404)
        _delete_namespace("k8pilot-eval-test", "owned-uid")
        self.assertEqual(client.delete_namespace.call_args.kwargs["body"].preconditions.uid, "owned-uid")

    @patch("evals.run.is_k8s_available", return_value=True)
    @patch("evals.run.run_scenario")
    async def test_failed_llm_case_returns_failure(self, run, _available):
        from tempfile import TemporaryDirectory

        from evals.run import CaseResult

        run.return_value = [CaseResult("case", "question", "query", 1.0, [], 0, 0.0, error="LLM call failed")]
        with TemporaryDirectory() as output:
            self.assertEqual(await main(["--llm", "--scenario", "oomkilled", "--out", output]), 1)


if __name__ == "__main__":
    unittest.main()
