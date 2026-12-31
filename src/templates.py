"""Built-in flow templates and the first-run starter flow."""
from __future__ import annotations

SEED_FLOW_ID = "flow-release-qa"
COLUMN_W = 260
ROW_H = 132


def _step(step_id, kind, name, column, row, *, retries=1, timeout_s=600, **config):
    return {
        "id": step_id, "type": kind, "name": name, "config": config,
        "retry_count": retries, "timeout_s": timeout_s,
        "x": 48 + column * COLUMN_W, "y": int(64 + row * ROW_H),
    }


def _edge(source, target, condition=""):
    return {"from_step": source, "to_step": target, "condition": condition}


def _flow(name, description, steps, edges):
    return {
        "name": name, "description": description, "default_timeout_s": 600,
        "default_retries": 1, "steps": steps, "edges": edges,
    }


def seed_flow() -> dict:
    """Six linked steps across four parallel waves."""
    return _flow(
        "Release QA & Publish Pipeline",
        "Build, verify in parallel, hold at a release gate, then publish and announce.",
        [
            _step("build", "rocko_app_tool", "Build release candidate", 0, 0.5,
                  app_id="rocko-code-ide", tool_name="command_run",
                  arguments_json='{"preset":"python_check"}', estimate_s=90),
            _step("unit-tests", "rocko_app_tool", "Run test suite", 1, 0,
                  app_id="rocko-code-ide", tool_name="command_run",
                  arguments_json='{"preset":"pytest"}', inputs=["build"], estimate_s=180, retries=2),
            _step("diagnostics", "rocko_app_tool", "Static diagnostics", 1, 1,
                  app_id="rocko-code-ide", tool_name="diagnostics_check",
                  inputs=["build"], estimate_s=45),
            _step("release-gate", "gate", "Release approval gate", 2, 0.5, retries=0, timeout_s=3600,
                  approver="release-owner",
                  criteria="Tests pass and diagnostics report zero errors.",
                  inputs=["unit-tests", "diagnostics"], estimate_s=120),
            _step("publish", "transform", "Assemble publish bundle", 3, 0,
                  expression="bundle = {{steps.build.output}} + release notes", estimate_s=30),
            _step("announce", "notify", "Announce the release", 3, 1,
                  channel="team", message="Release approved: {{steps.release-gate.output}}",
                  estimate_s=5),
        ],
        [
            _edge("build", "unit-tests"), _edge("build", "diagnostics"),
            _edge("unit-tests", "release-gate"), _edge("diagnostics", "release-gate"),
            _edge("release-gate", "publish"), _edge("release-gate", "announce"),
        ],
    )


def _ci_release():
    return _flow(
        "CI Release Pipeline",
        "Lint and test, branch on the version bump, gate, then tag and notify.",
        [
            _step("checkout", "transform", "Collect change set", 0, 0.5,
                  expression="changes since last tag", estimate_s=10),
            _step("lint", "rocko_app_tool", "Lint and diagnostics", 1, 0,
                  app_id="rocko-code-ide", tool_name="diagnostics_check", estimate_s=40),
            _step("test", "rocko_app_tool", "Unit tests", 1, 1, retries=2,
                  app_id="rocko-code-ide", tool_name="command_run",
                  arguments_json='{"preset":"pytest"}', estimate_s=200),
            _step("bump", "branch", "Which version bump?", 2, 0.5,
                  expression="any breaking change in {{steps.checkout.output}}",
                  default_branch="minor", estimate_s=3),
            _step("notes-major", "transform", "Write migration notes", 3, 0,
                  expression="migration guide", estimate_s=60),
            _step("notes-minor", "transform", "Write changelog", 3, 1,
                  expression="changelog entry", estimate_s=20),
            _step("approve", "gate", "Maintainer sign-off", 4, 0.5, retries=0, timeout_s=3600,
                  approver="maintainer", criteria="Notes match the change set.", estimate_s=300),
            _step("announce", "notify", "Announce tag", 5, 0.5,
                  channel="releases", message="Tag ready.", estimate_s=5),
        ],
        [
            _edge("checkout", "lint"), _edge("checkout", "test"),
            _edge("lint", "bump"), _edge("test", "bump"),
            _edge("bump", "notes-major", "major"), _edge("bump", "notes-minor", "minor"),
            _edge("notes-major", "approve"), _edge("notes-minor", "approve"),
            _edge("approve", "announce"),
        ],
    )


def _media():
    return _flow(
        "Media Production Pipeline",
        "Script, produce voice and visuals side by side, assemble, review, deliver.",
        [
            _step("script", "transform", "Draft script", 0, 0.5,
                  expression="outline to shooting script", estimate_s=120),
            _step("assets", "parallel_group", "Asset fan-out", 1, 0.5, estimate_s=1),
            _step("voice", "transform", "Voice-over take", 2, 0,
                  expression="narration from {{steps.script.output}}", estimate_s=240),
            _step("visuals", "transform", "Visual plates", 2, 1,
                  expression="storyboard frames", estimate_s=420, timeout_s=900),
            _step("assemble", "transform", "Assemble cut", 3, 0.5,
                  expression="timeline of voice and visuals", inputs=["voice", "visuals"],
                  estimate_s=180),
            _step("review", "gate", "Editorial review", 4, 0.5, retries=0, timeout_s=3600,
                  approver="editor", criteria="Audio is clear and visuals match the script.",
                  estimate_s=300),
            _step("deliver", "notify", "Deliver master", 5, 0.5,
                  channel="production", message="Master ready for delivery.", estimate_s=5),
        ],
        [
            _edge("script", "assets"), _edge("assets", "voice"), _edge("assets", "visuals"),
            _edge("voice", "assemble"), _edge("visuals", "assemble"),
            _edge("assemble", "review"), _edge("review", "deliver"),
        ],
    )


def _research():
    return _flow(
        "Research Digest",
        "Gather three source streams in parallel, synthesize, fact-check, publish.",
        [
            _step("question", "transform", "Frame the question", 0, 1,
                  expression="research question and scope", estimate_s=30),
            _step("papers", "transform", "Scan papers", 1, 0, expression="paper notes", estimate_s=200),
            _step("repos", "transform", "Scan repositories", 1, 1, expression="repo notes", estimate_s=150),
            _step("news", "transform", "Scan announcements", 1, 2, expression="news notes", estimate_s=90),
            _step("synthesis", "transform", "Synthesize findings", 2, 1,
                  expression="merge notes", inputs=["papers", "repos", "news"], estimate_s=180),
            _step("fact-check", "gate", "Fact check", 3, 1, approver="reviewer",
                  criteria="Every claim cites a source note.", estimate_s=90),
            _step("publish", "notify", "Publish digest", 4, 1,
                  channel="research", message="Digest ready.", estimate_s=5),
        ],
        [
            _edge("question", "papers"), _edge("question", "repos"), _edge("question", "news"),
            _edge("papers", "synthesis"), _edge("repos", "synthesis"), _edge("news", "synthesis"),
            _edge("synthesis", "fact-check"), _edge("fact-check", "publish"),
        ],
    )


def _nightly():
    return _flow(
        "Nightly QA Sweep",
        "Run checks in parallel and page someone only when the sweep is red.",
        [
            _step("snapshot", "transform", "Snapshot main", 0, 0.5,
                  expression="pin the commit under test", estimate_s=8),
            _step("tests", "rocko_app_tool", "Full test run", 1, 0, retries=2,
                  app_id="rocko-code-ide", tool_name="command_run",
                  arguments_json='{"preset":"pytest"}', estimate_s=480, timeout_s=900),
            _step("scan", "rocko_app_tool", "Diagnostics sweep", 1, 1,
                  app_id="rocko-code-ide", tool_name="diagnostics_check", estimate_s=75),
            _step("verdict", "branch", "Sweep green?", 2, 0.5,
                  expression="{{steps.tests.output}} and {{steps.scan.output}} are clean",
                  default_branch="green", estimate_s=2),
            _step("log", "transform", "Append to QA log", 3, 0, expression="one-line summary",
                  estimate_s=4),
            _step("page", "notify", "Page on-call", 3, 1, channel="on-call",
                  message="Nightly sweep is red.", estimate_s=3),
        ],
        [
            _edge("snapshot", "tests"), _edge("snapshot", "scan"),
            _edge("tests", "verdict"), _edge("scan", "verdict"),
            _edge("verdict", "log", "green"), _edge("verdict", "page", "red"),
        ],
    )


TEMPLATES = {
    "ci_release_pipeline": _ci_release,
    "media_production_pipeline": _media,
    "research_digest": _research,
    "nightly_qa_sweep": _nightly,
}
