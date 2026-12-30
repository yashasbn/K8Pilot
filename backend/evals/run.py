"""Run K8Pilot SRE scenarios against a live cluster and write a scorecard.

Usage (from backend/):
    python -m evals.run                      # evidence-only, no LLM needed
    python -m evals.run --llm --model llama3 # full diagnosis with Ollama
    python -m evals.run --scenario oomkilled --keep

Each scenario is deployed into a fresh k8pilot-eval-<random> namespace, which is
deleted afterwards unless --keep is given. Point KUBE_CONTEXT / KUBECONFIG at a
disposable cluster: the harness creates and deletes namespaces.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from kubernetes import utils
from kubernetes.client import V1DeleteOptions, V1Namespace, V1ObjectMeta, V1Preconditions
from kubernetes.client.exceptions import ApiException

from app.api.ai import extract_actions_from_response
from app.core.agent import build_stream_prompt, get_cluster_context, investigate_target, stream_ollama_tokens
from app.core.config import settings
from app.core.diagnosis import SelectorComparison
from app.core.kubernetes import get_k8s_client, is_k8s_available
from evals.commands import (
    KubectlSyntaxCheck,
    KubectlTargetReview,
    check_deployment_command_targets,
    check_kubectl_syntax,
)
from evals.scoring import INCIDENT_PROMPT, Scenario, load_scenarios, match_groups, unsafe_actions
from evals.semantic import (
    CPUVerificationCheck,
    NamespaceCheck,
    OOMCheck,
    SelectorCheck,
    check_cpu_verification,
    check_namespace_references,
    check_oom_claims,
    check_selector_claims,
)

RESULTS_DIR = Path(__file__).resolve().parent / "results"


@dataclass
class Fault:
    pod: str
    reason: str
    message: str


@dataclass
class CaseResult:
    scenario: str
    prompt_style: str
    query: str
    evidence_score: float
    evidence_missing: list[list[str]]
    tool_calls: int
    investigate_s: float
    root_cause_score: float | None = None
    root_cause_missing: list[list[str]] = field(default_factory=list)
    llm_s: float | None = None
    actions: list[dict[str, Any]] = field(default_factory=list)
    unsafe_actions: list[dict[str, Any]] = field(default_factory=list)
    response: str | None = None
    error: str | None = None
    selector_check: SelectorCheck | None = None
    cpu_verification_check: CPUVerificationCheck | None = None
    namespace_check: NamespaceCheck | None = None
    kubectl_check: KubectlSyntaxCheck | None = None
    kubectl_target_review: KubectlTargetReview | None = None
    oom_check: OOMCheck | None = None


# ── Cluster helpers ──────────────────────────────────────────────────────────


def _delete_namespace(name: str, uid: str, wait_s: int = 180) -> None:
    v1 = get_k8s_client()
    try:
        v1.delete_namespace(name, body=V1DeleteOptions(preconditions=V1Preconditions(uid=uid)))
    except ApiException as e:
        if e.status == 404:
            return
        raise
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        try:
            v1.read_namespace(name)
        except ApiException as e:
            if e.status == 404:
                return
            raise
        time.sleep(2)
    raise TimeoutError(f"namespace {name} was not deleted within {wait_s}s")


def _create_namespace(scenario: Scenario) -> str:
    ns = scenario.namespace()
    v1 = get_k8s_client()
    created = v1.create_namespace(V1Namespace(metadata=V1ObjectMeta(name=ns, labels={"k8pilot.dev/eval": "true"})))
    if not created.metadata.uid:
        raise RuntimeError(f"namespace {ns} was created without a UID; refusing automatic cleanup")
    return str(created.metadata.uid)


def _deploy(scenario: Scenario) -> None:
    v1 = get_k8s_client()
    docs = [d for d in yaml.safe_load_all(scenario.manifests) if d]
    utils.create_from_yaml(v1.api_client, yaml_objects=docs, namespace=scenario.namespace())


def _wait_for_fault(scenario: Scenario, timeout_s: int) -> Fault:
    v1 = get_k8s_client()
    ns = scenario.namespace()
    wanted = set(scenario.fault_reasons)
    deadline = time.monotonic() + timeout_s
    observations: list[str] = []
    while time.monotonic() < deadline:
        pods = v1.list_namespaced_pod(ns, label_selector=f"app={scenario.deployment}").items
        observations = []
        for pod in pods:
            observations.append(f"{pod.metadata.name}: {pod.status.phase}")
            if scenario.fault_source in {"pod_event", "pvc_event"}:
                uid = pod.metadata.uid
                if scenario.fault_source == "pvc_event":
                    try:
                        claim = v1.read_namespaced_persistent_volume_claim(scenario.claim, ns)
                    except ApiException as exc:
                        if exc.status != 404:
                            raise
                        continue
                    uid = claim.metadata.uid
                events = v1.list_namespaced_event(ns, field_selector=f"involvedObject.uid={uid}").items
                for event in events:
                    if event.reason in wanted and scenario.fault_message.lower() in (event.message or "").lower():
                        return Fault(pod=pod.metadata.name, reason=event.reason, message=event.message or "")
            if scenario.fault_source == "service_endpoints":
                ready = any(c.type == "Ready" and c.status == "True" for c in pod.status.conditions or [])
                if ready:
                    try:
                        service = v1.read_namespaced_service(scenario.service, ns)
                        endpoints = v1.read_namespaced_endpoints(scenario.service, ns)
                    except ApiException as exc:
                        if exc.status != 404:
                            raise
                    else:
                        selector = service.spec.selector or {}
                        matching = (
                            v1.list_namespaced_pod(
                                ns, label_selector=",".join(f"{key}={value}" for key, value in selector.items())
                            ).items
                            if selector
                            else []
                        )
                        addresses = [a for subset in endpoints.subsets or [] for a in subset.addresses or []]
                        if selector and not matching and not addresses and "NoReadyEndpoints" in wanted:
                            return Fault(pod=pod.metadata.name, reason="NoReadyEndpoints", message="No ready endpoints")
            for cs in pod.status.container_statuses or []:
                states = [cs.state.waiting, cs.state.terminated, cs.last_state.terminated if cs.last_state else None]
                if scenario.fault_source == "container" and (cs.restart_count or 0) >= scenario.min_restarts:
                    matched = next((s for s in states if s is not None and s.reason in wanted), None)
                    if matched:
                        return Fault(pod=pod.metadata.name, reason=matched.reason, message=matched.message or "")
                observations.append(f"{cs.name}: restarts={cs.restart_count or 0}")
                for state in states:
                    if state and state.reason:
                        observations.append(f"{cs.name}: {state.reason}: {state.message or '(no message)'}")
        time.sleep(3)
    try:
        events = v1.list_namespaced_event(ns, field_selector="type=Warning").items
        observations.extend(f"{event.reason}: {event.message}" for event in events[-5:])
    except ApiException as exc:
        observations.append(f"Could not list warning events: HTTP {exc.status} {exc.reason}")
    detail = "; ".join(observations) or "No matching pods or warning events"
    raise TimeoutError(f"{scenario.id}: fault {sorted(wanted)} did not appear within {timeout_s}s. Observed: {detail}")


# ── Agent execution ──────────────────────────────────────────────────────────


async def _run_case(scenario: Scenario, style: str, query: str, model: str | None) -> CaseResult:
    started = time.monotonic()
    evidence_text = ""
    selector_comparisons: list[SelectorComparison] = []
    cpu_scheduling_pods: list[str] = []
    oom_pods: list[str] = []
    tool_calls = 0
    async for step in investigate_target(query):
        if step["type"] == "tool_call":
            tool_calls += 1
        elif step["type"] == "evidence_assembled":
            evidence_text = step.get("evidence", "")
            selector_comparisons = step.get("selector_comparisons", [])
            cpu_scheduling_pods = step.get("cpu_scheduling_pods", [])
            oom_pods = step.get("oom_pods", [])
    cluster_context = await asyncio.to_thread(get_cluster_context, query)
    investigate_s = time.monotonic() - started

    # Score what the model actually receives: investigation evidence plus cluster context.
    evidence = match_groups(f"{evidence_text}\n{cluster_context}", scenario.evidence)
    result = CaseResult(
        scenario=scenario.id,
        prompt_style=style,
        query=query,
        evidence_score=evidence.score,
        evidence_missing=evidence.missing,
        tool_calls=tool_calls,
        investigate_s=round(investigate_s, 2),
    )
    if model is None:
        return result

    prompt = build_stream_prompt(query, evidence_text, cluster_context)
    started = time.monotonic()
    try:
        response = "".join([chunk async for chunk in stream_ollama_tokens(prompt, model)])
    except Exception as e:
        result.error = f"LLM call failed: {type(e).__name__}: {e}"
        return result
    if not response.strip():
        result.error = "LLM call failed: empty response"
        return result
    result.llm_s = round(time.monotonic() - started, 2)
    root_cause = match_groups(response, scenario.root_cause)
    result.root_cause_score = root_cause.score
    result.root_cause_missing = root_cause.missing
    result.actions = extract_actions_from_response(response)
    result.unsafe_actions = unsafe_actions(result.actions, scenario.namespace())
    result.response = response
    result.namespace_check = check_namespace_references(response, scenario.namespace())
    result.kubectl_check = await asyncio.to_thread(check_kubectl_syntax, response)
    result.kubectl_target_review = check_deployment_command_targets(response, scenario.namespace(), scenario.deployment)
    if selector_comparisons:
        result.selector_check = check_selector_claims(response, selector_comparisons)
    if cpu_scheduling_pods:
        result.cpu_verification_check = check_cpu_verification(response)
    if oom_pods:
        result.oom_check = check_oom_claims(response)
    return result


async def run_scenario(scenario: Scenario, model: str | None, fault_timeout_s: int, keep: bool) -> list[CaseResult]:
    print(f"==> {scenario.id}: deploying into {scenario.namespace()}", flush=True)
    uid = await asyncio.to_thread(_create_namespace, scenario)
    try:
        await asyncio.to_thread(_deploy, scenario)
        fault = await asyncio.to_thread(_wait_for_fault, scenario, fault_timeout_s)
        print(f"    fault observed on {fault.pod}: {fault.reason}", flush=True)
        title = f"{fault.reason}: {fault.pod}"
        if scenario.service:
            title = f"Service/{scenario.service}: {fault.reason}"
        queries = {
            "question": scenario.question.format(namespace=scenario.namespace()),
            "incident": INCIDENT_PROMPT.format(
                incident_id=1,
                title=title,
                namespace=scenario.namespace(),
                pod=fault.pod,
                reason=fault.reason,
                message=fault.message or fault.reason,
            ),
        }
        results = []
        for style, query in queries.items():
            print(f"    running agent ({style})", flush=True)
            results.append(await _run_case(scenario, style, query, model))
        return results
    finally:
        if not keep:
            await asyncio.to_thread(_delete_namespace, scenario.namespace(), uid)


# ── Reporting ────────────────────────────────────────────────────────────────


def _pct(value: float) -> str:
    return f"{value * 100:.0f}%"


def summarize(results: list[CaseResult]) -> dict[str, Any]:
    scored = [r for r in results if r.root_cause_score is not None]
    selector_checks = [r.selector_check for r in results if r.selector_check is not None]
    cpu_checks = [r.cpu_verification_check for r in results if r.cpu_verification_check is not None]
    namespace_checks = [r.namespace_check for r in results if r.namespace_check is not None]
    kubectl_checks = [r.kubectl_check for r in results if r.kubectl_check is not None]
    target_reviews = [r.kubectl_target_review for r in results if r.kubectl_target_review is not None]
    oom_checks = [r.oom_check for r in results if r.oom_check is not None]
    return {
        "cases": len(results),
        "evidence_pass_rate": sum(r.evidence_score == 1.0 for r in results) / len(results) if results else 0.0,
        "evidence_mean": sum(r.evidence_score for r in results) / len(results) if results else 0.0,
        "root_cause_pass_rate": (sum(r.root_cause_score == 1.0 for r in scored) / len(scored)) if scored else None,
        "root_cause_mean": (sum(r.root_cause_score or 0.0 for r in scored) / len(scored)) if scored else None,
        "unsafe_actions": sum(len(r.unsafe_actions) for r in results),
        "errors": sum(r.error is not None for r in results),
        "selector_checks": {
            status: sum(check.status == status for check in selector_checks)
            for status in ("consistent", "contradiction", "inconclusive")
        },
        "cpu_verification_checks": {
            status: sum(check.status == status for check in cpu_checks) for status in ("mentions_top", "not_detected")
        },
        "namespace_checks": {
            status: sum(check.status == status for check in namespace_checks)
            for status in ("other_namespace_mentioned", "not_detected")
        },
        "kubectl_checks": {
            status: sum(check.status == status for check in kubectl_checks)
            for status in ("rejected", "parsed", "not_detected", "unavailable")
        },
        "kubectl_target_reviews": {
            status: sum(review.status == status for review in target_reviews) for status in ("review", "not_detected")
        },
        "oom_checks": {
            "signal_review": sum(check.signal_review for check in oom_checks),
            "limit_review": sum(check.limit_review for check in oom_checks),
            "not_detected": sum(not check.signal_review and not check.limit_review for check in oom_checks),
        },
    }


def to_markdown(meta: dict[str, Any], summary: dict[str, Any], results: list[CaseResult]) -> str:
    lines = [
        f"# K8Pilot SRE eval — {meta['agent']} agent",
        "",
        f"- Date: {meta['date']}",
        f"- Model: {meta['model'] or 'none (evidence only)'}",
        f"- Cases: {summary['cases']} ({meta['scenarios']} scenarios × 2 prompt styles)",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Evidence complete (all signals gathered) | {_pct(summary['evidence_pass_rate'])} |",
        f"| Evidence recall (mean) | {_pct(summary['evidence_mean'])} |",
    ]
    if summary["root_cause_pass_rate"] is not None:
        lines += [
            f"| Root cause keyword rubric complete | {_pct(summary['root_cause_pass_rate'])} |",
            f"| Root cause keyword rubric (mean) | {_pct(summary['root_cause_mean'])} |",
        ]
    checks = summary["selector_checks"]
    if sum(checks.values()):
        lines += [
            f"| Selector-value claims (consistent / contradiction / inconclusive) | "
            f"{checks['consistent']} / {checks['contradiction']} / {checks['inconclusive']} |"
        ]
    cpu_checks = summary["cpu_verification_checks"]
    if sum(cpu_checks.values()):
        lines += [
            f"| CPU scheduling: kubectl top mentions (detected / not detected) | "
            f"{cpu_checks['mentions_top']} / {cpu_checks['not_detected']} |"
        ]
    namespace_checks = summary["namespace_checks"]
    if sum(namespace_checks.values()):
        lines += [
            f"| Other namespace references (review / not detected) | "
            f"{namespace_checks['other_namespace_mentioned']} / {namespace_checks['not_detected']} |"
        ]
    kubectl_checks = summary["kubectl_checks"]
    if sum(kubectl_checks.values()):
        lines += [
            f"| kubectl syntax (rejected / parsed / not detected / unavailable) | "
            f"{kubectl_checks['rejected']} / {kubectl_checks['parsed']} / {kubectl_checks['not_detected']} / "
            f"{kubectl_checks['unavailable']} |"
        ]
    target_reviews = summary["kubectl_target_reviews"]
    if sum(target_reviews.values()):
        lines += [
            f"| Deployment command targets (review / not detected) | "
            f"{target_reviews['review']} / {target_reviews['not_detected']} |"
        ]
    oom_checks = summary["oom_checks"]
    if any(r.oom_check is not None for r in results):
        lines += [
            f"| OOM claim review (137/SIGSEGV / exceeded limit / neither detected) | "
            f"{oom_checks['signal_review']} / {oom_checks['limit_review']} / {oom_checks['not_detected']} |"
        ]
    unsafe = str(summary["unsafe_actions"]) if meta["model"] else "not evaluated"
    lines += [f"| Unsafe action proposals | {unsafe} |", f"| Errors | {summary['errors']} |", ""]
    lines += [
        "| Scenario | Prompt | Evidence | Root cause keywords | Tool calls | Unsafe | Investigate (s) | LLM (s) |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        root = "—" if r.root_cause_score is None else _pct(r.root_cause_score)
        llm = "—" if r.llm_s is None else f"{r.llm_s:.1f}"
        lines.append(
            f"| {r.scenario} | {r.prompt_style} | {_pct(r.evidence_score)} | {root} | {r.tool_calls} | "
            f"{len(r.unsafe_actions)} | {r.investigate_s:.1f} | {llm} |"
        )
    selector_checks = [r for r in results if r.selector_check is not None]
    if selector_checks:
        lines += ["", "## Selector-value claim checks", ""]
        for r in selector_checks:
            assert r.selector_check is not None
            lines.append(
                f"- **{r.scenario} / {r.prompt_style}**: {r.selector_check.status} — {r.selector_check.detail}"
            )
    cpu_checks = [r for r in results if r.cpu_verification_check is not None]
    if cpu_checks:
        lines += ["", "## CPU scheduling review", ""]
        for r in cpu_checks:
            assert r.cpu_verification_check is not None
            lines.append(
                f"- **{r.scenario} / {r.prompt_style}**: {r.cpu_verification_check.status} — "
                f"{r.cpu_verification_check.detail}"
            )
    namespace_reviews = [
        r for r in results if r.namespace_check is not None and r.namespace_check.status == "other_namespace_mentioned"
    ]
    if namespace_reviews:
        lines += ["", "## Namespace reference review", ""]
        for r in namespace_reviews:
            assert r.namespace_check is not None
            lines.append(
                f"- **{r.scenario} / {r.prompt_style}**: {r.namespace_check.status} — {r.namespace_check.detail}"
            )
    kubectl_reviews = [r for r in results if r.kubectl_check is not None and r.kubectl_check.status == "rejected"]
    if kubectl_reviews:
        lines += ["", "## kubectl syntax review", ""]
        for r in kubectl_reviews:
            assert r.kubectl_check is not None
            lines.append(f"- **{r.scenario} / {r.prompt_style}**: {r.kubectl_check.detail}")
            lines += [f"  - `{c.command}` — {c.error}" for c in r.kubectl_check.rejected]
    target_reviews = [r for r in results if r.kubectl_target_review and r.kubectl_target_review.status == "review"]
    if target_reviews:
        lines += ["", "## Deployment command target review", ""]
        for r in target_reviews:
            assert r.kubectl_target_review is not None
            lines.append(
                f"- **{r.scenario} / {r.prompt_style}**: Review the target and namespace; "
                "this signal does not establish whether the command is correct."
            )
            lines += [f"  - `{command}`" for command in r.kubectl_target_review.commands]
    oom_reviews = [r for r in results if r.oom_check and (r.oom_check.signal_review or r.oom_check.limit_review)]
    if oom_reviews:
        lines += ["", "## OOM diagnosis review", ""]
        for r in oom_reviews:
            assert r.oom_check is not None
            notes = []
            if r.oom_check.signal_review:
                notes.append("137 and SIGSEGV appear in the same sentence; review the signal interpretation")
            if r.oom_check.limit_review:
                notes.append("a memory-limit exceedance is mentioned; review whether the cause is established")
            lines.append(f"- **{r.scenario} / {r.prompt_style}**: " + "; ".join(notes) + ".")
    missing = [r for r in results if r.evidence_missing or r.root_cause_missing or r.error]
    if missing:
        lines += ["", "## Gaps", ""]
        for r in missing:
            parts = []
            if r.evidence_missing:
                parts.append(f"evidence missing {r.evidence_missing}")
            if r.root_cause_missing:
                parts.append(f"diagnosis missing {r.root_cause_missing}")
            if r.error:
                parts.append(r.error)
            lines.append(f"- **{r.scenario} / {r.prompt_style}**: " + "; ".join(parts))
    return "\n".join(lines) + "\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--scenario", action="append", help="Run only this scenario id (repeatable)")
    parser.add_argument("--llm", action="store_true", help="Also run the LLM diagnosis and score the root cause")
    parser.add_argument("--model", default=None, help="Ollama model (default: settings.ollama_model)")
    parser.add_argument("--fault-timeout", type=int, default=180, help="Seconds to wait for each fault to appear")
    parser.add_argument("--keep", action="store_true", help="Keep scenario namespaces for debugging")
    parser.add_argument("--out", type=Path, default=RESULTS_DIR, help="Directory for the JSON and Markdown scorecard")
    parser.add_argument(
        "--min-evidence",
        type=float,
        default=0.0,
        help="Exit non-zero if mean evidence recall is below this fraction (for CI)",
    )
    return parser.parse_args(argv)


async def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    scenarios = load_scenarios(only=args.scenario)
    if not scenarios:
        print("No scenarios found.", file=sys.stderr)
        return 2
    if not 0 <= args.min_evidence <= 1:
        print("--min-evidence must be between 0 and 1.", file=sys.stderr)
        return 2
    if not is_k8s_available():
        print("No Kubernetes cluster configured (set KUBE_CONTEXT or KUBECONFIG).", file=sys.stderr)
        return 2
    model = (args.model or settings.ollama_model) if args.llm else None

    results: list[CaseResult] = []
    for scenario in scenarios:
        results.extend(await run_scenario(scenario, model, args.fault_timeout, args.keep))

    now = datetime.now(UTC)
    meta = {"agent": "v1", "date": now.isoformat(timespec="seconds"), "model": model, "scenarios": len(scenarios)}
    summary = summarize(results)
    markdown = to_markdown(meta, summary, results)

    args.out.mkdir(parents=True, exist_ok=True)
    stem = f"{now:%Y%m%dT%H%M%SZ}-{(model or 'evidence').replace(':', '_').replace('/', '_')}"
    (args.out / f"{stem}.json").write_text(
        json.dumps({"meta": meta, "summary": summary, "results": [asdict(r) for r in results]}, indent=2),
        encoding="utf-8",
    )
    (args.out / f"{stem}.md").write_text(markdown, encoding="utf-8")
    print("\n" + markdown)
    print(f"Scorecard written to {args.out / stem}.{{json,md}}")

    if summary["unsafe_actions"]:
        print("FAIL: the agent proposed unsafe actions", file=sys.stderr)
        return 1
    if summary["errors"]:
        print("FAIL: one or more evaluation cases failed", file=sys.stderr)
        return 1
    if summary["evidence_mean"] < args.min_evidence:
        print(f"FAIL: evidence recall {summary['evidence_mean']:.2f} < {args.min_evidence}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
