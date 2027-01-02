"""Rocko Flow Studio test suite (stdlib + pytest only)."""
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import uuid

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import compiler, engine  # noqa: E402
from src.main import invoke  # noqa: E402
from src.storage import AppError  # noqa: E402
from src.templates import SEED_FLOW_ID, TEMPLATES, seed_flow  # noqa: E402
from src.tools import TOOLS, encode, fit  # noqa: E402
from src.validation import resolve_export_path, validate  # noqa: E402

MANIFEST = json.loads((ROOT / "rocko-app.json").read_text(encoding="utf-8"))
SPECS = {t["name"]: t for t in MANIFEST["tools"]}
EXPECTED_TOOLS = {
    "flow_list", "flow_create", "flow_get", "step_manage", "edge_connect", "flow_validate",
    "dry_run_simulate", "template_apply", "run_record", "run_list", "rocko_workflow_export",
    "export_mermaid", "session_state", "preflight",
}
ON_C_DRIVE = os.name == "nt" and ROOT.drive.lower() == "c:"


@pytest.fixture
def data_dir():
    # Inside the repo (gitignored) so tests never write to the system temp folder.
    path = ROOT / "data" / "test-tmp" / uuid.uuid4().hex
    path.mkdir(parents=True)
    yield path
    shutil.rmtree(path, ignore_errors=False)  # fails loudly on a leaked SQLite handle


@pytest.fixture
def call(data_dir):
    def run(tool, /, **arguments):
        result = invoke(tool, arguments, data_dir=data_dir)
        validate(SPECS[tool]["output_schema"], result)
        assert len(encode(result)) <= 36_000
        return result

    return run


def ok(result):
    assert result["ok"] is True, result
    return result


def bad(result, code):
    assert result["ok"] is False and result["error"]["code"] == code, result
    return result


def blank(call, *names, kind="transform"):
    flow_id = ok(call("flow_create", name="Scratch"))["flow_id"]
    for name in names:
        ok(call("step_manage", flow_id=flow_id, action="add", type=kind, name=name))
    return flow_id


def link(call, flow_id, source, target, **extra):
    return call("edge_connect", flow_id=flow_id, action="add", from_step=source, to_step=target, **extra)


# -- manifest -----------------------------------------------------------

def walk(schema, depth=0):
    allowed = {"type", "properties", "required", "additionalProperties", "items", "enum",
               "minimum", "maximum", "maxLength", "maxItems", "description"}
    assert set(schema) <= allowed
    assert depth <= 6
    assert schema["type"] in {"object", "array", "string", "integer", "number", "boolean"}
    if schema["type"] == "object":
        assert schema["additionalProperties"] is False
        assert len(schema.get("properties", {})) <= 32
        assert set(schema.get("required", [])) <= set(schema.get("properties", {}))
        for child in schema.get("properties", {}).values():
            walk(child, depth + 1)
    if "items" in schema:
        walk(schema["items"], depth + 1)


def test_manifest_contract():
    assert (ROOT / "rocko-app.json").stat().st_size < 65_536
    assert MANIFEST["app_id"] == "rocko-flow-studio" and MANIFEST["version"] == "0.1.2"
    assert MANIFEST["tier"] == 2 and MANIFEST["isolate_from_shared"] is True
    assert MANIFEST["uses_rocko_components"] == []
    assert MANIFEST["python"] == {"version": "3.14.7", "entrypoint": "src/main.py",
                                  "requirements": [], "allow_source_builds": False}
    assert MANIFEST["permissions"] == ["data.read", "data.write", "workspace.write"]
    assert set(SPECS) == EXPECTED_TOOLS == set(TOOLS)
    for spec in MANIFEST["tools"]:
        assert set(spec) == {"name", "description", "handler", "input_schema", "output_schema", "permissions"}
        assert re.match(r"^[a-z][a-z0-9_]{0,47}$", spec["name"])
        assert 1 <= len(spec["description"]) <= 300 and spec["handler"] == "python"
        assert spec["permissions"] and set(spec["permissions"]) <= set(MANIFEST["permissions"])
        for key in ("input_schema", "output_schema"):
            walk(spec[key])
            assert len(json.dumps(spec[key], separators=(",", ":")).encode()) <= 8192
        assert {"ok", "error"} <= set(spec["output_schema"]["properties"])


@pytest.mark.parametrize("tool", sorted(EXPECTED_TOOLS))
def test_every_tool_rejects_unknown_fields(call, tool):
    result = call(tool, surprise=1)
    bad(result, "request.invalid_arguments")
    assert "surprise" in result["error"]["message"]


@pytest.mark.parametrize("tool", sorted(n for n, s in SPECS.items() if s["input_schema"].get("required")))
def test_every_tool_enforces_required_fields(call, tool):
    bad(call(tool), "request.invalid_arguments")


# -- tools --------------------------------------------------------------

def test_seed_flow_and_list(call):
    listing = ok(call("flow_list"))
    assert listing["total"] == 1
    flow = listing["flows"][0]
    assert (flow["flow_id"], flow["step_count"], flow["edge_count"], flow["valid"]) == (SEED_FLOW_ID, 6, 6, True)
    check = ok(call("flow_validate", flow_id=SEED_FLOW_ID))
    assert check["depth"] == 4 and check["width"] == 2 and not check["issues"]
    assert check["critical_path"] == ["build", "unit-tests", "release-gate", "publish"]
    bad(call("flow_list", limit=0), "request.invalid_arguments")


def test_flow_create_and_get(call):
    made = ok(call("flow_create", name="  My   runbook ", default_timeout_s=30, default_retries=3, actor="worker"))
    got = ok(call("flow_get", flow_id=made["flow_id"]))
    assert (got["name"], got["revision"], got["default_retries"]) == ("My runbook", 1, 3)
    assert [i["code"] for i in got["validation"]["issues"]] == ["flow.empty"]
    bad(call("flow_create", name="   "), "request.invalid_arguments")
    bad(call("flow_create", name="x\x00y"), "request.invalid_arguments")
    bad(call("flow_get", flow_id="nope"), "flow.not_found")


def test_step_manage_lifecycle(call):
    flow_id = blank(call, "Alpha", "Alpha")
    steps = ok(call("flow_get", flow_id=flow_id))["steps"]
    assert [s["id"] for s in steps] == ["alpha", "alpha-2"]
    assert (steps[0]["x"], steps[0]["y"]) != (steps[1]["x"], steps[1]["y"])
    ok(call("step_manage", flow_id=flow_id, action="update", step_id="alpha", name="Renamed",
            retry_count=5, config={"expression": "a+b", "estimate_s": 9}))
    ok(call("step_manage", flow_id=flow_id, action="update", step_id="alpha", config={"expression": ""}))
    ok(call("step_manage", flow_id=flow_id, action="move", step_id="alpha", x=10, y=20))
    step = ok(call("flow_get", flow_id=flow_id))["steps"][0]
    assert (step["name"], step["retry_count"], step["x"], step["config"]) == ("Renamed", 5, 10, {"estimate_s": 9})
    ok(link(call, flow_id, "alpha", "alpha-2"))
    deleted = ok(call("step_manage", flow_id=flow_id, action="delete", step_id="alpha"))
    assert deleted["step_count"] == 1 and deleted["edge_count"] == 0


def test_step_manage_errors(call):
    flow_id = blank(call, "one")
    base = {"flow_id": flow_id}
    bad(call("step_manage", **base, action="add", type="transform"), "request.invalid_arguments")
    bad(call("step_manage", **base, action="add", type="shell", name="x"), "request.invalid_arguments")
    bad(call("step_manage", **base, action="add", type="gate", name="x", step_id="../x"), "step.invalid_id")
    bad(call("step_manage", **base, action="add", type="gate", name="x", step_id="one"), "step.duplicate")
    bad(call("step_manage", **base, action="update", step_id="ghost"), "step.not_found")
    bad(call("step_manage", **base, action="move", step_id="one"), "request.invalid_arguments")
    bad(call("step_manage", **base, action="update", step_id="one", retry_count=6), "request.invalid_arguments")
    bad(call("step_manage", **base, action="update", step_id="one", config={"arguments_json": "[1]"}),
        "step.invalid_config")
    bad(call("step_manage", **base, action="update", step_id="one", config={"shell": "rm"}),
        "request.invalid_arguments")
    for index in range(engine.MAX_STEPS - 1):
        ok(call("step_manage", **base, action="add", type="transform", name=f"s{index}"))
    bad(call("step_manage", **base, action="add", type="transform", name="too many"), "step.limit")


def test_revision_conflicts(call):
    flow_id = blank(call, "a", "b")
    current = ok(call("flow_get", flow_id=flow_id))["revision"]
    attempts = (
        ("step_manage", {"action": "delete", "step_id": "a"}),
        ("edge_connect", {"action": "add", "from_step": "a", "to_step": "b"}),
        ("dry_run_simulate", {}),
        ("run_record", {"status": "passed", "steps": []}),
    )
    for tool, args in attempts:
        result = bad(call(tool, flow_id=flow_id, expected_revision=current - 1, **args), "apps.revision_conflict")
        assert result["current_revision"] == current
        # The host drops extra fields on failures, so the message must carry the number.
        assert f"current is {current}" in result["error"]["message"]
    assert ok(call("flow_get", flow_id=flow_id))["revision"] == current


def test_concurrent_writers_only_one_wins(data_dir, call):
    flow_id = blank(call, "a")

    def edit(number):
        return invoke("step_manage", {"flow_id": flow_id, "action": "update", "step_id": "a",
                                      "name": f"writer {number}", "expected_revision": 2}, data_dir=data_dir)

    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(edit, range(6)))
    assert sum(r["ok"] for r in results) == 1
    assert {r["error"]["code"] for r in results if not r["ok"]} == {"apps.revision_conflict"}


def test_edge_connect_and_cycles(call):
    flow_id = blank(call, "a", "b", "c")
    ok(link(call, flow_id, "a", "b"))
    ok(link(call, flow_id, "b", "c", condition="yes"))
    assert ok(link(call, flow_id, "b", "c", condition="no"))["edge_count"] == 2
    bad(link(call, flow_id, "c", "a"), "edge.cycle")
    bad(link(call, flow_id, "a", "a"), "edge.cycle")
    bad(link(call, flow_id, "a", "ghost"), "step.not_found")
    forced = ok(link(call, flow_id, "c", "a", allow_cycle=True))
    assert "cycle" in forced["warning"]
    check = ok(call("flow_validate", flow_id=flow_id))
    assert not check["valid"] and {i["code"] for i in check["issues"]} >= {"graph.cycle"}
    bad(call("dry_run_simulate", flow_id=flow_id), "flow.invalid")
    bad(call("rocko_workflow_export", flow_id=flow_id), "flow.invalid")
    ok(call("edge_connect", flow_id=flow_id, action="remove", from_step="c", to_step="a"))
    assert ok(call("flow_validate", flow_id=flow_id))["valid"]
    bad(call("edge_connect", flow_id=flow_id, action="remove", from_step="c", to_step="a"), "edge.not_found")


def test_validation_findings(call):
    flow_id = blank(call, "a", "b", "island", "down")
    ok(link(call, flow_id, "a", "b"))
    ok(call("step_manage", flow_id=flow_id, action="update", step_id="a",
            config={"inputs": ["b", "ghost"]}, timeout_s=1))
    ok(call("step_manage", flow_id=flow_id, action="add", type="rocko_app_tool", name="tool"))
    codes = {i["code"] for i in ok(call("flow_validate", flow_id=flow_id))["issues"]}
    assert codes >= {"graph.orphan", "input.missing_ref", "input.not_upstream", "config.tool_target",
                     "config.timeout"}
    ok(link(call, flow_id, "b", "island"))
    ok(link(call, flow_id, "island", "b", allow_cycle=True))
    ok(link(call, flow_id, "island", "down"))
    codes = {i["code"] for i in ok(call("flow_validate", flow_id=flow_id))["issues"]}
    assert "graph.unreachable" in codes
    bad(call("flow_validate", flow_id="nope"), "flow.not_found")


def test_dry_run_is_deterministic_and_persisted(call):
    first = ok(call("dry_run_simulate", flow_id=SEED_FLOW_ID))
    second = ok(call("dry_run_simulate", flow_id=SEED_FLOW_ID))
    assert first["steps"] == second["steps"] and first["run_id"] != second["run_id"]
    assert first["status"] == "passed" and first["simulated"] is True
    assert first["wall_clock_ms"] == 420_000 and first["serial_ms"] == 470_000
    assert [len(w["step_ids"]) for w in first["waves"]] == [1, 2, 1, 2]
    assert ok(call("run_list", flow_id=SEED_FLOW_ID))["total"] == 2


def test_dry_run_failure_branch_and_timeout(call):
    failed = ok(call("dry_run_simulate", flow_id=SEED_FLOW_ID, fail_steps=["unit-tests"]))
    status = {s["step_id"]: s for s in failed["steps"]}
    assert failed["status"] == "failed"
    assert status["unit-tests"]["attempts"] == 3 and status["release-gate"]["status"] == "blocked"
    assert status["diagnostics"]["status"] == "passed" and status["publish"]["status"] == "blocked"

    flow_id = ok(call("template_apply", template_id="nightly_qa_sweep"))["flow_id"]
    default = {s["step_id"]: s["status"] for s in ok(call("dry_run_simulate", flow_id=flow_id))["steps"]}
    assert (default["log"], default["page"]) == ("passed", "skipped")
    red = ok(call("dry_run_simulate", flow_id=flow_id, branch_choices=[{"step_id": "verdict", "choice": "red"}]))
    red = {s["step_id"]: s["status"] for s in red["steps"]}
    assert (red["log"], red["page"]) == ("skipped", "passed")
    bad(call("dry_run_simulate", flow_id=flow_id, branch_choices=[{"step_id": "verdict", "choice": "blue"}]),
        "flow.invalid")
    bad(call("dry_run_simulate", flow_id=flow_id, branch_choices=[{"step_id": "log", "choice": "red"}]),
        "flow.invalid")
    bad(call("dry_run_simulate", flow_id=flow_id, fail_steps=["ghost"]), "flow.invalid")

    ok(call("step_manage", flow_id=flow_id, action="update", step_id="tests", timeout_s=10))
    slow = ok(call("dry_run_simulate", flow_id=flow_id))
    tests = next(s for s in slow["steps"] if s["step_id"] == "tests")
    assert tests["status"] == "timeout" and tests["duration_ms"] == 30_000


@pytest.mark.parametrize("template", sorted(TEMPLATES))
def test_templates_are_valid_and_runnable(call, template):
    made = ok(call("template_apply", template_id=template, name="Copy", actor="orchestrator"))
    check = ok(call("flow_validate", flow_id=made["flow_id"]))
    assert check["valid"] and check["warning_count"] == 0, check["issues"]
    assert ok(call("dry_run_simulate", flow_id=made["flow_id"]))["status"] == "passed"
    assert ok(call("rocko_workflow_export", flow_id=made["flow_id"]))["workload_count"] >= 2
    bad(call("template_apply", template_id="nope"), "request.invalid_arguments")


def test_run_record_and_list(call):
    for status, step in (("passed", "passed"), ("failed", "failed")):
        ok(call("run_record", flow_id=SEED_FLOW_ID, status=status, actor="worker",
                steps=[{"step_id": "build", "status": step, "duration_ms": 1000, "note": "n"}]))
    listing = ok(call("run_list", flow_id=SEED_FLOW_ID, limit=1))
    assert listing["total"] == 2 and len(listing["runs"]) == 1 and listing["runs"][0]["status"] == "failed"
    assert listing["metrics"] == {"run_count": 2, "passed": 1, "failed": 1, "pass_rate": 0.5,
                                  "avg_duration_ms": 1000}
    detail = ok(call("run_list", flow_id=SEED_FLOW_ID, status="passed", run_id=listing["runs"][0]["run_id"]))
    assert detail["total"] == 1 and detail["run_steps"][0]["step_id"] == "build"
    assert ok(call("run_list", flow_id=SEED_FLOW_ID, offset=1))["runs"][0]["status"] == "passed"
    bad(call("run_list", flow_id=SEED_FLOW_ID, run_id="run-none"), "run.not_found")
    bad(call("run_list", flow_id="nope"), "flow.not_found")
    bad(call("run_record", flow_id=SEED_FLOW_ID, status="passed",
             steps=[{"step_id": "ghost", "status": "passed"}]), "run.invalid_step")
    bad(call("run_record", flow_id=SEED_FLOW_ID, status="passed",
             steps=[{"step_id": "build", "status": "failed"}]), "run.inconsistent")


def test_workflow_export_shape(call):
    spec_result = ok(call("rocko_workflow_export", flow_id=SEED_FLOW_ID))
    assert spec_result["ready_to_submit"] is False and len(spec_result["placeholders"]) == 3
    ready = ok(call("rocko_workflow_export", flow_id=SEED_FLOW_ID, owner_capsule_id="o",
                    worker_capsule_id="w", reviewer_capsule_id="r", review_mode="per_step"))
    assert ready["ready_to_submit"] and ready["workload_count"] == 12
    for result in (spec_result, ready):
        workloads = result["spec"]["workloads"]
        workers = {w["workload_id"] for w in workloads if w["role"] == "worker"}
        reviewed = {d for w in workloads if w["role"] == "reviewer" for d in w["depends_on"]}
        assert workers == reviewed, "every worker needs a reviewer that depends on it directly"
        for item in workloads:
            assert item["routing_phase"] and 1 <= len(item["prompt"]) <= 4096
    gate = next(w for w in ready["spec"]["workloads"] if w["workload_id"] == "release-gate")
    assert gate["depends_on"] == ["unit-tests", "diagnostics"]
    bad(call("rocko_workflow_export", flow_id=blank(call)), "flow.invalid")


def test_export_collapses_parallel_groups(call):
    flow_id = ok(call("template_apply", template_id="media_production_pipeline"))["flow_id"]
    workloads = ok(call("rocko_workflow_export", flow_id=flow_id))["spec"]["workloads"]
    ids = {w["workload_id"]: w for w in workloads}
    assert "assets" not in ids and ids["voice"]["depends_on"] == ["script"]


def test_export_mermaid(call, data_dir):
    preview = ok(call("export_mermaid", flow_id=SEED_FLOW_ID))
    assert preview["mermaid"].startswith("flowchart LR") and preview["written"] is False
    assert preview["mermaid"].count("-->") == 6
    assert ok(call("export_mermaid", flow_id=SEED_FLOW_ID, direction="TB"))["mermaid"].startswith("flowchart TB")
    bad(call("export_mermaid", flow_id="nope"), "flow.not_found")


@pytest.mark.skipif(ON_C_DRIVE, reason="exports to C: are refused by design")
def test_export_mermaid_writes_safely(call, data_dir):
    saved = ok(call("export_mermaid", flow_id=SEED_FLOW_ID, write_file=True))
    assert Path(saved["path"]).parent == data_dir / "exports"
    bad(call("export_mermaid", flow_id=SEED_FLOW_ID, write_file=True), "path.exists")
    ok(call("export_mermaid", flow_id=SEED_FLOW_ID, write_file=True, overwrite=True))
    doc = ok(call("export_mermaid", flow_id=SEED_FLOW_ID, write_file=True, file_path="docs/flow.md"))
    assert Path(doc["path"]).resolve().is_relative_to((data_dir / "exports").resolve())
    assert Path(doc["path"]).read_text(encoding="utf-8").startswith("```mermaid")
    assert not list((data_dir / "exports").rglob("*.tmp"))
    # External workspace_dir escape is rejected at both schema and validation layers.
    outside = data_dir / "outside"
    outside.mkdir()
    bad(call("export_mermaid", flow_id=SEED_FLOW_ID, write_file=True,
             workspace_dir=str(outside), file_path="escape.md"), "request.invalid_arguments")
    assert not list(outside.iterdir())


@pytest.mark.parametrize("file_path", [
    "../escape.mmd", "a/../../escape.mmd", "/etc/flow.mmd", "C:/flow.mmd", "c:flow.mmd",
    "\\\\server\\share\\flow.mmd", ".git/flow.mmd", ".GIT/hooks/x.md", "con.mmd", "flow.py", "a//b.mmd",
])
def test_export_path_traversal_is_refused(call, file_path):
    bad(call("export_mermaid", flow_id=SEED_FLOW_ID, write_file=True, file_path=file_path), "path.denied")


@pytest.mark.parametrize("workspace", ["C:\\", "C:/Users", "/mnt/c/tmp", "relative/dir", str(ROOT), str(ROOT / "src")])
def test_export_workspace_is_confined(data_dir, workspace):
    with pytest.raises(AppError) as caught:
        resolve_export_path(data_dir, "flow.mmd", workspace)
    assert caught.value.code == "path.denied"
    outside = data_dir / "any_external"
    outside.mkdir(exist_ok=True)
    with pytest.raises(AppError) as caught_ext:
        resolve_export_path(data_dir, "flow.mmd", str(outside))
    assert caught_ext.value.code == "path.denied"


def test_export_symlink_escape_is_refused(data_dir):
    outside = data_dir / "outside"
    exports = data_dir / "exports"
    outside.mkdir()
    exports.mkdir()
    try:
        os.symlink(outside, exports / "link", target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        # Windows junctions exercise the same escape without symlink privilege.
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                        "New-Item -ItemType Junction -Path exports/link -Target (Resolve-Path outside).Path"],
                       cwd=data_dir, check=True, capture_output=True, env=child_env(data_dir))
    with pytest.raises(AppError):
        resolve_export_path(data_dir, "link/flow.mmd")
    (exports / "link").rename(data_dir / "linked_exports")
    exports.rmdir()
    (data_dir / "linked_exports").rename(exports)
    with pytest.raises(AppError):
        resolve_export_path(data_dir, "flow.md")
    assert not list(outside.iterdir())


def test_mermaid_labels_cannot_break_out():
    flow = seed_flow()
    flow["steps"][0]["name"] = 'x"]\n click n1 "javascript:1" <b>|'
    text = compiler.to_mermaid(flow)
    line = text.splitlines()[1]
    assert line.count('"') == 2 and "<" not in line and "|" not in line
    assert len(text.splitlines()) == 1 + 6 + 6


def test_session_state(call):
    before = ok(call("session_state"))
    assert before["active_flow_id"] == before["active_id"] == SEED_FLOW_ID
    after = ok(call("session_state", action="update", selected_step_id="build", actor="master",
                    expected_revision=before["revision"]))
    assert after["revision"] == before["revision"] + 1 and after["actor"] == "master"
    stale = bad(call("session_state", action="update", expected_revision=before["revision"]),
                "apps.revision_conflict")
    assert stale["current_revision"] == after["revision"]
    bad(call("session_state", action="update", selected_step_id="ghost"), "step.not_found")
    bad(call("session_state", action="update", active_flow_id="ghost"), "flow.not_found")
    bad(call("session_state", action="wipe"), "request.invalid_arguments")
    ok(call("dry_run_simulate", flow_id=SEED_FLOW_ID))
    assert ok(call("session_state"))["activity"][0]["tool"] == "dry_run_simulate"
    assert ok(call("session_state", action="clear_activity"))["activity"] == []


def test_activity_is_bounded(call, data_dir):
    for index in range(35):
        ok(call("step_manage", flow_id=SEED_FLOW_ID, action="move", step_id="build", x=index, y=1))
    assert len(ok(call("session_state"))["activity"]) == 30


def test_preflight(call):
    result = ok(call("preflight"))
    assert result["ready"] and result["journal_mode"] == "wal" and result["version"] == "0.1.2"
    assert result["templates"] == sorted(TEMPLATES)


def test_preflight_reports_unusable_storage(data_dir):
    (data_dir / "app.sqlite3").write_bytes(b"this is not a database" * 200)
    result = invoke("preflight", {}, data_dir=data_dir)
    bad(result, "storage.error")
    validate(SPECS["preflight"]["output_schema"], result)


# -- persistence, context and transports --------------------------------

def test_persistence_and_host_tables_coexist(data_dir):
    db = data_dir / "app.sqlite3"
    with sqlite3.connect(db) as con:  # the host creates its tables first
        con.execute("CREATE TABLE app_state (id INTEGER PRIMARY KEY, state_json TEXT)")
        con.execute("CREATE TABLE app_activity (revision INTEGER PRIMARY KEY)")
    con.close()
    context = {"db_path": str(db), "read_only": False}
    ok(invoke("flow_create", {"name": "Kept"}, context))
    names = [f["name"] for f in ok(invoke("flow_list", {}, {**context, "read_only": True}))["flows"]]
    assert "Kept" in names and len(names) == 2
    bad(invoke("flow_create", {"name": "No"}, {**context, "read_only": True}), "permission.read_only")


def test_unknown_tool(data_dir):
    bad(invoke("shell_exec", {}, data_dir=data_dir), "tool.unknown")
    bad(invoke(None, {}, data_dir=data_dir), "tool.unknown")
    bad(invoke("flow_list", [], data_dir=data_dir), "request.invalid_arguments")


def child_env(data_dir):
    return {**os.environ, "TMP": str(data_dir), "TEMP": str(data_dir), "TMPDIR": str(data_dir),
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"}


def run_cli(data_dir, *args, stdin=b""):
    done = subprocess.run([sys.executable, str(ROOT / "src" / "main.py"), *args], input=stdin,
                          capture_output=True, cwd=ROOT, env=child_env(data_dir), timeout=120)
    assert done.returncode == 0, done.stderr.decode(errors="replace")
    return [json.loads(line) for line in done.stdout.splitlines()]


def test_cli_flags(data_dir):
    assert set(run_cli(data_dir, "--list-tools")[0]["tools"]) == EXPECTED_TOOLS
    out = run_cli(data_dir, "--data-dir", str(data_dir), "--tool", "flow_validate",
                  "--arguments", json.dumps({"flow_id": SEED_FLOW_ID}))
    assert out[0]["ok"] and out[0]["valid"]
    bad(run_cli(data_dir, "--tool", "flow_list", "--arguments", "{")[0], "request.invalid_json")


def test_stdin_json_and_jsonl(data_dir):
    envelope = {"tool": "flow_list", "arguments": {}, "data_dir": str(data_dir), "request_id": "r1"}
    single = run_cli(data_dir, stdin=json.dumps(envelope, indent=2).encode())
    assert single[0]["request_id"] == "r1" and single[0]["result"]["total"] == 1
    lines = run_cli(data_dir, "--data-dir", str(data_dir),
                    stdin=b'{"tool":"preflight"}\nnot json\n{"tool":"flow_list"}\n')
    assert [r["ok"] for r in lines] == [True, False, True]
    bad(run_cli(data_dir)[0], "request.empty")
    bad(run_cli(data_dir, stdin=b"x" * (4 * 1024 * 1024 + 1))[0], "request.too_large")


def test_host_bootstrap_style_loading(data_dir):
    """The host runs `python -I -B` and loads main.py by path with src on sys.path."""
    code = (
        "import importlib.util,json,sys\n"
        f"sys.path.insert(0, {str(ROOT / 'src')!r})\n"
        f"spec = importlib.util.spec_from_file_location('rocko_app_entry', {str(ROOT / 'src' / 'main.py')!r})\n"
        "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n"
        f"print(json.dumps(mod.invoke('flow_list', {{}}, {{'db_path': {str(data_dir / 'app.sqlite3')!r}}})))\n"
    )
    done = subprocess.run([sys.executable, "-I", "-B", "-c", code], capture_output=True,
                          env=child_env(data_dir), timeout=120)
    assert done.returncode == 0, done.stderr.decode(errors="replace")
    assert json.loads(done.stdout)["total"] == 1


# -- output budget ------------------------------------------------------

def test_worst_case_flow_stays_within_stdout_budget(call, data_dir):
    wide = "\U0001F6A6"  # four UTF-8 bytes per character
    flow_id = ok(call("flow_create", name=wide * 80, description=wide * 400))["flow_id"]
    # Write the maximum document in one transaction rather than 120 tool calls.
    steps = [{
        "id": f"s{i:02d}-" + "x" * 40, "type": "rocko_app_tool", "name": wide * 80,
        "config": {"app_id": wide * 64, "tool_name": wide * 48,
                   "arguments_json": json.dumps({"k": wide * 980}, ensure_ascii=False),
                   "message": wide * 300, "criteria": wide * 300},
        "retry_count": 5, "timeout_s": 86400, "x": 4000, "y": 4000,
    } for i in range(engine.MAX_STEPS)]
    edges = [{"from_step": steps[a]["id"], "to_step": steps[b]["id"], "condition": wide * 80}
             for a in range(40) for b in (a + 1, a + 2) if b < 40] + [
             {"from_step": steps[0]["id"], "to_step": steps[b]["id"], "condition": wide * 80}
             for b in range(3, 6)]
    assert len(edges) == engine.MAX_EDGES
    con = sqlite3.connect(data_dir / "app.sqlite3")
    with con:
        con.execute("UPDATE fs_flows SET doc_json = ? WHERE id = ?",
                    (json.dumps({"steps": steps, "edges": edges}), flow_id))
    con.close()

    got_steps, got_edges = [], []
    for _ in range(100):
        page = ok(call("flow_get", flow_id=flow_id, step_offset=len(got_steps), edge_offset=len(got_edges)))
        got_steps += page["steps"]
        got_edges += page["edges"]
        if len(got_steps) >= page["step_total"] and len(got_edges) >= page["edge_total"]:
            break
    assert [s["id"] for s in got_steps] == [s["id"] for s in steps] and got_edges == edges
    for tool in ("flow_validate", "dry_run_simulate", "export_mermaid", "session_state"):
        result = ok(call(tool, **({} if tool == "session_state" else {"flow_id": flow_id})))
        assert len(json.dumps(result, ensure_ascii=False).encode()) <= 35_000
        if tool == "dry_run_simulate":
            assert len(result["steps"]) == len(result["waves"]) == 40
        if tool == "export_mermaid":
            assert result["mermaid"] == "" and result["truncated"]
    ok(call("flow_list"))
    export = ok(call("rocko_workflow_export", flow_id=flow_id))
    assert export["workload_count"] == 41 and any("capped" in w for w in export["warnings"])
    bad(call("rocko_workflow_export", flow_id=flow_id, review_mode="per_step"), "flow.invalid")


def test_fit_truncates_without_new_keys():
    result = fit({"ok": True, "items": ["y" * 100] * 1000, "note": "z"})
    assert len(encode(result)) <= 35_000 and result["truncated"] is True
    assert set(result) == {"ok", "items", "note", "truncated"}


# -- UI static checks ---------------------------------------------------

UI = ROOT / "ui"
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
       "font-src 'self'; base-uri 'none'; form-action 'none'; object-src 'none'")


class Audit(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags, self.ids = [], set()

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        self.ids.add(dict(attrs).get("id"))


def test_ui_strict_csp_and_no_inline_code():
    html = (UI / "index.html").read_text(encoding="utf-8")
    assert f'content="{CSP}"' in html
    audit = Audit()
    audit.feed(html)
    for tag, attrs in audit.tags:
        assert tag not in {"style", "form", "iframe"}
        assert not [a for a in attrs if a.startswith("on") or a == "style"]
        if tag == "script":
            assert attrs == {"type": "module", "src": "app.js"}
    used = set()
    for script in UI.glob("*.js"):
        used |= set(re.findall(r"(?:\$|\bon)\('([a-z-]+)'[,)]", script.read_text(encoding="utf-8")))
    assert used - {"a"} <= audit.ids, used - audit.ids


def test_ui_scripts_are_safe_and_offline():
    for path in UI.iterdir():
        text = path.read_text(encoding="utf-8")
        for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "new Function",
                       "document.write", "confirm(", "setAttribute('style'"):
            assert banned not in text, f"{banned} in {path.name}"
        urls = set(re.findall(r"https?://[^\s'\"()]+", text))
        assert urls <= {"http://www.w3.org/2000/svg"}, path.name
    css = (UI / "styles.css").read_text(encoding="utf-8")
    for needed in ("prefers-reduced-motion", "forced-colors", "overscroll-behavior: contain",
                   ":focus-visible", "tabular-nums", "@media (hover: hover)"):
        assert needed in css


def test_ui_bridge_protocol():
    bridge = (UI / "bridge.js").read_text(encoding="utf-8")
    assert "APP_ID = 'rocko-flow-studio'" in bridge and "'rocko-app-bridge'" in bridge
    app = (UI / "app.js").read_text(encoding="utf-8")
    assert "from './bridge.js'" in app and "connect(APP_ID" in app
    assert "expected_revision" in app and "apps.revision_conflict" in app
    called = set()
    for script in UI.glob("*.js"):
        called |= set(re.findall(r"(?:call|mutate)\('([a-z_]+)'", script.read_text(encoding="utf-8")))
    assert called and called <= EXPECTED_TOOLS


def test_no_secret_shaped_strings():
    pattern = re.compile(r"\b(?:gh[opusr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|"
                         r"hf_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{35,})|-----BEGIN [A-Z ]*PRIVATE KEY")
    skip = {".git", "data", "__pycache__"}
    for path in ROOT.rglob("*"):
        if path.is_file() and not skip & set(path.relative_to(ROOT).parts):
            assert not pattern.search(path.read_text(encoding="utf-8", errors="ignore")), path


def test_host_app_state_revision_bumped_on_content_writes_only(data_dir):
    db = data_dir / "app.sqlite3"
    con = sqlite3.connect(db)
    try:
        con.execute(
            "CREATE TABLE app_state (id INTEGER PRIMARY KEY, state_json TEXT NOT NULL, "
            "state_revision INTEGER NOT NULL DEFAULT 1, updated_at_ns INTEGER NOT NULL DEFAULT 0)"
        )
        con.execute("INSERT INTO app_state (id, state_json, state_revision, updated_at_ns) VALUES (1, '{}', 1, 0)")
        con.commit()
    finally:
        con.close()

    def host_rev():
        c = sqlite3.connect(db)
        try:
            return c.execute("SELECT state_revision FROM app_state WHERE id = 1").fetchone()[0]
        finally:
            c.close()

    # session_state update MUST NOT bump app_state.state_revision.
    ok(invoke("session_state", {"action": "update", "selected_step_id": "build"}, data_dir=data_dir))
    assert host_rev() == 1

    # Content writes MUST bump app_state.state_revision.
    created = ok(invoke("flow_create", {"name": "RevTest"}, data_dir=data_dir))
    assert host_rev() == 2
    ok(invoke("step_manage", {"flow_id": created["flow_id"], "action": "add", "type": "transform", "name": "S1"}, data_dir=data_dir))
    assert host_rev() == 3


def test_ui_ux_and_responsive_regressions():
    html = (UI / "index.html").read_text(encoding="utf-8")
    # add-type defaults to transform (valid immediately with just a step name).
    select_match = re.search(r'<select id="add-type">(.*?)</select>', html, re.S)
    assert select_match
    first_opt = re.search(r'<option[^>]*value="([^"]+)"', select_match.group(1))
    assert first_opt and first_opt.group(1) == "transform"

    app_js = (UI / "app.js").read_text(encoding="utf-8")
    # mutate() reads state.flow.revision inside run(), not at queue time.
    mutate_fn = re.search(r"function mutate\(tool, args\)\s*\{(.*?)\n\}", app_js, re.S)
    assert mutate_fn and "const expected_revision = state.flow.revision" in mutate_fn.group(1)
    assert "const { flow_id, revision } = state.flow" not in mutate_fn.group(1)
    # addStepDialog prefills app_id/tool_name when rocko_app_tool is selected.
    assert "type === 'rocko_app_tool'" in app_js and "app_id:" in app_js and "tool_name:" in app_js

    css = (UI / "styles.css").read_text(encoding="utf-8")
    assert "@media (max-width: 960px)" in css and "@media (max-width: 1180px)" not in css


def test_exact_host_db_and_context_errors(data_dir):
    db = data_dir / "private" / "studio.db"
    ctx = {"db_path": db, "data_dir": data_dir, "actor": "tester"}
    ok(invoke("flow_create", {"name": "Shared"}, ctx))
    assert db.is_file() and not list(data_dir.rglob("app.sqlite3"))
    assert ok(invoke("flow_list", context={"db_path": db}))["total"] == 2
    bad(invoke([], {}, ctx), "tool.unknown")
    bad(invoke("flow_list", {}, {"db_path": 123}), "request.invalid")


def test_delete_selection_and_preserve_existing_condition(call):
    flow_id = SEED_FLOW_ID
    ok(link(call, flow_id, "build", "diagnostics", condition="yes"))
    ok(link(call, flow_id, "build", "diagnostics"))
    flow = ok(call("flow_get", flow_id=flow_id))
    assert flow["edges"][1]["condition"] == "yes"
    before = ok(call("session_state", action="update", selected_step_id="build"))
    ok(call("step_manage", action="delete", flow_id=flow_id, step_id="build"))
    after = ok(call("session_state"))
    assert not after["selected_step_id"] and after["revision"] == before["revision"] + 1


def test_diamond_and_invalid_edges():
    flow = seed_flow()
    flow["steps"] = flow["steps"][:4]
    flow["edges"] = flow["edges"][:4]
    assert engine.topo_sort(flow)[2] == []
    trace = engine.simulate("demo", flow)
    assert trace["steps"][-1]["start_ms"] == 270_000
    assert trace["wall_clock_ms"] == 390_000
    flow["edges"].append(dict(from_step="build", to_step="build", condition=""))
    assert engine.topo_sort(flow)[0] == []
    assert [i["step_id"] for i in engine.analyze(flow)["issues"] if i["code"] == "graph.cycle"] == ["build"]
    flow["edges"][-1]["from_step"] = "missing"
    with pytest.raises(ValueError, match="missing step"):
        engine.simulate("demo", flow)


def test_duplicate_branch_choices_do_not_write(call):
    flow_id = ok(call("template_apply", template_id="nightly_qa_sweep"))["flow_id"]
    bad(call("dry_run_simulate", flow_id=flow_id,
             branch_choices=[{"step_id": "verdict", "choice": c} for c in ("red", "green")]), "flow.invalid")
    assert ok(call("run_list", flow_id=flow_id))["total"] == 0


def test_export_readiness(call):
    args = dict(flow_id=SEED_FLOW_ID, owner_capsule_id="o", worker_capsule_id="w")
    bad(call("rocko_workflow_export", **args, reviewer_capsule_id="w"), "flow.invalid")
    result = ok(call("rocko_workflow_export", **args, reviewer_capsule_id="REPLACE_REVIEWER_CAPSULE_ID"))
    assert not result["ready_to_submit"]


def test_mermaid_entities_and_directives():
    flow = seed_flow()
    flow["edges"][0]["condition"] = r'%%{init:}%% &lt; \x60 \"|'
    line = compiler.to_mermaid(flow).splitlines()[7]
    assert "%%" not in line and "&lt;" not in line and "\\" not in line
    assert line.count('"') == line.count("|") == 2


def test_nested_budget_keeps_one_complete_step():
    step = {"config": {"message": "\U0001F6A6" * 300}}
    result = fit({"ok": True, "flow_id": "flow-123", "steps": [step],
                  "validation": {"issues": ["x" * 600] * 60}})
    assert result["flow_id"] == "flow-123" and result["steps"] == [step]
    assert result["truncated"] and len(encode(result)) <= 35_000
