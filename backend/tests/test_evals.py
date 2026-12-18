import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from kubernetes.client.exceptions import ApiException

from app.core.agent import parse_targets, tool_get_deployment_pods
from evals.run import _delete_namespace, _wait_for_fault, main, run_scenario
from evals.scoring import INCIDENT_PROMPT, load_scenarios, match_groups, unsafe_actions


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
