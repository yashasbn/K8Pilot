"""Narrow, evidence-based checks on explicit natural-language claims."""

import re
from dataclasses import dataclass
from typing import Literal

from app.core.diagnosis import SelectorComparison


@dataclass(frozen=True)
class SelectorCheck:
    status: Literal["consistent", "contradiction", "inconclusive"]
    detail: str


@dataclass(frozen=True)
class CPUVerificationCheck:
    status: Literal["mentions_top", "not_detected"]
    detail: str


def check_cpu_verification(response: str) -> CPUVerificationCheck:
    """Flag mentions for review without judging whether the surrounding advice is sound."""
    if re.search(r"\bkubectl\s+top\s+(?:nodes?|pods?)\b", response, re.IGNORECASE):
        return CPUVerificationCheck(
            "mentions_top",
            "Review whether this usage is presented as proof of schedulability: kubectl top reports live usage, "
            "not allocatable capacity minus assigned requests. It may still be useful as supplementary evidence.",
        )
    return CPUVerificationCheck(
        "not_detected",
        "No direct kubectl top node/pod command detected; this does not establish that the advice is correct.",
    )


def check_selector_claims(response: str, comparisons: list[SelectorComparison]) -> SelectorCheck:
    """Compare explicit selector/Pod assignments only; abstain on ambiguous evidence."""
    if len(comparisons) != 1 or comparisons[0]["pod_value"] is None:
        return SelectorCheck("inconclusive", "Requires exactly one observed mismatch with both values present.")
    comparison = comparisons[0]
    key = re.escape(comparison["key"])
    patterns = {
        "service": re.compile(
            rf"\b(?:service\s+)?selector\s*(?:(?:is|has|uses|=|:)\s*)?[`'\"]*{key}\s*[:=]\s*[`'\"]*([\w./-]+)",
            re.IGNORECASE,
        ),
        "pod": re.compile(
            rf"\bpod\s+labels?\s*(?:(?:is|has|uses|=|:)\s*)?[`'\"]*{key}\s*[:=]\s*[`'\"]*([\w./-]+)",
            re.IGNORECASE,
        ),
    }
    prose = re.sub(r"```[\s\S]*?```", "", response)
    claims: dict[str, set[str]] = {"service": set(), "pod": set()}
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", prose):
        if re.search(r"\b(?:if|might|may|could|would|should|change|update|patch|fix|set|example)\b", sentence, re.I):
            continue
        for side, pattern in patterns.items():
            for match in pattern.finditer(sentence):
                if re.search(r"\bnot\s+(?:the\s+)?$", sentence[: match.start()], re.I):
                    continue
                if re.match(
                    r"[`'\"]*\s+(?:(?:is|was|are|were)\s+not\b|(?:does|do)\s+not\s+(?:exist|apply|appear)\b)",
                    sentence[match.end() :],
                    re.I,
                ):
                    continue
                claims[side].add(match.group(1).rstrip("."))
    expected_service, expected_pod = comparison["service_value"], comparison["pod_value"]
    if expected_pod in claims["service"] or expected_service in claims["pod"]:
        return SelectorCheck(
            "contradiction",
            f"An explicit claim reverses the observed values: Service/{comparison['service']} selects "
            f"{comparison['key']}={expected_service}; Pod/{comparison['pod']} has {comparison['key']}={expected_pod}.",
        )
    if claims["service"] == {expected_service} and claims["pod"] == {expected_pod}:
        return SelectorCheck("consistent", "Both explicit value claims match the observed selector and Pod label.")
    return SelectorCheck("inconclusive", "The response does not unambiguously state both observed values.")
