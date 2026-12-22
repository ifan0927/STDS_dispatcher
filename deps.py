"""Parse STDS issue dependencies and detect cycles between work stages."""

import re
from collections.abc import Iterable

_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.*)$")
_FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})")
_DIRECTIVE = re.compile(r"(Depends-on|Resume-after):[ \t]+#([1-9][0-9]*)[ \t]+(merged|prototype-ok)")
_KINDS = {
    ("Depends-on", "merged"): "merged",
    ("Depends-on", "prototype-ok"): "prototype",
    ("Resume-after", "merged"): "resume",
}
# Fail closed for misspellings and unsupported directives. Ordinary prose,
# including human-readable #123 references, has no scheduling effect.
_LOOKS_LIKE_DIRECTIVE = re.compile(
    r"(?i)^(?:[-*+]\s+)?(?:depends?(?:[-_]|\s+on\b)|resum[e]?(?:[-_]|\s+after\b)"
    r"|[a-z][a-z_-]*\s*[:：]\s*#)"
)


def parse(body: str, native: Iterable[int] = ()) -> dict[str, list[int]]:
    """Read only literal lines under 相依. Native blockers also require merge.

    An empty resume list is meaningful: the scheduler must leave a passed
    prototype waiting for the planner to specify its backend issues.
    """
    result = {"merged": set(), "prototype": set(), "resume": set()}
    for number in native:
        if type(number) is not int or number <= 0:
            raise ValueError("invalid native dependency")
        result["merged"].add(number)
    active = False
    fence = ""
    comment = False
    for lineno, line in enumerate((body or "").splitlines(), 1):
        stripped = line.strip()
        if fence:
            if stripped.startswith(fence) and not stripped.strip(fence[0]):
                fence = ""
            continue
        if comment or stripped.startswith("<!--"):
            comment = "-->" not in stripped
            continue
        if match := _FENCE.match(line):
            fence = match[1]
            continue
        if match := _HEADING.match(line):
            active = match[1].rstrip("# \t").rstrip(":：") == "相依"
            continue
        if not active or not _LOOKS_LIKE_DIRECTIVE.match(stripped):
            continue
        match = _DIRECTIVE.fullmatch(stripped)
        if not match or (match[1], match[3]) not in _KINDS:
            raise ValueError(f"invalid STDS dependency at line {lineno}")
        directive, target, condition = match.groups()
        key = _KINDS[directive, condition]
        result[key].add(int(target))
    return {key: sorted(values) for key, values in result.items()}


def cycles(mapping: dict[int, dict[str, list[int]]]) -> set[int]:
    """Return just the issues in a cycle, not others waiting downstream.

    Use two milestones per issue. Starting constraints precede prototype
    approval, whereas resume constraints only precede merge. For example,
    #97 approved -> #99 merged -> #97 merged is a valid ordering.
    """
    edges = {(n, phase): set() for n in mapping for phase in ("prototype", "merged")}
    for n, spec in mapping.items():
        start = edges[n, "prototype"]
        start.update(
            (k, kind) for kind in ("merged", "prototype") for k in spec.get(kind, ()) if k in mapping
        )
        done = edges[n, "merged"]
        done.add((n, "prototype"))
        done.update((k, "merged") for k in spec.get("resume", ()) if k in mapping)

    # Iterative Kosaraju avoids both recursion limits and counting descendants
    # as members of a cycle. Unknown/external references are checked by caller.
    reverse = {v: set() for v in edges}
    for v, neighbors in edges.items():
        for w in neighbors:
            reverse[w].add(v)
    order, seen = [], set()
    for root in edges:
        stack = [(root, False)]
        while stack:
            v, leaving = stack.pop()
            if leaving:
                order.append(v)
            elif v not in seen:
                seen.add(v)
                stack.append((v, True))
                stack.extend((w, False) for w in edges[v] if w not in seen)
    blocked = set()
    for root in reversed(order):
        if root not in seen:
            continue
        component = set()
        todo = [root]
        while todo:
            v = todo.pop()
            if v in seen:
                seen.remove(v)
                component.add(v)
                todo.extend(reverse[v])
        if len(component) > 1 or root in edges[root]:
            blocked.update(n for n, _ in component)
    return blocked
