"""Hardening tests: host state_revision, stdout caps, page-cache eviction, path safety."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import engine  # noqa: E402
from src.main import invoke  # noqa: E402
from src.storage import (  # noqa: E402
    HOST_APP_STATE_COLS,
    cleanup_stale_temp_files,
    evict_page_cache,
)
from src.templates import SEED_FLOW_ID  # noqa: E402
from src.tools import error, sanitize_text, worst_case_json_bytes  # noqa: E402
from src.validation import resolve_export_path  # noqa: E402

ON_C_DRIVE = os.name == "nt" and ROOT.drive.lower() == "c:"


@pytest.fixture
def data_dir():
    path = ROOT / "data" / "test-tmp" / uuid.uuid4().hex
    path.mkdir(parents=True)
    yield path
    shutil.rmtree(path, ignore_errors=False)


def _host_row(db: Path):
    con = sqlite3.connect(db)
    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(app_state)")]
        row = con.execute("SELECT * FROM app_state WHERE id = 1").fetchone()
        return cols, dict(zip(cols, row)) if row else None
    finally:
        con.close()


def test_creates_exact_host_8_column_app_state_when_absent(data_dir):
    res = invoke("flow_create", {"name": "AutoState"}, data_dir=data_dir)
    assert res["ok"] is True
    db = data_dir / "app.sqlite3"
    cols, row = _host_row(db)
    assert set(cols) == HOST_APP_STATE_COLS and len(cols) == 8
    assert row is not None and row["state_revision"] >= 2
    assert row["state_json"] == "{}"


def test_host_app_state_preserves_columns_and_journal_mode(data_dir):
    db = data_dir / "custom_host.sqlite3"
    con = sqlite3.connect(db)
    try:
        con.execute("PRAGMA journal_mode = DELETE")
        con.execute(
            """CREATE TABLE app_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                state_json TEXT NOT NULL,
                state_revision INTEGER NOT NULL DEFAULT 1,
                updated_at_ns INTEGER NOT NULL,
                last_actor_kind TEXT NOT NULL DEFAULT 'system',
                last_actor_id TEXT NOT NULL DEFAULT 'host',
                last_actor_label TEXT NOT NULL DEFAULT 'Host',
                last_tool TEXT NOT NULL DEFAULT ''
            )"""
        )
        con.execute(
            "INSERT INTO app_state VALUES (1, '{\"k\":\"v\"}', 7, 100, 'human', 'u1', 'Owner', 'host.init')"
        )
        con.commit()
    finally:
        con.close()

    ctx = {"db_path": db}
    # Read-only and UI-only session calls MUST NOT bump state_revision.
    for tool, args in (
        ("flow_list", {}),
        ("flow_get", {"flow_id": SEED_FLOW_ID}),
        ("flow_validate", {"flow_id": SEED_FLOW_ID}),
        ("run_list", {"flow_id": SEED_FLOW_ID}),
        ("rocko_workflow_export", {"flow_id": SEED_FLOW_ID}),
        ("preflight", {}),
        ("session_state", {"action": "get"}),
        ("session_state", {"action": "update", "selected_step_id": "build"}),
        ("session_state", {"action": "clear_activity"}),
        ("export_mermaid", {"flow_id": SEED_FLOW_ID, "write_file": False}),
    ):
        assert invoke(tool, args, ctx)["ok"] is True

    _, after_reads = _host_row(db)
    assert after_reads["state_revision"] == 7
    assert after_reads["updated_at_ns"] == 100

    # Mutating tools MUST bump state_revision and preserve host columns.
    rev = 7
    created = invoke("flow_create", {"name": "Mutated"}, ctx)
    assert created["ok"] is True
    rev += 1
    assert _host_row(db)[1]["state_revision"] == rev

    fid = created["flow_id"]
    assert invoke("step_manage", {"flow_id": fid, "action": "add", "type": "transform", "name": "S1"}, ctx)["ok"]
    rev += 1
    assert _host_row(db)[1]["state_revision"] == rev

    assert invoke("step_manage", {"flow_id": fid, "action": "add", "type": "transform", "name": "S2"}, ctx)["ok"]
    rev += 1
    assert _host_row(db)[1]["state_revision"] == rev

    assert invoke("edge_connect", {"flow_id": fid, "action": "add", "from_step": "s1", "to_step": "s2"}, ctx)["ok"]
    rev += 1
    assert _host_row(db)[1]["state_revision"] == rev

    assert invoke("dry_run_simulate", {"flow_id": fid}, ctx)["ok"]
    rev += 1
    assert _host_row(db)[1]["state_revision"] == rev

    assert invoke("run_record", {"flow_id": fid, "status": "passed", "steps": [{"step_id": "s1", "status": "passed"}]}, ctx)["ok"]
    rev += 1
    assert _host_row(db)[1]["state_revision"] == rev

    assert invoke("template_apply", {"template_id": "research_digest"}, ctx)["ok"]
    rev += 1
    assert _host_row(db)[1]["state_revision"] == rev

    if not ON_C_DRIVE:
        assert invoke("export_mermaid", {"flow_id": fid, "write_file": True}, ctx)["ok"]
        rev += 1
        assert _host_row(db)[1]["state_revision"] == rev

    _, final = _host_row(db)
    assert final["state_json"] == '{"k":"v"}'
    assert final["last_actor_kind"] == "human"
    assert final["last_actor_id"] == "u1"
    assert final["last_actor_label"] == "Owner"
    assert final["last_tool"] == "host.init"
    assert final["updated_at_ns"] > 100

    # Journal mode of existing host DB must NOT have been altered to WAL.
    con = sqlite3.connect(db)
    try:
        mode = con.execute("PRAGMA journal_mode").fetchone()[0].lower()
    finally:
        con.close()
    assert mode == "delete"


def test_worst_case_ascii_and_utf8_stdout_budget(data_dir):
    wide = "\U0001F6A6"
    created = invoke("flow_create", {"name": wide * 80, "description": wide * 400}, data_dir=data_dir)
    assert created["ok"] is True
    fid = created["flow_id"]

    steps = [{
        "id": f"s{i:02d}-" + "x" * 40, "type": "rocko_app_tool", "name": wide * 80,
        "config": {
            "app_id": wide * 64, "tool_name": wide * 48,
            "arguments_json": json.dumps({"k": wide * 980}, ensure_ascii=False),
            "message": wide * 300, "criteria": wide * 300,
        },
        "retry_count": 5, "timeout_s": 86400, "x": 4000, "y": 4000,
    } for i in range(engine.MAX_STEPS)]
    edges = [
        {"from_step": steps[a]["id"], "to_step": steps[b]["id"], "condition": wide * 80}
        for a in range(40) for b in (a + 1, a + 2) if b < 40
    ] + [
        {"from_step": steps[0]["id"], "to_step": steps[b]["id"], "condition": wide * 80}
        for b in range(3, 6)
    ]

    con = sqlite3.connect(data_dir / "app.sqlite3")
    with con:
        con.execute("UPDATE fs_flows SET doc_json = ? WHERE id = ?",
                    (json.dumps({"steps": steps, "edges": edges}, ensure_ascii=False), fid))
    con.close()

    for tool, args in (
        ("flow_list", {}),
        ("flow_get", {"flow_id": fid}),
        ("flow_validate", {"flow_id": fid}),
        ("dry_run_simulate", {"flow_id": fid}),
        ("export_mermaid", {"flow_id": fid}),
        ("rocko_workflow_export", {"flow_id": fid}),
        ("session_state", {"action": "get"}),
    ):
        payload = invoke(tool, args, data_dir=data_dir)
        worst = max(
            len(json.dumps(payload, ensure_ascii=True).encode("utf-8")),
            len(json.dumps(payload, ensure_ascii=False).encode("utf-8")),
        )
        assert worst <= 36_000, f"{tool} exceeded 36 KiB worst-case: {worst}"
        assert worst_case_json_bytes(payload) == worst


def test_ansi_and_control_char_sanitization():
    raw = "\x1b[31mboom\x1b[0m\x00\x07\x7fok"
    assert sanitize_text(raw) == "boomok"
    err = error("x.fail", raw)
    assert err["error"]["message"] == "boomok"


def test_evict_page_cache_behavior(data_dir, monkeypatch):
    small = data_dir / "small.bin"
    small.write_bytes(b"a" * 1024)
    big = data_dir / "big.bin"
    big.write_bytes(b"b" * 8192)

    calls = []
    monkeypatch.setattr(os, "posix_fadvise", lambda fd, off, length, adv: calls.append((fd, off, length, adv)), raising=False)
    monkeypatch.setattr(os, "POSIX_FADV_DONTNEED", 4, raising=False)

    assert evict_page_cache(small, min_bytes=4096) is False
    assert evict_page_cache(big, min_bytes=4096) is True
    assert len(calls) == 1 and calls[0][1:] == (0, 0, 4)

    # OSError is swallowed cleanly.
    def fail_advise(*_args):
        raise OSError("unsupported")

    monkeypatch.setattr(os, "posix_fadvise", fail_advise, raising=False)
    assert evict_page_cache(big, min_bytes=4096) is False

    # Symlink refusal.
    link = data_dir / "link.bin"
    try:
        os.symlink(big, link)
    except OSError:
        pytest.skip("symlinks unavailable without privilege on this host")
    monkeypatch.setattr(os, "posix_fadvise", lambda *a: calls.append(a), raising=False)
    assert evict_page_cache(link, min_bytes=1) is False


def test_cleanup_stale_temp_files(data_dir):
    stale = data_dir / "old.tmp"
    fresh = data_dir / "new.tmp"
    keep = data_dir / "keep.mmd"
    stale.write_text("old", encoding="utf-8")
    fresh.write_text("new", encoding="utf-8")
    keep.write_text("keep", encoding="utf-8")
    old_ts = time.time() - 48 * 3600
    os.utime(stale, (old_ts, old_ts))

    assert cleanup_stale_temp_files(data_dir, max_age_seconds=24 * 3600) == 1
    assert not stale.exists() and fresh.exists() and keep.exists()


@pytest.mark.parametrize("bad_path", [
    "C:/flow.mmd", "c:\\flow.mmd", "/mnt/c/flow.mmd", "/cygdrive/c/flow.mmd",
    "\\\\?\\C:\\flow.mmd", "\\\\server\\share\\flow.mmd", "../x.mmd",
])
def test_off_c_and_device_paths_rejected(data_dir, bad_path):
    with pytest.raises(Exception) as exc:
        resolve_export_path(data_dir, bad_path)
    assert getattr(exc.value, "code", None) == "path.denied"


def test_no_os_kill_in_src():
    for py in (ROOT / "src").glob("*.py"):
        assert "os.kill" not in py.read_text(encoding="utf-8"), py.name


def test_ui_js_syntax_with_node_if_available():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    for js in sorted((ROOT / "ui").glob("*.js")):
        done = subprocess.run([node, "--check", str(js)], capture_output=True, timeout=30)
        assert done.returncode == 0, done.stderr.decode(errors="replace")
