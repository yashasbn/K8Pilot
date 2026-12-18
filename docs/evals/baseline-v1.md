# SRE evidence evaluation baseline

On 2026-12-18, four failure scenarios were run against Minikube, using both a
workload question and an incident-style prompt for each scenario.

| Agent | Evidence recall | Complete cases |
|---|---:|---:|
| Before investigation improvements | 0% | 0/8 |
| After investigation improvements | 100% | 8/8 |

These are keyword-based evidence checks on a small scenario set, not a measure
of real-world diagnostic accuracy. The runs used opaque namespace names to
avoid leaking scenario names into the evidence. The improved agent recognizes
incident pod references, inspects deployment-owned pods, and includes container
termination information and logs when available.

No LLM diagnosis or action safety score was obtained: local llama3 could not
reliably load within the available resources. See
[CONTRIBUTING.md](../../CONTRIBUTING.md#sre-evaluation-scenarios) for how to
run the evaluations.
