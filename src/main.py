"""Rocko Flow Studio host entrypoint: import, CLI and stdin JSON/JSONL."""
from __future__ import annotations

import argparse
import json
import sys

if __package__:
    from .tools import TOOLS, dispatch_tool, encode, error, worst_case_json_bytes
else:
    from tools import TOOLS, dispatch_tool, encode, error, worst_case_json_bytes

MAX_HOST_RESULT_BYTES = 36_000
MAX_STDIN_BYTES = 4 * 1024 * 1024


def invoke(tool, arguments=None, context=None, *, data_dir=None, default_actor=None):
    if context is None:
        context = {}
    if not isinstance(context, dict):
        return error("request.invalid", "Expected a context object.")
    db_path = context.get("db_path") if data_dir is None else None
    data_dir = data_dir or context.get("data_dir")
    if arguments is None:
        arguments = {}
    actor = default_actor or context.get("actor")
    if actor and isinstance(arguments, dict) and "actor" not in arguments:
        if isinstance(tool, str) and tool in ACTOR_TOOLS:
            arguments = {**arguments, "actor": str(actor)[:64]}
    return dispatch_tool(tool, arguments, data_dir=data_dir, db_path=db_path,
                         read_only=bool(context.get("read_only")))


ACTOR_TOOLS = frozenset({"flow_create", "step_manage", "edge_connect", "dry_run_simulate",
                         "template_apply", "run_record", "session_state"})


def _handle(obj, default_data_dir=None):
    if not isinstance(obj, dict):
        return error("request.invalid", "Expected a JSON object.")
    request_id = obj.get("request_id")
    if request_id is not None and (not isinstance(request_id, str) or len(request_id) > 128):
        return error("request.invalid", "request_id must be a short string.")
    result = invoke(obj.get("tool"), obj.get("arguments", {}),
                    data_dir=default_data_dir or obj.get("data_dir"))
    return result if request_id is None else {"request_id": request_id, "result": result}


def _emit(payload) -> None:
    if worst_case_json_bytes(payload) > MAX_HOST_RESULT_BYTES:
        payload = error("response.large", "Response exceeds the bridge limit.")
    raw = encode(payload)
    sys.stdout.buffer.write(raw + b"\n")
    sys.stdout.flush()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Rocko Flow Studio tools")
    parser.add_argument("--data-dir")
    parser.add_argument("--tool")
    parser.add_argument("--arguments", default="{}")
    parser.add_argument("--list-tools", action="store_true")
    options = parser.parse_args(argv)
    if options.list_tools:
        _emit({"ok": True, "tools": sorted(TOOLS)})
        return 0
    if options.tool:
        try:
            arguments = json.loads(options.arguments)
        except (ValueError, RecursionError):
            _emit(error("request.invalid_json", "--arguments is not valid JSON."))
            return 0
        _emit(_handle({"tool": options.tool, "arguments": arguments}, options.data_dir))
        return 0
    raw = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
    if len(raw) > MAX_STDIN_BYTES:
        _emit(error("request.too_large", "Input exceeds 4 MiB."))
        return 0
    if not raw.strip():
        _emit(error("request.empty", "No JSON received."))
        return 0
    try:
        requests = [json.loads(raw)]
    except (ValueError, RecursionError):
        requests = []
        for line in raw.splitlines():
            if line.strip():
                try:
                    requests.append(json.loads(line))
                except (ValueError, RecursionError):
                    requests.append(None)
    for request in requests:
        if request is None:
            _emit(error("request.invalid_json", "Invalid JSON line."))
        else:
            _emit(_handle(request, options.data_dir))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
