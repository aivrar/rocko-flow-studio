"""Pure DAG logic: Kahn ordering, validation and deterministic simulation."""
from __future__ import annotations

import hashlib
import re

STEP_TYPES = ("rocko_app_tool", "transform", "branch", "gate", "parallel_group", "notify")
DEFAULT_ESTIMATE_S = {
    "rocko_app_tool": 45, "transform": 5, "branch": 2,
    "gate": 60, "parallel_group": 1, "notify": 3,
}
MAX_STEPS = 40
MAX_EDGES = 80
MAX_ISSUES = 60
REF_PATTERN = re.compile(r"\{\{\s*steps\.([A-Za-z0-9_-]+)[^{}]*\}\}")
REF_FIELDS = ("arguments_json", "expression", "message", "criteria")


def adjacency(doc):
    """Return (children, parents) keyed by step id, ignoring dangling edges."""
    ids = [step["id"] for step in doc["steps"]]
    children = {i: [] for i in ids}
    parents = {i: [] for i in ids}
    for edge in doc["edges"]:
        a, b = edge["from_step"], edge["to_step"]
        if a in children and b in children:
            children[a].append(b)
            parents[b].append(a)
    return children, parents


def topo_sort(doc):
    """Kahn's algorithm. Returns (order, level_by_id, unsorted_ids)."""
    children, parents = adjacency(doc)
    indegree = {i: len(parents[i]) for i in parents}
    level = {i: 0 for i, degree in indegree.items() if degree == 0}
    queue = list(level)
    order = []
    while queue:
        node = queue.pop(0)
        order.append(node)
        for child in children[node]:
            level[child] = max(level.get(child, 0), level[node] + 1)
            indegree[child] -= 1
            if indegree[child] == 0:
                queue.append(child)
    done = set(order)
    return order, {i: level[i] for i in order}, [i for i in indegree if i not in done]


def reaches(children, start, goal) -> bool:
    stack, seen = [start], set()
    while stack:
        node = stack.pop()
        if node == goal:
            return True
        if node not in seen:
            seen.add(node)
            stack.extend(children.get(node, ()))
    return False


def ancestors(parents, node) -> set:
    seen, stack = set(), list(parents.get(node, ()))
    while stack:
        item = stack.pop()
        if item not in seen:
            seen.add(item)
            stack.extend(parents.get(item, ()))
    return seen


def input_refs(step) -> list[str]:
    config = step.get("config", {})
    refs = [str(value).split(".", 1)[0] for value in config.get("inputs", [])]
    for field in REF_FIELDS:
        refs.extend(REF_PATTERN.findall(config.get(field, "")))
    return list(dict.fromkeys(refs))


def estimate_ms(step) -> int:
    seconds = step.get("config", {}).get("estimate_s") or DEFAULT_ESTIMATE_S[step["type"]]
    return int(seconds) * 1000


def analyze(doc) -> dict:
    """Validate a flow document and describe its shape."""
    steps = {step["id"]: step for step in doc["steps"]}
    children, parents = adjacency(doc)
    order, level, unsorted = topo_sort(doc)
    issues = []

    def issue(severity, code, message, step_id=""):
        issues.append({"severity": severity, "code": code, "message": message, "step_id": step_id})

    if not steps:
        issue("error", "flow.empty", "The flow has no steps yet.")
    for edge in doc["edges"]:
        if edge["from_step"] not in steps or edge["to_step"] not in steps:
            issue("error", "graph.dangling", "An edge references a missing step.")
    cycle = [i for i in unsorted if any(reaches(children, c, i) for c in children[i])]
    for step_id in cycle:
        issue("error", "graph.cycle", f"'{step_id}' is part of a dependency cycle.", step_id)
    for step_id in unsorted:
        if step_id not in cycle:
            issue("error", "graph.unreachable",
                  f"'{step_id}' can never run because it waits on a cycle.", step_id)

    for step_id, step in steps.items():
        config = step.get("config", {})
        kind = step["type"]
        if len(steps) > 1 and not children[step_id] and not parents[step_id]:
            issue("warning", "graph.orphan", f"'{step_id}' is not connected to anything.", step_id)
        upstream = ancestors(parents, step_id)
        for ref in input_refs(step):
            if ref not in steps:
                issue("error", "input.missing_ref", f"'{step_id}' reads unknown step '{ref[:48]}'.", step_id)
            elif ref not in upstream:
                issue("error", "input.not_upstream",
                      f"'{step_id}' reads '{ref}', which does not run before it.", step_id)
        if kind == "rocko_app_tool" and not all(config.get(k, "").strip() for k in ("app_id", "tool_name")):
            issue("error", "config.tool_target", f"'{step_id}' needs an app id and a tool name.", step_id)
        if kind == "branch":
            conditions = {e["condition"] for e in doc["edges"]
                          if e["from_step"] == step_id and e["condition"]}
            if len(conditions) < 2:
                issue("warning", "config.branch",
                      f"Branch '{step_id}' has fewer than two conditioned paths.", step_id)
        required = {"transform": "expression", "gate": "criteria",
                    "notify": "message", "branch": "expression"}.get(kind)
        if required and not config.get(required):
            issue("warning", f"config.{required}", f"'{step_id}' has no {required}.", step_id)
        if estimate_ms(step) > step["timeout_s"] * 1000:
            issue("warning", "config.timeout",
                  f"'{step_id}' is expected to outlast its {step['timeout_s']}s timeout.", step_id)

    waves = []
    for step_id in order:
        while len(waves) <= level[step_id]:
            waves.append([])
        waves[level[step_id]].append(step_id)

    # Longest path by estimated duration over the sortable part of the graph.
    finish, previous = {}, {}
    for step_id in order:
        best = max(parents[step_id], key=lambda p: finish.get(p, 0), default=None)
        previous[step_id] = best
        finish[step_id] = estimate_ms(steps[step_id]) + finish.get(best, 0)
    critical = []
    node = max(finish, key=finish.get, default=None)
    critical_ms = finish.get(node, 0)
    while node is not None:
        critical.append(node)
        node = previous[node]
    critical.reverse()

    errors = sum(1 for item in issues if item["severity"] == "error")
    issues.sort(key=lambda item: item["severity"] != "error")
    return {
        "valid": errors == 0,
        "error_count": errors,
        "warning_count": len(issues) - errors,
        "issues": issues[:MAX_ISSUES],
        "order": order,
        "waves": waves,
        "critical_path": critical,
        "critical_path_ms": critical_ms,
        "depth": len(waves),
        "width": max((len(w) for w in waves), default=0),
    }


def branch_conditions(doc, step_id) -> list[str]:
    found = [e["condition"] for e in doc["edges"] if e["from_step"] == step_id and e["condition"]]
    return list(dict.fromkeys(found))


def _mock_output(flow_id, step, choice) -> str:
    digest = hashlib.sha256(f"{flow_id}:{step['id']}:{step['type']}".encode()).hexdigest()[:8]
    config = step.get("config", {})
    kind = step["type"]
    if kind == "rocko_app_tool":
        target = f"{config.get('app_id', '?')}.{config.get('tool_name', '?')}"
        return f"mock ok from {target} (receipt {digest})"
    if kind == "branch":
        return f"took '{choice}'" if choice else "no conditions; all paths open"
    if kind == "gate":
        return f"gate assumed approved by {config.get('approver') or 'approver'} (simulation only)"
    if kind == "notify":
        return f"would notify {config.get('channel') or 'default channel'}; nothing sent"
    if kind == "parallel_group":
        return "fan-out ready"
    return f"mock value {digest}"


def simulate(flow_id, doc, branch_choices=None, fail_steps=None) -> dict:
    """Deterministic dependency-driven dry run. Executes nothing."""
    analysis = analyze(doc)
    if not analysis["valid"]:
        raise ValueError(next(i["message"] for i in analysis["issues"] if i["severity"] == "error"))
    steps = {step["id"]: step for step in doc["steps"]}
    branch_choices = dict(branch_choices or {})
    fail_steps = dict.fromkeys(fail_steps or ())
    for step_id in fail_steps:
        if step_id not in steps:
            raise ValueError(f"fail_steps names unknown step '{step_id}'.")
    for step_id, choice in branch_choices.items():
        if step_id not in steps or steps[step_id]["type"] != "branch":
            raise ValueError(f"'{step_id}' is not a branch step.")
        if choice not in branch_conditions(doc, step_id):
            raise ValueError(f"'{choice}' is not a condition on branch '{step_id}'.")

    incoming = {i: [] for i in steps}
    for edge in doc["edges"]:
        incoming[edge["to_step"]].append(edge)
    results, chosen = {}, {}
    wave_of = {step_id: n for n, wave in enumerate(analysis["waves"]) for step_id in wave}

    for step_id in analysis["order"]:
        step = steps[step_id]
        edges = incoming[step_id]
        blocked = [e for e in edges
                   if results[e["from_step"]]["status"] in ("failed", "timeout", "blocked")]
        active = []
        for edge in edges:
            source = edge["from_step"]
            if results[source]["status"] != "passed":
                continue
            taken = chosen.get(source)
            if taken and edge["condition"] and edge["condition"] != taken:
                continue
            active.append(edge)
        start = max((results[e["from_step"]]["end_ms"] for e in edges), default=0)
        duration, attempts, output, choice = 0, 0, "", None
        if blocked:
            status = "blocked"
            output = f"waiting on failed step '{blocked[0]['from_step']}'"
        elif edges and not active:
            status = "skipped"
            output = "branch not taken"
        else:
            estimate = estimate_ms(step)
            limit = step["timeout_s"] * 1000
            if step_id in fail_steps or estimate > limit:
                status = "timeout" if estimate > limit else "failed"
                attempts = step["retry_count"] + 1
                duration = min(estimate, limit) * attempts
                output = f"{status} after {attempts} attempt(s)"
            else:
                status, attempts, duration = "passed", 1, estimate
                if step["type"] == "branch":
                    options = branch_conditions(doc, step_id)
                    default = step["config"].get("default_branch")
                    choice = branch_choices.get(step_id) or (
                        default if default in options else (options[0] if options else None))
                    chosen[step_id] = choice
                output = _mock_output(flow_id, step, choice)
        results[step_id] = {
            "step_id": step_id, "name": step["name"], "type": step["type"], "status": status,
            "wave": wave_of[step_id] + 1, "start_ms": start, "end_ms": start + duration,
            "duration_ms": duration, "attempts": attempts, "output": output,
        }

    trace = [results[i] for i in analysis["order"]]
    bad = any(r["status"] in ("failed", "timeout", "blocked") for r in trace)
    return {
        "status": "failed" if bad else "passed",
        "steps": trace,
        "waves": [{"wave": n + 1, "step_ids": wave} for n, wave in enumerate(analysis["waves"])],
        "wall_clock_ms": max((r["end_ms"] for r in trace), default=0),
        "serial_ms": sum(r["duration_ms"] for r in trace),
    }
