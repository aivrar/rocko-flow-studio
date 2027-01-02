# Changelog

All notable changes to Rocko Flow Studio are documented in this file.

## v0.1.2

- **Host Live Sync:** Ensure all mutating tools (`flow_create`, `template_apply`, `step_manage`, `edge_connect`, `dry_run_simulate`, `run_record`, and `export_mermaid` when writing a file) bump `app_state.state_revision` in the host `app.sqlite3` without altering existing host columns or journal mode, creating the 8-column host-compatible `app_state` table when absent. Read-only tools and UI-only `session_state` updates never bump `app_state.state_revision`.
- **Coalesced UI Auto-Sync:** Replaced time-window event skipping in `ui/app.js` with a coalesced `pendingSync` queue flushed on completion, pointer release/cancel, focus/blur, visibility change, focusout, and dialog close. Live sync checks `document.hasFocus()` and defers only for active text-entry inputs, textareas, and `contentEditable` elements (not `<select>`, checkboxes, or sliders). Dirty step drafts are always cleared when switching or deleting a step.
- **Worst-Case 40 KiB Stdout Budget:** `fit()`, `compile_workflow()`, and `_emit()` now measure worst-case byte length across both `ensure_ascii=True` and `ensure_ascii=False` JSON serialization (`<= 35,000` bytes in `fit()`, `<= 36,000` bytes in `_emit()`). Added ANSI/control-character sanitization for error text.
- **Storage & Path Hardening:** Added guarded `evict_page_cache()` (`POSIX_FADV_DONTNEED`, symlink-safe, `fsync` before eviction on write) and stale `.tmp` cleanup (`> 24h`) for Mermaid exports. Extended off-`C:` path rejection to cover `/cygdrive/c` and Windows device prefixes (`\\?\C:\`), plus `os.lstat()` symlink checks.
- **Tests & CI:** Added `tests/ui.test.mjs` and `tests/test_hardening.py`; wired `ruff check --select E4,E7,E9,F src tests` and `node --test tests/ui.test.mjs` into CI.

## v0.1.1

- Confined Mermaid exports strictly to `data/exports`.
- Fixed stale revision queueing in `mutate()`, UX defaults, responsive rail breakpoint, and host `state_revision` sync.

## v0.1.0

- Initial MIT release of Rocko Flow Studio for Agent Rocko.
