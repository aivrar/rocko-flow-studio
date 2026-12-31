# Rocko Flow Studio — Agent Co-Drive Skill (`rocko-flow-studio`)

How Master Rocko, sub-orchestrators, workers and reviewers co-drive Flow Studio alongside a human in the Canvas UI.

## Core rule: drive through typed tools, never UI clicks

The Canvas and every agent share one SQLite store (`data/app.sqlite3`). Pass an informative `actor` (`"master-rocko"`, `"backend-worker"`, `"reviewer"`) on mutating calls so the human can see who did what.

**Flow Studio never executes a step.** `dry_run_simulate` is a model of the schedule with mock outputs. A passing dry run is not evidence that any build, test, approval or notification happened.

## Two different revisions

| Revision | Returned by | Guards | Changes when |
| --- | --- | --- | --- |
| **Flow** `revision` | `flow_get`, `flow_list`, `flow_validate` | `step_manage`, `edge_connect`, `dry_run_simulate`, `run_record` | that flow's steps or edges change |
| **Session** `revision` | `session_state` | `session_state` (`update`, `clear_activity`) | any logged mutation or session update |

Never pass one where the other is expected.

## Tool side-effect matrix

| Tool | Changes flows | Writes runs | Logs activity / bumps session | Bumps flow revision | Writes files |
| --- | --- | --- | --- | --- | --- |
| `flow_list` | No | No | No | No | No |
| `flow_get` | No | No | No | No | No |
| `flow_validate` | No | No | No | No | No |
| `run_list` | No | No | No | No | No |
| `rocko_workflow_export` | No | No | No | No | No |
| `preflight` | No | No | No | No | No |
| `session_state` `get` | No | No | No | No | No |
| `session_state` `update` / `clear_activity` | No | No | Session bumps (`clear_activity` empties the log) | No | No |
| `flow_create` | Adds a flow, makes it active | No | Yes | New flow at 1 | No |
| `template_apply` | Adds a flow, makes it active | No | Yes | New flow at 1 | No |
| `step_manage` | Yes (`delete` also drops the step's edges) | No | Yes | **Yes** | No |
| `edge_connect` | Yes | No | Yes | **Yes** | No |
| `dry_run_simulate` | No | Adds a `simulated` receipt | Yes | No | No |
| `run_record` | No | Adds a receipt | Yes | No | No |
| `export_mermaid` | No | No | No | No | Only with `write_file: true` |

The very first call on a fresh install also creates the database and seeds "Release QA & Publish Pipeline" (`flow-release-qa`).

## Recommended co-drive workflow

1. **Orient.** `session_state` (`get`) shows what the human is looking at (`active_flow_id`, `selected_step_id`). `flow_list` shows everything else.
2. **Read before editing.** `flow_get` and keep `revision`. If `truncated` is true, page with `step_offset` / `edge_offset` until you hold `step_total` steps and `edge_total` edges.
3. **Start from a template** when one fits: `ci_release_pipeline`, `media_production_pipeline`, `research_digest`, `nightly_qa_sweep`.
4. **Edit one change at a time**, passing `expected_revision` and using the `revision` each call returns for the next one.
   - `step_manage` `add` needs `type` and `name`. Config keys merge; send `""`, `[]` or `0` to remove a key.
   - `edge_connect`: `from_step` runs before `to_step`. Cycles are refused. Do not use `allow_cycle` unless you are deliberately showing a broken graph.
   - Branch paths are edges with a `condition`; give the branch at least two and set `default_branch`.
   - Reference upstream output with `inputs: ["build"]` or `{{steps.build.output}}`. Both are checked.
5. **Validate.** `flow_validate` until `error_count` is 0; read the warnings.
6. **Dry run.** Try the happy path, then `fail_steps` on a critical step and each `branch_choices` value to see what gets blocked or skipped.
7. **Compile.** `rocko_workflow_export` with real `owner_capsule_id`, `worker_capsule_id`, `reviewer_capsule_id`. Submit `spec` to `create_workflow` only when `ready_to_submit` is true and you have read `warnings`. Preview with `orchestrators.read action=workload_context` first; adjust `max_output_tokens`, `routing_phase` and policy for your models.
8. **Record reality.** After real execution, `run_record` with `mode: "real"`, per-step `status` and `duration_ms`.

## Handling `apps.revision_conflict`

Someone else (often the human) changed it first. The host forwards only the error code and message, so take the current number from the message or re-read:

1. `flow_get` again.
2. Check whether your change still makes sense against what is there now.
3. Reapply with the new `expected_revision`. Retry once; if it conflicts again, report to your orchestrator. Never drop `expected_revision` to force a write.

## Role guidance

- **Orchestrators:** own flow structure. Create or template the flow, assign step groups to workers, then compile once validation is clean. Each parallel editor changes the same flow revision, so prefer one editor at a time.
- **Workers:** edit only assigned steps, always with `expected_revision`; finish with `flow_validate`. Record execution with `run_record` only for work you actually observed.
- **Reviewers:** use only `flow_list`, `flow_get`, `flow_validate`, `run_list`, `rocko_workflow_export`, `preflight` and `session_state` (`get`). None of them changes anything. `dry_run_simulate` adds a run receipt, so ask before using it in a review.

## What the compiler does and does not do

- One `worker` workload per step, `depends_on` mirroring the edges; `parallel_group` steps are collapsed.
- One final reviewer (default) or one per step (`review_mode: "per_step"`, at most 32 executable steps), each depending directly on its workers.
- `gate` compiles to a verification task. It does not collect human approval.
- `notify` compiles to drafting a message. Nothing is sent.
- Branch conditions become prompt instructions; the host still schedules every path.
- Shortened prompts produce a warning and clear `ready_to_submit`. Split the flow before submitting. Use distinct worker and reviewer capsules.

## Limits

40 steps and 80 edges per flow, 100 flows, 200 runs per flow, 100 activity entries (30 returned). There is no flow-delete tool.

## Exporting files

`export_mermaid` writes to `<data_dir>/exports/`, or to an existing `workspace_dir` you name. `file_path` is relative and ends in `.mmd` or `.md`. C:, network shares, `..`, `.git` and symlinks or junctions are refused. When the preview exceeds the response limit, `truncated` is true and `mermaid` is empty. Save the full diagram with `write_file: true`. Existing files need `overwrite: true`. If the app itself is installed on C:, pass a `workspace_dir` on another drive.

## Distilled engineering lessons

- **Context:** tool failures pass through the host. **Root cause:** an inner `ok: false` becomes an exception carrying only code and message. **Rule:** put anything the caller needs (such as the current revision) in the message.
- **Context:** compiling to `create_workflow`. **Root cause:** every worker needs a reviewer that depends on it directly, and workloads need a registered `routing_phase`. **Rule:** validate compiled specs against the host schema, not against a guess.
- **Context:** the app shares `app.sqlite3` with host tables. **Rule:** prefix app tables (`fs_`) and test with host tables already present.
- **Context:** Canvas iframe gestures. **Root cause:** a background redraw between pointer-down and pointer-up swallows the click. **Rule:** defer redraws while a pointer gesture is active.
- **Context:** sandboxed Canvas. **Rule:** use `<dialog>` and plain buttons; do not rely on form submission or `confirm()`.

- **Context:** host bootstrap. **Root cause:** deriving the folder alone discarded custom SQLite filenames. **Rule:** open the exact host database path.
- **Context:** large schedules. **Root cause:** trimming arbitrary fields dropped entire steps and could shorten identifiers. **Rule:** preserve identifiers and timings, shorten mock text first, and page collections.

After resolving a new non-trivial issue, record it the same way: context, root cause, preventive rule.
