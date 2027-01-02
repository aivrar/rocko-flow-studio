"""Argument validation against the closed schemas in rocko-app.json, plus safe paths."""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat

if __package__:
    from .storage import AppError
else:
    from storage import AppError

APP_DIR = Path(__file__).resolve().parent.parent
_BAD_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]")
_BLOCKED_PARTS = {".git", ".rocko", ".venv", ".ssh", "node_modules", "system volume information",
                  "$recycle.bin", "windows"}


def _fail(message: str):
    raise AppError("request.invalid_arguments", message)


def validate(schema, value, path="arguments"):
    """Same semantics as the host validator, so every transport behaves alike."""
    kind = schema["type"]
    if kind == "object":
        if not isinstance(value, dict):
            _fail(f"{path} must be an object")
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            extra = sorted(str(k) for k in set(value) - set(props))
            if extra:
                _fail(f"{path} contains unexpected field: {extra[0][:64]}")
        for name in schema.get("required", ()):
            if name not in value:
                _fail(f"{path}.{name} is required")
        return {k: validate(props[k], v, f"{path}.{k}") if k in props else v for k, v in value.items()}
    if kind == "array":
        if not isinstance(value, list):
            _fail(f"{path} must be an array")
        if len(value) > schema.get("maxItems", 256):
            _fail(f"{path} has too many items")
        return [validate(schema["items"], v, f"{path}[{i}]") for i, v in enumerate(value)]
    if kind == "string":
        if not isinstance(value, str):
            _fail(f"{path} must be a string")
        if len(value) > schema.get("maxLength", 16384):
            _fail(f"{path} exceeds maxLength {schema.get('maxLength', 16384)}")
        if _BAD_TEXT.search(value):
            _fail(f"{path} contains control characters")
    elif kind == "boolean":
        if not isinstance(value, bool):
            _fail(f"{path} must be a boolean")
    elif kind == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            _fail(f"{path} must be an integer")
    if "enum" in schema and value not in schema["enum"]:
        _fail(f"{path} must be one of {', '.join(map(str, schema['enum']))}")
    if "minimum" in schema and value < schema["minimum"]:
        _fail(f"{path} must be >= {schema['minimum']}")
    if "maximum" in schema and value > schema["maximum"]:
        _fail(f"{path} must be <= {schema['maximum']}")
    return value


def _deny(message: str):
    raise AppError("path.denied", message)


def _is_drive_c(text: str) -> bool:
    lowered = text.replace("\\", "/").lower()
    while lowered.startswith(("//?/", "//./")):
        lowered = lowered[4:]
    if lowered.startswith("unc/"):
        return True
    return (
        lowered.startswith(("c:", "//", "/mnt/c/", "/cygdrive/c/"))
        or lowered in ("/mnt/c", "/cygdrive/c")
    )


def resolve_export_path(data_dir: Path, file_path: str, workspace_dir: str = "") -> Path:
    """Confine every export strictly under <data_dir>/exports (never C: or external paths)."""
    if workspace_dir:
        _deny("External workspace_dir exports are not allowed; exports are confined to data/exports.")
    if not file_path or _is_drive_c(file_path):
        _deny("Exports to C:, network shares or an empty path are blocked.")
    parts = file_path.replace("\\", "/").split("/")
    if file_path.startswith(("/", "\\")) or ":" in file_path or any(p in ("", ".", "..") for p in parts):
        _deny("file_path must be a plain relative path without '..' or drive letters.")
    for part in parts:
        if (os.name == "nt" and os.path.isreserved(part)) or part.lower() in _BLOCKED_PARTS or part.endswith((".", " ")) or re.match(
                r"(?i)^(con|prn|aux|nul|com\d|lpt\d)(\.|$)", part):
            _deny(f"Protected or reserved path segment: {part[:64]}")
    if not file_path.lower().endswith((".mmd", ".md")):
        _deny("Exports must end in .mmd or .md.")

    private = data_dir.resolve()
    base = private / "exports"
    target = base.joinpath(*parts)
    # Check before creating any directory. A linked exports root or leaf can
    # redirect a write even when the resolved file remains inside data_dir.
    for path in (*reversed(target.parents), target):
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            _deny("Export paths cannot contain links or junctions.")
        try:
            if stat.S_ISLNK(os.lstat(path).st_mode):
                _deny("Export paths cannot contain links or junctions.")
        except FileNotFoundError:
            pass
    resolved = target.resolve()
    if _is_drive_c(str(resolved)) or _is_drive_c(str(target)):
        _deny("Exports to C: or network shares are blocked.")
    if any(p.lower() in _BLOCKED_PARTS for p in resolved.parts):
        _deny("Export points inside a protected folder.")
    if APP_DIR in resolved.parents and private not in resolved.parents:
        _deny("Cannot export into this app's source folder.")
    if base.resolve() not in resolved.parents or resolved.suffix.lower() not in (".md", ".mmd"):
        _deny("Invalid export destination.")
    return resolved
