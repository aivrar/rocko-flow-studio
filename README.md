# Rocko Flow Studio

![Rocko Flow Studio](docs/hero.png)

A DAG workflow and runbook studio for [Agent Rocko](https://github.com/aivrar). Draw a pipeline, check that it can actually run, dry-run the schedule, and compile it into an Agent Rocko workflow. You and your agents edit the same flow, with revision checks so neither overwrites the other.

It opens with a working starter flow, "Release QA & Publish Pipeline": six linked steps in four parallel waves.

## Features

| Feature | What you get |
| --- | --- |
| Schematic canvas | Typed step nodes, curved dependency wires, wave lanes, critical path, drag to move or connect |
| Six step types | App tool, transform, branch, gate, parallel group, notify, each with retries and timeout |
| Validation | Kahn topological sort, cycle and unreachable detection, orphan steps, input references, depth and width |
| Dry run | Deterministic wave-by-wave schedule, wall clock vs serial, injected failures, branch choices, saved receipts |
| Workflow compiler | `create_workflow` spec with worker and independent reviewer workloads |
| Templates | CI release, media production, research digest, nightly QA sweep |
| Run history | Real and simulated receipts with pass rate and durations |
| Mermaid export | Copy, or save a `.mmd` / `.md` file (never to C:) |
| Co-drive | 14 typed tools, shared selection and activity log, optimistic concurrency |

**Keyboard:** `Ctrl+K` commands, `R` dry run, `C` connect, `1`–`6` add a step, arrows move the focused step, `Delete` removes it, `Esc` cancels.

Flow Studio plans and compiles. It does not execute steps, collect approvals or send notifications.

## Zero-bloat Tier 2

Pure Python standard library backend, plain HTML, CSS and ES modules for the UI. No pip or npm packages, no CDN, no downloads, no network permission. State lives in one private SQLite file under `data/`.

```
src/main.py        host entrypoint (import, CLI, stdin JSON/JSONL)
src/tools.py       the 14 tools and the output size limit
src/engine.py      graph validation and simulation
src/compiler.py    workflow spec and Mermaid output
src/storage.py     SQLite persistence
src/validation.py  argument checks and export path safety
src/templates.py   starter flow and templates
ui/                Canvas interface (strict CSP, no inline code)
docs/SKILL.md      how agents co-drive the app
```

Permissions: `data.read`, `data.write`, `workspace.write` (used only by Mermaid file export).

## Install

In Agent Rocko, open **Apps**, choose to install from a local folder or this repository's GitHub URL, and open **Rocko Flow Studio** in Canvas.

Opened directly in a browser (served over HTTP), the UI shows a read-only sample.

## Run and test locally

Requires Python 3.13 or newer; tests need `pytest`.

```bash
python src/main.py --list-tools
python src/main.py --data-dir ./data --tool flow_validate --arguments '{"flow_id":"flow-release-qa"}'
echo '{"tool":"preflight","data_dir":"./data"}' | python src/main.py
python -m pytest -q
```

On Windows, keep the checkout off C: if you want the file-export tests to run; exports to C: are refused by design.

See [CHANGELOG.md](CHANGELOG.md) for release notes.

## License

MIT. Copyright 2026 aivrar.
