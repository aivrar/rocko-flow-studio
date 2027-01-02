"""Private SQLite persistence for Rocko Flow Studio.

Table names are prefixed so they never collide with the host's own ``app_*``
tables, which live in the same ``app.sqlite3``.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import stat
import time
import uuid

if __package__:
    from .templates import SEED_FLOW_ID, seed_flow
else:
    from templates import SEED_FLOW_ID, seed_flow

DB_NAME = "app.sqlite3"
MAX_FLOWS = 100
MAX_RUNS_PER_FLOW = 200
MAX_ACTIVITY = 100
PAGE_CACHE_EVICT_MIN_BYTES = 4 * 1024 * 1024
STALE_TEMP_MAX_AGE_S = 24 * 3600

HOST_APP_STATE_DDL = """CREATE TABLE IF NOT EXISTS app_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    state_json TEXT NOT NULL,
    state_revision INTEGER NOT NULL DEFAULT 1,
    updated_at_ns INTEGER NOT NULL,
    last_actor_kind TEXT NOT NULL DEFAULT 'system',
    last_actor_id TEXT NOT NULL DEFAULT 'host',
    last_actor_label TEXT NOT NULL DEFAULT 'Host',
    last_tool TEXT NOT NULL DEFAULT ''
)"""

HOST_APP_STATE_COLS = frozenset({
    "id", "state_json", "state_revision", "updated_at_ns",
    "last_actor_kind", "last_actor_id", "last_actor_label", "last_tool",
})


def evict_page_cache(fd_or_path, min_bytes: int = PAGE_CACHE_EVICT_MIN_BYTES) -> bool:
    """Best-effort Linux/WSL2 page-cache eviction for files >= min_bytes (symlink-safe)."""
    if not (hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED")):
        return False
    opened_fd = None
    try:
        if isinstance(fd_or_path, int):
            fd = fd_or_path
        elif hasattr(fd_or_path, "fileno"):
            fd = fd_or_path.fileno()
        else:
            raw_path = os.fspath(fd_or_path)
            if stat.S_ISLNK(os.lstat(raw_path).st_mode):
                return False
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            opened_fd = os.open(raw_path, flags)
            fd = opened_fd
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size < min_bytes:
            return False
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        return True
    except (OSError, ValueError, TypeError):
        return False
    finally:
        if opened_fd is not None:
            try:
                os.close(opened_fd)
            except OSError:
                pass


def cleanup_stale_temp_files(directory: Path, max_age_seconds: int = STALE_TEMP_MAX_AGE_S) -> int:
    """Best-effort removal of stale non-symlink *.tmp files older than max_age_seconds."""
    removed = 0
    cutoff = time.time() - max_age_seconds
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.name.endswith(".tmp"):
                    continue
                try:
                    st = os.lstat(entry.path)
                    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                        continue
                    if st.st_mtime < cutoff:
                        os.unlink(entry.path)
                        removed += 1
                except OSError:
                    continue
    except OSError:
        pass
    return removed

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS fs_flows (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL,
        default_timeout_s INTEGER NOT NULL, default_retries INTEGER NOT NULL,
        revision INTEGER NOT NULL, doc_json TEXT NOT NULL,
        created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS fs_runs (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
        flow_id TEXT NOT NULL REFERENCES fs_flows(id) ON DELETE CASCADE,
        mode TEXT NOT NULL, status TEXT NOT NULL, flow_revision INTEGER NOT NULL,
        duration_ms INTEGER NOT NULL, serial_ms INTEGER NOT NULL,
        steps_json TEXT NOT NULL, note TEXT NOT NULL, actor TEXT NOT NULL,
        created_at INTEGER NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS fs_runs_flow ON fs_runs(flow_id, seq)",
    "CREATE TABLE IF NOT EXISTS fs_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS fs_activity (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, at INTEGER NOT NULL,
        actor TEXT NOT NULL, tool TEXT NOT NULL, summary TEXT NOT NULL,
        flow_id TEXT NOT NULL)""",
)


class AppError(Exception):
    """Typed, user-facing tool failure."""

    def __init__(self, code: str, message: str, current_revision: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.current_revision = current_revision


def now_ms() -> int:
    return int(time.time() * 1000)


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def check_revision(expected, current: int, subject: str) -> None:
    if expected is not None and expected != current:
        raise AppError(
            "apps.revision_conflict",
            f"Stale {subject} revision: you sent {expected}, current is {current}. "
            "Reload, then reapply your change.",
            current,
        )


class Store:
    def __init__(self, data_dir: Path, db_path=None):
        self.path = Path(db_path).absolute() if db_path else Path(data_dir).resolve() / DB_NAME
        self.data_dir = self.path.parent.resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._init()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.path), timeout=30.0, isolation_level=None)
        try:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA busy_timeout = 30000")
            con.execute("PRAGMA foreign_keys = ON")
            con.execute("PRAGMA temp_store = MEMORY")
        except BaseException:
            con.close()
            raise
        return con

    @contextmanager
    def read(self):
        con = self._connect()
        try:
            con.execute("BEGIN")
            yield con
        finally:
            con.close()

    @contextmanager
    def write(self):
        con = self._connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            try:
                yield con
            except BaseException:
                con.execute("ROLLBACK")
                raise
            con.execute("COMMIT")
        finally:
            con.close()

    def _init(self) -> None:
        existed = self.path.exists() and self.path.stat().st_size > 0
        if not existed:
            con = self._connect()
            try:
                con.execute("PRAGMA journal_mode = WAL")
            except sqlite3.Error:
                pass
            finally:
                con.close()
        with self.read() as con:
            try:
                if con.execute("SELECT 1 FROM fs_meta WHERE key = 'seeded'").fetchone():
                    return
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc):
                    raise
        with self.write() as con:
            for statement in SCHEMA:
                con.execute(statement)
            if con.execute("SELECT 1 FROM fs_meta WHERE key = 'seeded'").fetchone():
                return
            seed = seed_flow()
            self.insert_flow(con, SEED_FLOW_ID, seed)
            self.save_session(
                con,
                {"revision": 1, "active_flow_id": SEED_FLOW_ID, "selected_step_id": "", "actor": "system"},
            )
            con.execute("INSERT INTO fs_meta(key, value) VALUES ('seeded', '1')")

    # -- flows ---------------------------------------------------------
    def insert_flow(self, con, flow_id: str, flow: dict) -> None:
        if con.execute("SELECT COUNT(*) FROM fs_flows").fetchone()[0] >= MAX_FLOWS:
            raise AppError("flow.limit", f"Flow limit of {MAX_FLOWS} reached.")
        stamp = now_ms()
        con.execute(
            "INSERT INTO fs_flows VALUES (?,?,?,?,?,?,?,?,?)",
            (
                flow_id, flow["name"], flow["description"], flow["default_timeout_s"],
                flow["default_retries"], 1,
                json.dumps({"steps": flow["steps"], "edges": flow["edges"]}, ensure_ascii=False),
                stamp, stamp,
            ),
        )

    @staticmethod
    def _flow(row) -> dict:
        flow = {key: row[key] for key in row.keys() if key != "doc_json"}
        flow.update(json.loads(row["doc_json"]))
        return flow

    def get_flow(self, con, flow_id: str) -> dict:
        row = con.execute("SELECT * FROM fs_flows WHERE id = ?", (flow_id,)).fetchone()
        if row is None:
            raise AppError("flow.not_found", f"No flow with id '{flow_id}'. Call flow_list.")
        return self._flow(row)

    def list_flows(self, con) -> list[dict]:
        rows = con.execute("SELECT * FROM fs_flows ORDER BY updated_at DESC, id").fetchall()
        return [self._flow(row) for row in rows]

    def save_doc(self, con, flow: dict) -> int:
        flow["revision"] += 1
        flow["updated_at"] = now_ms()
        con.execute(
            "UPDATE fs_flows SET revision = ?, doc_json = ?, updated_at = ? WHERE id = ?",
            (
                flow["revision"],
                json.dumps({"steps": flow["steps"], "edges": flow["edges"]}, ensure_ascii=False),
                flow["updated_at"], flow["id"],
            ),
        )
        return flow["revision"]

    # -- runs ----------------------------------------------------------
    def add_run(self, con, run: dict) -> str:
        run_id = new_id("run")
        con.execute(
            "INSERT INTO fs_runs(id, flow_id, mode, status, flow_revision, duration_ms,"
            " serial_ms, steps_json, note, actor, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                run_id, run["flow_id"], run["mode"], run["status"], run["flow_revision"],
                run["duration_ms"], run["serial_ms"],
                json.dumps(run["steps"], ensure_ascii=False), run["note"], run["actor"], now_ms(),
            ),
        )
        con.execute(
            "DELETE FROM fs_runs WHERE flow_id = ? AND seq NOT IN"
            " (SELECT seq FROM fs_runs WHERE flow_id = ? ORDER BY seq DESC LIMIT ?)",
            (run["flow_id"], run["flow_id"], MAX_RUNS_PER_FLOW),
        )
        return run_id

    @staticmethod
    def run_summary(row) -> dict:
        return {
            "run_id": row["id"], "mode": row["mode"], "status": row["status"],
            "flow_revision": row["flow_revision"], "duration_ms": row["duration_ms"],
            "serial_ms": row["serial_ms"], "note": row["note"], "actor": row["actor"],
            "created_at": row["created_at"], "step_count": len(json.loads(row["steps_json"])),
        }

    def runs(self, con, flow_id: str, status: str | None = None, limit: int = 10, offset: int = 0):
        clause, params = "flow_id = ?", [flow_id]
        if status:
            clause += " AND status = ?"
            params.append(status)
        total = con.execute(f"SELECT COUNT(*) FROM fs_runs WHERE {clause}", params).fetchone()[0]
        rows = con.execute(
            f"SELECT * FROM fs_runs WHERE {clause} ORDER BY seq DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        return [self.run_summary(row) for row in rows], total

    # -- session + activity --------------------------------------------
    def session(self, con) -> dict:
        row = con.execute("SELECT value FROM fs_meta WHERE key = 'session'").fetchone()
        return json.loads(row[0])

    def save_session(self, con, session: dict) -> None:
        con.execute(
            "INSERT INTO fs_meta(key, value) VALUES ('session', ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (json.dumps(session, ensure_ascii=False),),
        )

    def _bump_host_state_revision(self, con) -> None:
        """Best-effort bump of host app_state.state_revision, preserving all host columns."""
        try:
            now_ns = time.time_ns()
            cols = {str(row[1]) for row in con.execute("PRAGMA table_info(app_state)")}
            if not cols:
                con.execute(HOST_APP_STATE_DDL)
                cols = set(HOST_APP_STATE_COLS)
            if "state_revision" not in cols:
                return
            where = " WHERE id = 1" if "id" in cols else ""
            if "updated_at_ns" in cols:
                cur = con.execute(
                    f"UPDATE app_state SET state_revision = state_revision + 1, updated_at_ns = ?{where}",
                    (now_ns,),
                )
            else:
                cur = con.execute(f"UPDATE app_state SET state_revision = state_revision + 1{where}")
            if cur.rowcount == 0 and "id" in cols:
                if HOST_APP_STATE_COLS.issubset(cols):
                    con.execute(
                        "INSERT OR IGNORE INTO app_state ("
                        "id, state_json, state_revision, updated_at_ns, "
                        "last_actor_kind, last_actor_id, last_actor_label, last_tool"
                        ") VALUES (1, '{}', 1, ?, 'system', 'host', 'Host', '')",
                        (now_ns,),
                    )
                elif {"state_json", "updated_at_ns"}.issubset(cols):
                    con.execute(
                        "INSERT OR IGNORE INTO app_state (id, state_json, state_revision, updated_at_ns) "
                        "VALUES (1, '{}', 1, ?)",
                        (now_ns,),
                    )
                else:
                    return
                if "updated_at_ns" in cols:
                    con.execute(
                        "UPDATE app_state SET state_revision = state_revision + 1, updated_at_ns = ? WHERE id = 1",
                        (now_ns,),
                    )
                else:
                    con.execute("UPDATE app_state SET state_revision = state_revision + 1 WHERE id = 1")
        except (sqlite3.Error, OSError, ValueError, RuntimeError):
            pass

    def bump_host_state_revision(self) -> None:
        """Best-effort standalone bump of host app_state.state_revision for file-only mutations."""
        try:
            with self.write() as con:
                self._bump_host_state_revision(con)
        except (sqlite3.Error, OSError, ValueError, RuntimeError):
            pass

    def log(self, con, actor: str, tool: str, summary: str, flow_id: str = "") -> None:
        """Record activity and bump the session and host revisions so the Canvas notices."""
        con.execute(
            "INSERT INTO fs_activity(at, actor, tool, summary, flow_id) VALUES (?,?,?,?,?)",
            (now_ms(), actor, tool, summary[:200], flow_id),
        )
        con.execute(
            "DELETE FROM fs_activity WHERE seq NOT IN"
            " (SELECT seq FROM fs_activity ORDER BY seq DESC LIMIT ?)",
            (MAX_ACTIVITY,),
        )
        session = self.session(con)
        session["revision"] += 1
        session["actor"] = actor
        self.save_session(con, session)
        self._bump_host_state_revision(con)

    def activity(self, con, limit: int = 30) -> list[dict]:
        rows = con.execute(
            "SELECT at, actor, tool, summary, flow_id FROM fs_activity ORDER BY seq DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]
