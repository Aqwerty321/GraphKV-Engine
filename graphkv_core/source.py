"""graphkv_core.source: moved verbatim from mcp-server/server.py (no behaviour change)."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from .constants import MAX_LOG_LINES, MAX_SOURCE_FILE_BYTES, MAX_SOURCE_SEARCH_FILES, MAX_SOURCE_SEARCH_RESULTS, MAX_SOURCE_SLICE_LINES, SOURCE_EXTENSIONS, SOURCE_SKIP_DIRS
from .proof import attach_candidate_proof, numbered_lines
from .symbols import symbol_near_line, symbol_range_near_line


def resolve_workspace_path(root: Path, path: str) -> Path:
    requested = Path(path).expanduser()
    candidate = requested.resolve() if requested.is_absolute() else (root / requested).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as error:
        raise ValueError(f"path escapes GraphKV workspace jail: {path}") from error
    return candidate


def truncate_lines(text: str, max_lines: int = MAX_LOG_LINES) -> dict[str, Any]:
    lines = text.splitlines()
    truncated = len(lines) > max_lines
    return {
        "line_count": len(lines),
        "truncated": truncated,
        "text": "\n".join(lines[:max_lines]),
    }


def directory_tree(path: Path, root: Path, depth: int, budget: list[int]) -> dict[str, Any]:
    relative = path.relative_to(root).as_posix() if path != root else "."
    if path.is_file():
        return {"type": "file", "path": relative, "bytes": path.stat().st_size}
    node: dict[str, Any] = {"type": "directory", "path": relative, "children": []}
    if depth <= 0:
        node["truncated"] = True
        return node
    for child in sorted(path.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower())):
        if budget[0] <= 0:
            node["truncated"] = True
            break
        budget[0] -= 1
        if child.name in SOURCE_SKIP_DIRS and child.is_dir():
            node["children"].append({"type": "directory", "path": child.relative_to(root).as_posix(), "truncated": True})
            continue
        node["children"].append(directory_tree(child, root, depth - 1, budget))
    return node


def source_file_allowed(path: Path, root: Path) -> bool:
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False
    if any(part in SOURCE_SKIP_DIRS for part in relative.parts):
        return False
    return path.suffix.lower() in SOURCE_EXTENSIONS


def read_bounded_text(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_SOURCE_FILE_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:4096]:
        return None
    return data.decode("utf-8", errors="replace")


def iter_source_files(target: Path, root: Path, max_files: int) -> tuple[list[Path], bool]:
    files: list[Path] = []
    truncated = False
    if target.is_file():
        if source_file_allowed(target, root):
            files.append(target)
        return files, False
    for current, dirnames, filenames in os.walk(target):
        dirnames[:] = sorted(name for name in dirnames if name not in SOURCE_SKIP_DIRS)
        for filename in sorted(filenames):
            candidate = Path(current) / filename
            if not candidate.is_file() or not source_file_allowed(candidate, root):
                continue
            if len(files) >= max_files:
                truncated = True
                break
            files.append(candidate)
        if truncated:
            break
    return files, truncated


def source_slice_payload(root: Path, target: Path, start_line: int, end_line: int) -> dict[str, Any]:
    if start_line < 1 or end_line < start_line:
        raise ValueError("line range must be 1-indexed and inclusive")
    if end_line - start_line + 1 > MAX_SOURCE_SLICE_LINES:
        end_line = start_line + MAX_SOURCE_SLICE_LINES - 1
    text = read_bounded_text(target)
    if text is None:
        raise ValueError(f"file is not a bounded UTF-8 source file: {target.relative_to(root).as_posix()}")
    lines = text.splitlines()
    line_count = len(lines)
    if line_count == 0:
        return {
            "ok": True,
            "path": target.relative_to(root).as_posix(),
            "start_line": 1,
            "end_line": 0,
            "numbered_text": "",
        }
    if start_line > line_count:
        raise ValueError(f"start_line {start_line} exceeds file length {line_count}")
    actual_end = min(end_line, line_count)
    selected = lines[start_line - 1 : actual_end]
    proof_candidate = attach_candidate_proof(
        {
            "path": target.relative_to(root).as_posix(),
            "line": start_line,
            "symbol": symbol_near_line(lines, start_line),
            "edit_range": {"start_line": start_line, "end_line": actual_end, "kind": "source_slice"},
        },
        lines,
    )
    return {
        "ok": True,
        "path": target.relative_to(root).as_posix(),
        "start_line": start_line,
        "end_line": actual_end,
        "evidence_id": proof_candidate.get("evidence_id"),
        "range_sha256": proof_candidate.get("range_sha256"),
        "numbered_text": numbered_lines(selected, start_line),
    }


def search_source_payload(
    root: Path,
    target: Path,
    query: str,
    case_sensitive: bool,
    context_lines: int,
    max_results: int,
) -> dict[str, Any]:
    query = query.strip()
    if not query:
        raise ValueError("query must not be empty")
    context_lines = max(0, min(context_lines, 5))
    max_results = max(1, min(max_results, MAX_SOURCE_SEARCH_RESULTS))
    files, scan_truncated = iter_source_files(target, root, MAX_SOURCE_SEARCH_FILES)
    needle = query if case_sensitive else query.lower()
    matches: list[dict[str, Any]] = []
    for path in files:
        text = read_bounded_text(path)
        if text is None:
            continue
        lines = text.splitlines()
        for index, line in enumerate(lines):
            haystack = line if case_sensitive else line.lower()
            column = haystack.find(needle)
            if column < 0:
                continue
            snippet_start = max(1, index + 1 - context_lines)
            snippet_end = min(len(lines), index + 1 + context_lines)
            symbol, edit_start_line, edit_end_line, range_kind = symbol_range_near_line(lines, index + 1)
            matches.append(
                attach_candidate_proof(
                    {
                        "path": path.relative_to(root).as_posix(),
                        "line": index + 1,
                        "symbol": symbol,
                        "edit_range": {
                            "start_line": edit_start_line,
                            "end_line": edit_end_line,
                            "kind": range_kind,
                        },
                        "numbered_text": numbered_lines(lines[snippet_start - 1 : snippet_end], snippet_start),
                    },
                    lines,
                )
            )
            if len(matches) >= max_results:
                return {
                    "ok": True,
                    "truncated": True,
                    "matches": matches,
                }
    return {
        "ok": True,
        "truncated": scan_truncated,
        "matches": matches,
    }
