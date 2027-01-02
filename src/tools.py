"""The fourteen Rocko Flow Studio tools."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import tempfile

if __package__:
    from . import compiler, engine
    from .storage import (
        AppError, Store, check_revision, cleanup_stale_temp_files, evict_page_cache, new_id,
    )
    from .templates import TEMPLATES, seed_flow
    from .validation import APP_DIR, resolve_export_path, validate
else:
    import compiler
    import engine
    from storage import (
        AppError, Store, check_revision, cleanup_stale_temp_files, evict_page_cache, new_id,
    )
    from templates import TEMPLATES, seed_flow
    from validation import APP_DIR, resolve_export_path, validate

MANIFEST = json.loads((APP_DIR / "rocko-app.json").read_text(encoding="utf-8"))
SPECS = {tool["name"]: tool for tool in MANIFEST["tools"]}
RESULT_BUDGET = 35_000
STEP_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}\Z")
_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
TOOLS = {}


def tool(function):
    TOOLS[function.__name__] = function
    return function


def sanitize_text(value: object, max_len: int = 500) -> str:
    """Strip ANSI escape sequences and C0/DEL control characters from error/external text."""
    cleaned = _ANSI_RE.sub("", str(value))
    cleaned = _CTRL_RE.sub("", cleaned)
    return cleaned[:max_len]


def worst_case_json_bytes(value) -> int:
    """Worst-case UTF-8 byte length across both ASCII-escaped and raw UTF-8 JSON."""
    return max(
        len(json.dumps(value, ensure_ascii=True).encode("utf-8", "replace")),
        len(json.dumps(value, ensure_ascii=False).encode("utf-8", "replace")),
    )


def encode(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "replace")


def error(code, message, current_revision=None) -> dict:
    result = {"ok": False, "error": {"code": code, "message": sanitize_text(message, 500)}}
    if current_revision is not None:
        result["current_revision"] = current_revision
    return result


def fit(result: dict, limit: int = RESULT_BUDGET) -> dict:
    """Page collections without corrupting identifiers, schedules or file contents."""
    def over_budget():
        return worst_case_json_bytes(result) > limit

    if not over_budget():
        return result
    result["truncated"] = True
    if "mermaid" in result:
        result["mermaid"] = ""
    for rows, field in ((result.get("steps", []) if result.get("simulated") else [], "output"),
                        (result.get("run_steps", []), "note")):
        if rows and over_budget():
            for row in rows:
                if len(row[field]) > 32:
                    row[field] = row[field][:29] + "..."
    if result.get("simulated") and over_budget():
        for max_len in (32, 16, 8, 4):
            if not over_budget():
                break
            for row in result.get("steps", []):
                if len(row.get("name", "")) > max_len:
                    row["name"] = row["name"][: max_len - 1] + "…"
                if len(row.get("output", "")) > max_len:
                    row["output"] = row["output"][: max_len - 1] + "…"
    while over_budget():
        candidates = [(worst_case_json_bytes(v), k) for k, v in result.items()
                      if isinstance(v, list) and len(v) > 1 and k not in
                      ("waves", "critical_path", "run_steps") and not (k == "steps" and result.get("simulated"))]
        issues = result.get("validation", {}).get("issues", [])
        if len(issues) > 1:
            candidates.append((worst_case_json_bytes(issues), "validation"))
        if not candidates:
            return error("response.large", "Response exceeds the bridge limit. Page through it instead.")
        key = max(candidates)[1]
        value = issues if key == "validation" else result[key]
        del value[max(1, len(value) * 3 // 4):]
    return result


def _actor(args) -> str:
    return args.get("actor", "").strip()[:64] or "agent"


def _clean_name(value, field="name") -> str:
    name = " ".join(value.split())
    if not name:
        raise AppError("request.invalid_arguments", f"{field} cannot be blank.")
    return name


def _summary(store, con, flow) -> dict:
    analysis = engine.analyze(flow)
    runs, total = store.runs(con, flow["id"], limit=1)
    return {
        "flow_id": flow["id"], "name": flow["name"], "description": flow["description"],
        "step_count": len(flow["steps"]), "edge_count": len(flow["edges"]),
        "revision": flow["revision"], "valid": analysis["valid"],
        "last_run_status": runs[0]["status"] if runs else "never",
        "run_count": total, "updated_at": flow["updated_at"],
    }


@tool
def flow_list(store, args):
    offset, limit = args.get("offset", 0), args.get("limit", 40)
    with store.read() as con:
        flows = store.list_flows(con)
        page = [_summary(store, con, f) for f in flows[offset : offset + limit]]
    return {"flows": page, "total": len(flows), "offset": offset}


def _create(store, flow, actor, tool_name) -> dict:
    flow_id = new_id("flow")
    with store.write() as con:
        store.insert_flow(con, flow_id, flow)
        store.log(con, actor, tool_name, f"Created flow '{flow['name']}'", flow_id)
        session = store.session(con)
        session.update(active_flow_id=flow_id, selected_step_id="")
        store.save_session(con, session)
    return {"flow_id": flow_id, "name": flow["name"], "revision": 1,
            "step_count": len(flow["steps"]), "edge_count": len(flow["edges"])}


@tool
def flow_create(store, args):
    flow = {
        "name": _clean_name(args["name"]), "description": args.get("description", "").strip(),
        "default_timeout_s": args.get("default_timeout_s", 600),
        "default_retries": args.get("default_retries", 1), "steps": [], "edges": [],
    }
    return _create(store, flow, _actor(args), "flow_create")


@tool
def flow_get(store, args):
    step_offset, edge_offset = args.get("step_offset", 0), args.get("edge_offset", 0)
    with store.read() as con:
        flow = store.get_flow(con, args["flow_id"])
        runs, _ = store.runs(con, flow["id"], limit=args.get("run_limit", 5))
    analysis = engine.analyze(flow)
    analysis.pop("order")
    return {
        "flow_id": flow["id"], "name": flow["name"], "description": flow["description"],
        "revision": flow["revision"], "default_timeout_s": flow["default_timeout_s"],
        "default_retries": flow["default_retries"],
        "step_total": len(flow["steps"]), "edge_total": len(flow["edges"]),
        "steps": flow["steps"][step_offset:], "edges": flow["edges"][edge_offset:],
        "validation": analysis, "recent_runs": runs,
    }


def _find_step(flow, step_id) -> dict:
    for step in flow["steps"]:
        if step["id"] == step_id:
            return step
    raise AppError("step.not_found", f"No step '{step_id}' in this flow.")


def _merge_config(current, patch) -> dict:
    merged = dict(current)
    for key, value in patch.items():
        if value in ("", [], 0):
            merged.pop(key, None)
        else:
            merged[key] = value
    if merged.get("arguments_json"):
        try:
            parsed = json.loads(merged["arguments_json"])
        except (ValueError, RecursionError):
            parsed = None
        if not isinstance(parsed, dict):
            raise AppError("step.invalid_config", "arguments_json must be a JSON object.")
    return merged


def _auto_position(flow):
    taken = {(s["x"], s["y"]) for s in flow["steps"]}
    for column in range(14):
        for row in range(8):
            spot = (48 + column * 260, 64 + row * 132)
            if all(abs(spot[0] - x) >= 220 or abs(spot[1] - y) >= 100 for x, y in taken):
                return spot
    return 48, 64


@tool
def step_manage(store, args):
    action, actor = args["action"], _actor(args)
    step_id = args.get("step_id", "")
    with store.write() as con:
        flow = store.get_flow(con, args["flow_id"])
        check_revision(args.get("expected_revision"), flow["revision"], "flow")
        if action == "add":
            if len(flow["steps"]) >= engine.MAX_STEPS:
                raise AppError("step.limit", f"A flow holds at most {engine.MAX_STEPS} steps.")
            if "type" not in args or "name" not in args:
                raise AppError("request.invalid_arguments", "add requires type and name.")
            name = _clean_name(args["name"])
            existing = {s["id"] for s in flow["steps"]}
            if step_id:
                if not STEP_ID.match(step_id):
                    raise AppError("step.invalid_id", "step_id must use a-z, 0-9, '-' or '_'.")
                if step_id in existing:
                    raise AppError("step.duplicate", f"Step '{step_id}' already exists.")
            else:
                base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "step"
                step_id, n = base, 2
                while step_id in existing:
                    step_id, n = f"{base}-{n}", n + 1
            x, y = _auto_position(flow)
            step = {
                "id": step_id, "type": args["type"], "name": name,
                "config": _merge_config({}, args.get("config", {})),
                "retry_count": args.get("retry_count", flow["default_retries"]),
                "timeout_s": args.get("timeout_s", flow["default_timeout_s"]),
                "x": args.get("x", x), "y": args.get("y", y),
            }
            flow["steps"].append(step)
        else:
            step = _find_step(flow, step_id)
            if action == "delete":
                flow["steps"].remove(step)
                session = store.session(con)
                if session["active_flow_id"] == flow["id"] and session["selected_step_id"] == step_id:
                    session["selected_step_id"] = ""
                    store.save_session(con, session)
                flow["edges"] = [e for e in flow["edges"] if step_id not in (e["from_step"], e["to_step"])]
            elif action == "move":
                if "x" not in args or "y" not in args:
                    raise AppError("request.invalid_arguments", "move requires x and y.")
                step["x"], step["y"] = args["x"], args["y"]
            else:
                if "name" in args:
                    step["name"] = _clean_name(args["name"])
                for key in ("type", "retry_count", "timeout_s", "x", "y"):
                    if key in args:
                        step[key] = args[key]
                if "config" in args:
                    step["config"] = _merge_config(step["config"], args["config"])
        revision = store.save_doc(con, flow)
        store.log(con, actor, "step_manage", f"{action} step '{step_id}' in '{flow['name']}'", flow["id"])
    return {"flow_id": flow["id"], "step_id": step_id, "action": action, "revision": revision,
            "step_count": len(flow["steps"]), "edge_count": len(flow["edges"])}


@tool
def edge_connect(store, args):
    action, source, target = args["action"], args["from_step"], args["to_step"]
    condition = " ".join(args.get("condition", "").split())
    warning = ""
    with store.write() as con:
        flow = store.get_flow(con, args["flow_id"])
        check_revision(args.get("expected_revision"), flow["revision"], "flow")
        _find_step(flow, source)
        _find_step(flow, target)
        match = next((e for e in flow["edges"]
                      if e["from_step"] == source and e["to_step"] == target), None)
        if action == "remove":
            if match is None:
                raise AppError("edge.not_found", f"No edge from '{source}' to '{target}'.")
            flow["edges"].remove(match)
        else:
            if source == target:
                raise AppError("edge.cycle", "A step cannot depend on itself.")
            children, _ = engine.adjacency(flow)
            if match is None and engine.reaches(children, target, source):
                if not args.get("allow_cycle", False):
                    raise AppError("edge.cycle",
                                   f"Refused: '{target}' already runs before '{source}', so this edge "
                                   "would create a cycle.")
                warning = "This edge creates a cycle; the flow will not validate until it is removed."
            if match is not None:
                if "condition" in args:
                    match["condition"] = condition
            else:
                if len(flow["edges"]) >= engine.MAX_EDGES:
                    raise AppError("edge.limit", f"A flow holds at most {engine.MAX_EDGES} edges.")
                flow["edges"].append({"from_step": source, "to_step": target, "condition": condition})
        revision = store.save_doc(con, flow)
        store.log(con, _actor(args), "edge_connect",
                  f"{action} edge {source} to {target} in '{flow['name']}'", flow["id"])
    return {"flow_id": flow["id"], "action": action, "revision": revision,
            "edge_count": len(flow["edges"]), "warning": warning}


@tool
def flow_validate(store, args):
    with store.read() as con:
        flow = store.get_flow(con, args["flow_id"])
    analysis = engine.analyze(flow)
    analysis.pop("order")
    analysis["waves"] = [{"wave": i + 1, "step_ids": w} for i, w in enumerate(analysis["waves"])]
    return {"flow_id": flow["id"], "revision": flow["revision"], **analysis}


@tool
def dry_run_simulate(store, args):
    choices = {c["step_id"]: c["choice"] for c in args.get("branch_choices", [])}
    if len(choices) != len(args.get("branch_choices", [])):
        raise AppError("flow.invalid", "Choose only one condition per branch.")
    with store.write() as con:
        flow = store.get_flow(con, args["flow_id"])
        check_revision(args.get("expected_revision"), flow["revision"], "flow")
        try:
            result = engine.simulate(flow["id"], flow, choices, args.get("fail_steps"))
        except ValueError as exc:
            raise AppError("flow.invalid", str(exc)) from exc
        receipt = [{"step_id": s["step_id"], "status": s["status"], "duration_ms": s["duration_ms"],
                    "note": s["output"][:200]} for s in result["steps"]]
        run_id = store.add_run(con, {
            "flow_id": flow["id"], "mode": "simulated", "status": result["status"],
            "flow_revision": flow["revision"], "duration_ms": result["wall_clock_ms"],
            "serial_ms": result["serial_ms"], "steps": receipt, "note": "Dry run",
            "actor": _actor(args),
        })
        store.log(con, _actor(args), "dry_run_simulate",
                  f"Dry run of '{flow['name']}' {result['status']}", flow["id"])
    return {"flow_id": flow["id"], "run_id": run_id, "revision": flow["revision"],
            "simulated": True, **result}


@tool
def template_apply(store, args):
    flow = TEMPLATES[args["template_id"]]()
    if "name" in args:
        flow["name"] = _clean_name(args["name"])
    result = _create(store, flow, _actor(args), "template_apply")
    return {"template_id": args["template_id"], **result}


@tool
def run_record(store, args):
    with store.write() as con:
        flow = store.get_flow(con, args["flow_id"])
        check_revision(args.get("expected_revision"), flow["revision"], "flow")
        known = {s["id"] for s in flow["steps"]}
        steps, seen = [], set()
        for item in args["steps"]:
            step_id = item["step_id"]
            if step_id not in known or step_id in seen:
                raise AppError("run.invalid_step", f"Unknown or repeated step '{step_id}'.")
            seen.add(step_id)
            steps.append({"step_id": step_id, "status": item["status"],
                          "duration_ms": item.get("duration_ms", 0), "note": item.get("note", "")})
        bad = any(s["status"] in ("failed", "timeout", "blocked") for s in steps)
        if args["status"] == "passed" and bad:
            raise AppError("run.inconsistent", "A passed run cannot contain failed or blocked steps.")
        serial = sum(s["duration_ms"] for s in steps)
        duration = args.get("duration_ms", serial)
        run_id = store.add_run(con, {
            "flow_id": flow["id"], "mode": args.get("mode", "real"), "status": args["status"],
            "flow_revision": flow["revision"], "duration_ms": duration, "serial_ms": serial,
            "steps": steps, "note": args.get("note", ""), "actor": _actor(args),
        })
        store.log(con, _actor(args), "run_record",
                  f"Recorded {args['status']} run of '{flow['name']}'", flow["id"])
    return {"flow_id": flow["id"], "run_id": run_id, "status": args["status"],
            "duration_ms": duration, "revision": flow["revision"]}


@tool
def run_list(store, args):
    offset, limit = args.get("offset", 0), args.get("limit", 20)
    with store.read() as con:
        flow = store.get_flow(con, args["flow_id"])
        runs, total = store.runs(con, flow["id"], args.get("status"), limit, offset)
        metrics = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(status = 'passed'), 0), COALESCE(SUM(status = 'failed'), 0),"
            " COALESCE(AVG(duration_ms), 0) FROM fs_runs WHERE flow_id = ?", (flow["id"],)).fetchone()
        steps = []
        if args.get("run_id"):
            row = con.execute("SELECT steps_json FROM fs_runs WHERE flow_id = ? AND id = ?",
                              (flow["id"], args["run_id"])).fetchone()
            if row is None:
                raise AppError("run.not_found", f"No run '{args['run_id']}' for this flow.")
            steps = json.loads(row[0])
    count, passed, failed, average = metrics
    return {"flow_id": flow["id"], "runs": runs, "total": total, "offset": offset, "run_steps": steps,
            "metrics": {"run_count": count, "passed": passed, "failed": failed,
                        "pass_rate": round(passed / count, 4) if count else 0,
                        "avg_duration_ms": int(average)}}


@tool
def rocko_workflow_export(store, args):
    with store.read() as con:
        flow = store.get_flow(con, args["flow_id"])
    try:
        compiled = compiler.compile_workflow(
            flow, owner=args.get("owner_capsule_id", "").strip(),
            worker=args.get("worker_capsule_id", "").strip(),
            reviewer=args.get("reviewer_capsule_id", "").strip(),
            review_mode=args.get("review_mode", "final"),
            max_output_tokens=args.get("max_output_tokens", 8192))
    except ValueError as exc:
        raise AppError("flow.invalid", str(exc)) from exc
    return {"flow_id": flow["id"], "revision": flow["revision"], **compiled}


@tool
def export_mermaid(store, args):
    with store.read() as con:
        flow = store.get_flow(con, args["flow_id"])
    text = compiler.to_mermaid(flow, args.get("direction", "LR"))
    written, path = False, ""
    if args.get("write_file", False):
        default = f"{flow['id']}.mmd"
        target = resolve_export_path(store.data_dir, args.get("file_path", default))
        try:
            if stat.S_ISLNK(os.lstat(target).st_mode):
                raise AppError("path.denied", "Export paths cannot contain links or junctions.")
        except FileNotFoundError:
            pass
        if target.exists() and not args.get("overwrite", False):
            raise AppError("path.exists", "That file already exists. Pass overwrite: true to replace it.")
        body = f"```mermaid\n{text}```\n" if target.suffix.lower() == ".md" else text
        temp = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            cleanup_stale_temp_files(target.parent)
            with tempfile.NamedTemporaryFile(mode="w", dir=target.parent, suffix=".tmp",
                                             encoding="utf-8", newline="\n", delete=False) as out:
                temp = out.name
                out.write(body)
                out.flush()
                os.fsync(out.fileno())
                evict_page_cache(out.fileno())
            if args.get("overwrite", False):
                os.replace(temp, target)
            elif os.name == "nt":
                os.rename(temp, target)
            else:
                os.link(temp, target)
        except FileExistsError as exc:
            raise AppError("path.exists", "That file already exists.") from exc
        except OSError as exc:
            raise AppError("path.write_failed", f"Could not write the export: {exc.strerror}") from exc
        finally:
            if temp and os.path.exists(temp):
                os.unlink(temp)
        store.bump_host_state_revision()
        written, path = True, str(target)
    return {"flow_id": flow["id"], "revision": flow["revision"], "mermaid": text,
            "written": written, "path": path}


@tool
def session_state(store, args):
    action = args.get("action", "get")
    if action == "get":
        with store.read() as con:
            session, activity = store.session(con), store.activity(con)
    else:
        with store.write() as con:
            session = store.session(con)
            check_revision(args.get("expected_revision"), session["revision"], "session")
            if action == "update":
                flow_id = args.get("active_flow_id", session["active_flow_id"])
                step_id = args.get("selected_step_id",
                                   "" if flow_id != session["active_flow_id"] else session["selected_step_id"])
                if flow_id:
                    flow = store.get_flow(con, flow_id)
                    if step_id:
                        _find_step(flow, step_id)
                elif step_id:
                    raise AppError("step.not_found", "Select a flow before a step.")
                session.update(active_flow_id=flow_id, selected_step_id=step_id)
            else:
                con.execute("DELETE FROM fs_activity")
            session["revision"] += 1
            session["actor"] = _actor(args)
            store.save_session(con, session)
            activity = store.activity(con)
    return {**session, "active_id": session["active_flow_id"], "activity": activity}


@tool
def preflight(store, args):
    with store.read() as con:
        storage_ok = con.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        journal = con.execute("PRAGMA journal_mode").fetchone()[0]
        flow_count = con.execute("SELECT COUNT(*) FROM fs_flows").fetchone()[0]
    templates_ok = all(engine.analyze(build())["valid"] for build in (seed_flow, *TEMPLATES.values()))
    sample = seed_flow()
    engine_ok = engine.simulate("preflight", sample)["status"] == "passed"
    return {"ready": storage_ok and templates_ok and engine_ok, "storage_ok": storage_ok,
            "journal_mode": journal, "templates_ok": templates_ok, "engine_ok": engine_ok,
            "templates": sorted(TEMPLATES), "flow_count": flow_count,
            "data_dir": str(store.data_dir), "version": MANIFEST["version"]}


def dispatch_tool(name, arguments=None, *, data_dir=None, db_path=None, read_only=False) -> dict:
    """Validate, run and size-bound one tool call. Never raises."""
    try:
        if not isinstance(name, str) or name not in TOOLS or name not in SPECS:
            return error("tool.unknown", "Unknown tool.")
        spec = SPECS[name]
        args = validate(spec["input_schema"], {} if arguments is None else arguments)
        writes = bool({"data.write", "workspace.write"} & set(spec["permissions"]))
        if read_only and writes:
            return error("permission.read_only", f"{name} cannot run in a read-only context.")
        if any(p is not None and not isinstance(p, (str, os.PathLike)) for p in (data_dir, db_path)):
            return error("request.invalid", "Expected filesystem paths.")
        store = Store(data_dir or APP_DIR / "data", db_path)
        return fit({"ok": True, **TOOLS[name](store, args)})
    except AppError as exc:
        return error(exc.code, exc.message, exc.current_revision)
    except sqlite3.Error as exc:
        return error("storage.error", f"Database error: {exc}")
    except OSError as exc:
        return error("storage.error", f"Filesystem error: {exc.strerror or exc}")
    except Exception as exc:  # last line of defence for the one-line protocol
        return error("tool.internal", f"Unexpected {type(exc).__name__}.")
