"""Compile a validated flow into Agent Rocko workflow JSON or Mermaid text."""
from __future__ import annotations

import json

if __package__:
    from .engine import adjacency, analyze, branch_conditions
else:
    from engine import adjacency, analyze, branch_conditions

MAX_WORKLOADS = 64
SPEC_BYTE_BUDGET = 30_000
WORKER_PHASE = "operation.reasoning.worker"
TOOL_PHASE = "operation.application-service.worker"
REVIEW_PHASE = "operation.repository-analysis.reviewer"
PLACEHOLDERS = {
    "owner_capsule_id": "REPLACE_OWNER_CAPSULE_ID",
    "worker_capsule_id": "REPLACE_WORKER_CAPSULE_ID",
    "reviewer_capsule_id": "REPLACE_REVIEWER_CAPSULE_ID",
}


def _prompt(step, doc, limit) -> str:
    config = step["config"]
    kind = step["type"]
    head = {
        "rocko_app_tool": f"Call Rocko App tool {config.get('app_id')}.{config.get('tool_name')}"
                          f" for the step '{step['name']}' and report its receipt.",
        "transform": f"Perform the transformation '{step['name']}'.",
        "branch": f"Evaluate the branch '{step['name']}' and state which one condition applies.",
        "gate": f"Check the approval gate '{step['name']}' and report PASS or BLOCKED with evidence."
                " Do not approve on a person's behalf.",
        "notify": f"Draft the notification for '{step['name']}'. Do not claim it was sent.",
    }[kind]
    lines = [head]
    for label, key in (("Arguments", "arguments_json"), ("Expression", "expression"),
                       ("Criteria", "criteria"), ("Approver", "approver"),
                       ("Channel", "channel"), ("Message", "message")):
        if config.get(key):
            lines.append(f"{label}: {config[key]}")
    if kind == "branch":
        lines.append("Allowed conditions: " + ", ".join(branch_conditions(doc, step["id"])))
    types = {s["id"]: s["type"] for s in doc["steps"]}
    for edge in doc["edges"]:
        if edge["to_step"] == step["id"] and edge["condition"] and types[edge["from_step"]] == "branch":
            lines.append(f"Run only if '{edge['from_step']}' chose '{edge['condition']}';"
                         " otherwise report SKIPPED.")
    lines.append(f"Retry at most {step['retry_count']} time(s). Return concrete completion evidence.")
    text = "\n".join(lines)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _effective_parents(doc, elided):
    """Parents of each step with structural (elided) steps collapsed away."""
    _, parents = adjacency(doc)

    def resolve(step_id, seen):
        found = []
        for parent in parents[step_id]:
            if parent in seen:
                continue
            seen.add(parent)
            found.extend(resolve(parent, seen) if parent in elided else [parent])
        return found

    return {step_id: list(dict.fromkeys(resolve(step_id, set()))) for step_id in parents}


def compile_workflow(flow, *, owner="", worker="", reviewer="", review_mode="final",
                     max_output_tokens=8192) -> dict:
    """Return the create_workflow payload plus warnings. Raises ValueError."""
    analysis = analyze(flow)
    if not analysis["valid"]:
        first = next(i["message"] for i in analysis["issues"] if i["severity"] == "error")
        raise ValueError(f"Fix validation errors before compiling: {first}")
    steps = {s["id"]: s for s in flow["steps"]}
    elided = {i for i, s in steps.items() if s["type"] == "parallel_group"}
    work = [i for i in analysis["order"] if i not in elided]
    if not work:
        raise ValueError("The flow only contains structural parallel groups.")
    total = len(work) * 2 if review_mode == "per_step" else len(work) + 1
    if total > MAX_WORKLOADS:
        raise ValueError(f"{total} workloads exceed the limit of {MAX_WORKLOADS}; use review_mode 'final'.")

    owner, worker, reviewer = ("" if value.strip() in PLACEHOLDERS.values() else value.strip()
                               for value in (owner, worker, reviewer))
    if worker and worker == reviewer:
        raise ValueError("Use an independent reviewer capsule distinct from the worker.")
    missing = [key for key, value in (("owner_capsule_id", owner), ("worker_capsule_id", worker),
                                      ("reviewer_capsule_id", reviewer)) if not value]
    owner = owner or PLACEHOLDERS["owner_capsule_id"]
    worker = worker or PLACEHOLDERS["worker_capsule_id"]
    reviewer = reviewer or PLACEHOLDERS["reviewer_capsule_id"]
    parents = _effective_parents(flow, elided)
    taken = set(work)

    def review_id(base):
        candidate, n = base, 2
        while candidate in taken:
            candidate, n = f"{base}-{n}", n + 1
        taken.add(candidate)
        return candidate

    def review_workload(workload_id, targets, prompt):
        return {
            "workload_id": workload_id, "capsule_id": reviewer, "role": "reviewer",
            "prompt": prompt, "depends_on": targets, "max_output_tokens": max_output_tokens,
            "routing_phase": REVIEW_PHASE,
        }

    def build(limit):
        taken.clear()
        taken.update(work)
        workloads = []
        for step_id in work:
            step = steps[step_id]
            workloads.append({
                "workload_id": step_id, "capsule_id": worker, "role": "worker",
                "prompt": _prompt(step, flow, limit), "depends_on": parents[step_id],
                "max_output_tokens": max_output_tokens,
                "routing_phase": TOOL_PHASE if step["type"] == "rocko_app_tool" else WORKER_PHASE,
                "task_budget_seconds": max(1, min(86400, step["timeout_s"])),
            })
            if review_mode == "per_step":
                workloads.append(review_workload(
                    review_id(f"review-{step_id}"), [step_id],
                    f"Independently review the output of step '{step_id}' against its assignment."))
        if review_mode != "per_step":
            workloads.append(review_workload(
                review_id("review-final"), list(work),
                f"Independently review every step output of '{flow['name']}' against its assignment."))
        return workloads

    suffix = f"{flow['id']}-r{flow['revision']}"
    retries = max(s["retry_count"] for s in steps.values())
    limit = 4000
    while True:
        spec = {
            "workflow_id": suffix[:128],
            "owner_capsule_id": owner,
            "command_id": f"flow-studio-{suffix}"[:192],
            "policy": {
                "max_workers": max(1, min(16, analysis["width"])),
                "deadline_seconds": max(30, min(7200, analysis["critical_path_ms"] * 3 // 1000)),
                "max_repair_rounds": max(0, min(4, retries)),
            },
            "workloads": build(limit),
        }
        size = max(
            len(json.dumps(spec, ensure_ascii=True, separators=(",", ":")).encode("utf-8", "replace")),
            len(json.dumps(spec, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "replace")),
        )
        if size <= SPEC_BYTE_BUDGET:
            break
        if limit <= 16:
            raise ValueError("The compiled spec is too large to return; split the flow.")
        limit = max(16, limit * 2 // 3)

    warnings = []
    if missing:
        warnings.append("Replace placeholder capsule ids before calling create_workflow: "
                        + ", ".join(missing))
    capped = any(len(_prompt(steps[i], flow, 100_000)) > limit for i in work)
    if capped:
        warnings.append(f"Prompts were capped at {limit} characters to fit the response.")
    if any(s["type"] == "gate" for s in steps.values()):
        warnings.append("Gate steps compile to verification workloads; human approval stays outside the workflow.")
    if any(s["type"] == "rocko_app_tool" for s in steps.values()):
        warnings.append("Worker capsules need the capability that exposes each referenced Rocko App tool.")
    if any(s["type"] == "branch" for s in steps.values()):
        warnings.append("Branches are prompt conditions; the workflow still schedules every path.")
    if elided:
        warnings.append("Parallel groups were collapsed into direct dependencies.")
    return {
        "spec": spec, "warnings": warnings, "placeholders": [PLACEHOLDERS[k] for k in missing],
        "ready_to_submit": not missing and not capped, "workload_count": len(spec["workloads"]),
    }


def _label(text) -> str:
    clean = " ".join(str(text).split())
    for raw, safe in (("#", "#35;"), ("&", "#38;"), ("`", "#96;"), ("%", "#37;"),
                      ("\\", "#92;"), ('"', "#quot;"), ("<", "#lt;"), (">", "#gt;"), ("|", "#124;")):
        clean = clean.replace(raw, safe)
    return clean


def to_mermaid(flow, direction="LR") -> str:
    shapes = {
        "rocko_app_tool": ('["', '"]'), "transform": ('("', '")'), "branch": ('{"', '"}'),
        "gate": ('{{"', '"}}'), "parallel_group": ('[["', '"]]'), "notify": ('>"', '"]'),
    }
    keys = {step["id"]: f"n{i}" for i, step in enumerate(flow["steps"], 1)}
    lines = [f"flowchart {direction}"]
    for step in flow["steps"]:
        left, right = shapes[step["type"]]
        lines.append(f"    {keys[step['id']]}{left}{_label(step['name'])}{right}")
    for edge in flow["edges"]:
        label = f'|"{_label(edge["condition"])}"|' if edge["condition"] else ""
        lines.append(f"    {keys[edge['from_step']]} -->{label} {keys[edge['to_step']]}")
    return "\n".join(lines) + "\n"
