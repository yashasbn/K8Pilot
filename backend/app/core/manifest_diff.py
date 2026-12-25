import re
from collections.abc import Iterator
from itertools import islice, zip_longest
from typing import Any

PREVIEW_KINDS = {
    ("apps/v1", "Deployment"),
    ("apps/v1", "StatefulSet"),
    ("apps/v1", "DaemonSet"),
    ("v1", "Service"),
    ("networking.k8s.io/v1", "Ingress"),
}
_MAX_CHANGES = 100
_MISSING = object()
_IGNORED_METADATA = {"managedFields", "resourceVersion", "generation", "creationTimestamp", "uid", "selfLink"}
_VISIBLE_STRINGS = re.compile(
    r"/spec/(?:type|ports/[0-9]+/(?:protocol|targetPort)|template/spec/(?:initContainers|containers)/[0-9]+/image)"
)


def _display(value: Any, path: str) -> str | None:
    if value is _MISSING:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    # Never echo arbitrary strings or subtrees such as env values or annotations.
    if isinstance(value, str) and _VISIBLE_STRINGS.fullmatch(path):
        return value
    return "Hidden"


def _changes(before: Any, after: Any, path: str = "") -> Iterator[dict[str, str | None]]:
    if before is _MISSING and isinstance(after, dict | list) and after:
        before = type(after)()
    if after is _MISSING and isinstance(before, dict | list) and before:
        after = type(before)()
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys()):
            if (not path and key == "status") or (path == "/metadata" and key in _IGNORED_METADATA):
                continue
            segment = key.replace("~", "~0").replace("/", "~1")
            yield from _changes(before.get(key, _MISSING), after.get(key, _MISSING), f"{path}/{segment}")
    elif isinstance(before, list) and isinstance(after, list):
        for index, (old, new) in enumerate(zip_longest(before, after, fillvalue=_MISSING)):
            yield from _changes(old, new, f"{path}/{index}")
    elif type(before) is not type(after) or before != after:
        yield {"path": path, "before": _display(before, path), "after": _display(after, path)}


def manifest_diff(live: dict[str, Any], proposed: dict[str, Any]) -> dict[str, Any]:
    """Compare the server's objects, not the YAML text or a client-side merge."""
    changes = list(islice(_changes(live, proposed), _MAX_CHANGES + 1))
    return {
        "resource": f"{live['kind']}/{live['metadata']['name']}",
        "namespace": live["metadata"]["namespace"],
        "changes": changes[:_MAX_CHANGES],
        "truncated": len(changes) > _MAX_CHANGES,
    }
