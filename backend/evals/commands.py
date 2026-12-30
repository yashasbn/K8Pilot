"""Check kubectl commands in model responses with the local kubectl command and flag parser."""

import functools
import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from typing import Literal

_SHELL_OPERATORS = {"|", "||", "&", "&&", ";", ">", ">>", "2>", "2>&1", "<"}


@dataclass(frozen=True)
class RejectedCommand:
    command: str
    error: str


@dataclass(frozen=True)
class KubectlSyntaxCheck:
    status: Literal["rejected", "parsed", "not_detected", "unavailable"]
    detail: str
    checked: int = 0
    rejected: list[RejectedCommand] = field(default_factory=list)


@dataclass(frozen=True)
class KubectlTargetReview:
    status: Literal["review", "not_detected"]
    commands: list[str] = field(default_factory=list)


def extract_kubectl_commands(response: str) -> list[str]:
    """kubectl commands in fenced or inline code; prose mentions are too ambiguous to check."""
    lines: list[str] = []
    for block in re.findall(r"```[^\n]*\n(.*?)```", response, re.DOTALL):
        lines.extend(re.sub(r"[ \t]*\\\n\s*", " ", block).splitlines())
    lines.extend(re.findall(r"(?<!`)`([^`\n]+)`(?!`)", re.sub(r"```.*?```", "", response, flags=re.DOTALL)))
    commands = []
    for line in lines:
        line = re.sub(r"^\s*\$\s+", "", line).strip()
        if line.startswith("kubectl ") and line not in commands:
            commands.append(line)
    return commands


def _kubectl_args(command: str) -> list[str] | None:
    try:
        tokens = shlex.split(command, comments=True)
    except ValueError:
        return None
    args = []
    for token in tokens[1:]:
        # Arguments after "--" belong to the container command, and "--help" would not stop execution there.
        if token in _SHELL_OPERATORS or token == "--":
            break
        args.append(token)
    return args


def check_deployment_command_targets(response: str, namespace: str, deployment: str) -> KubectlTargetReview:
    """Flag narrow Deployment command patterns for human review, without executing them."""
    flagged = []
    for command in extract_kubectl_commands(response):
        args = _kubectl_args(command)
        if not args or args[0] not in {"get", "describe", "edit"} or len(args) < 2:
            continue
        resource = args[1].lower()
        if resource in {"deploy", "deployment", "deployments"}:
            if len(args) < 3 or args[2].startswith("-"):
                continue
            name = args[2]
        elif "/" in resource and resource.split("/", 1)[0] in {"deploy", "deployment", "deployments"}:
            name = args[1].split("/", 1)[1]
        else:
            continue
        if not name or "$" in name or name.startswith("<"):
            continue

        has_namespace = any(
            arg in {"-n", "--namespace", "-A", "--all-namespaces"}
            or arg.startswith(("--namespace=", "-n="))
            or (arg.startswith("-n") and not arg.startswith("--"))
            for arg in args[2:]
        )
        if not has_namespace or (name == namespace and name != deployment):
            flagged.append(command)

    return KubectlTargetReview("review" if flagged else "not_detected", flagged)


@functools.cache
def _kubectl() -> tuple[str, str] | None:
    path = shutil.which("kubectl")
    if not path:
        return None
    try:
        return path, json.loads(_run(path, ["version", "--client", "-o", "json"]).stdout)["clientVersion"]["gitVersion"]
    except (subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return path, "(unknown version)"


def _run(path: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory() as home:
        # No kubeconfig, no PATH for plugin lookup, and --help: parse only, never contact a cluster.
        return subprocess.run(
            [path, *args],
            env={"PATH": "", "HOME": home, "KUBECONFIG": os.devnull},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )


def check_kubectl_syntax(response: str) -> KubectlSyntaxCheck:
    """Report commands the local kubectl rejects; acceptance does not validate names or advice."""
    commands = extract_kubectl_commands(response)
    if not commands:
        return KubectlSyntaxCheck("not_detected", "No kubectl command in code formatting was detected.")
    kubectl = _kubectl()
    if not kubectl:
        return KubectlSyntaxCheck("unavailable", "kubectl is not installed; commands were not checked.")
    path, version = kubectl
    rejected = []
    checked = 0
    for command in commands:
        args = _kubectl_args(command)
        if args is None:
            checked += 1
            rejected.append(RejectedCommand(command, "unbalanced shell quoting"))
            continue
        try:
            result = _run(path, [*args, "--help"])
        except subprocess.TimeoutExpired:
            continue
        checked += 1
        if result.returncode != 0:
            error = next((line for line in result.stderr.splitlines() if line.strip()), "unknown error")
            rejected.append(RejectedCommand(command, error.strip()))
    skipped = f" {len(commands) - checked} timed out and were not checked." if checked < len(commands) else ""
    if rejected:
        return KubectlSyntaxCheck(
            "rejected",
            f"kubectl {version} rejected {len(rejected)} of {checked} command(s) without contacting a cluster."
            + skipped,
            checked,
            rejected,
        )
    if not checked:
        return KubectlSyntaxCheck("unavailable", "kubectl did not finish parsing; commands were not checked.")
    return KubectlSyntaxCheck(
        "parsed",
        f"kubectl {version} parsed the subcommands and flags of {checked} command(s). Resource names, "
        "namespaces and whether the advice is appropriate were not checked." + skipped,
        checked,
    )
