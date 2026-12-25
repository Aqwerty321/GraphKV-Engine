"""graphkv_core.traces: moved verbatim from mcp-server/server.py (no behaviour change)."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from .constants import COMPILER_DIAGNOSTIC_RE, INTENT_STOPWORDS, INTENT_WORD_RE, PYTEST_FAILURE_RE, STACK_FRAME_RE
from .proof import attach_candidate_proof
from .source import read_bounded_text, source_file_allowed
from .symbols import intent_line_window, symbol_range_near_line


def stack_trace_targets(root: Path, text: str, max_results: int) -> list[dict[str, Any]]:
    targets: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for match in STACK_FRAME_RE.finditer(text):
        raw_path = match.group("path")
        line_number = int(match.group("line"))
        requested = Path(raw_path)
        candidate = requested.resolve() if requested.is_absolute() else (root / requested).resolve()
        try:
            relative = candidate.relative_to(root).as_posix()
        except ValueError:
            continue
        if (relative, line_number) in seen or not candidate.is_file() or not source_file_allowed(candidate, root):
            continue
        source_text = read_bounded_text(candidate)
        if source_text is None:
            continue
        lines = source_text.splitlines()
        if line_number < 1 or line_number > max(1, len(lines)):
            continue
        symbol, edit_start_line, edit_end_line, range_kind = symbol_range_near_line(lines, line_number)
        seen.add((relative, line_number))
        targets.append(
            attach_candidate_proof(
                {
                    "path": relative,
                    "line": line_number,
                    "symbol": symbol,
                    "edit_range": {
                        "start_line": edit_start_line,
                        "end_line": edit_end_line,
                        "kind": range_kind,
                    },
                    "score": 100.0,
                    "confidence": "trace",
                    "reasons": ["execution_trace_graft"],
                    "numbered_text": intent_line_window(lines, line_number),
                },
                lines,
            )
        )
        if len(targets) >= max_results:
            break
    return targets


def compact_result_text(result: dict[str, Any], max_chars: int = 6000) -> str:
    chunks: list[str] = []
    for stream_name in ("stderr", "stdout"):
        stream = result.get(stream_name)
        if isinstance(stream, dict):
            text = stream.get("text")
            if isinstance(text, str) and text:
                chunks.append(text)
        elif isinstance(stream, str) and stream:
            chunks.append(stream)
    return "\n".join(chunks)[:max_chars]


def error_excerpt(text: str, max_lines: int = 12) -> str:
    selected: list[str] = []
    for line in text.splitlines():
        lowered = line.lower()
        if any(marker in lowered for marker in ("error", "exception", "failed", "failure", "panic", "traceback")):
            selected.append(line[:240])
        if len(selected) >= max_lines:
            break
    if not selected:
        selected = [line[:240] for line in text.splitlines()[:max_lines]]
    return "\n".join(selected)


def source_file_reference(root: Path, raw_path: str) -> str | None:
    requested = Path(raw_path)
    candidate = requested.resolve() if requested.is_absolute() else (root / requested).resolve()
    try:
        relative = candidate.relative_to(root).as_posix()
    except ValueError:
        return None
    if not candidate.is_file() or not source_file_allowed(candidate, root):
        return None
    return relative


def compiler_diagnostics(root: Path, text: str) -> list[dict[str, Any]]:
    diagnostics: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    for match in COMPILER_DIAGNOSTIC_RE.finditer(text):
        relative = source_file_reference(root, match.group("path"))
        if relative is None:
            continue
        line = int(match.group("line"))
        message = match.group("message").strip()[:300]
        key = (relative, line, message)
        if key in seen:
            continue
        seen.add(key)
        diagnostics.append(
            {
                "path": relative,
                "line": line,
                "column": int(match.group("column")) if match.group("column") else None,
                "severity": match.group("severity").lower(),
                "message": message,
            }
        )
        if len(diagnostics) >= 24:
            break
    return diagnostics


def pytest_failures(root: Path, text: str) -> list[dict[str, Any]]:
    failures: list[dict[str, Any]] = []
    seen: set[tuple[str, str | None]] = set()
    for match in PYTEST_FAILURE_RE.finditer(text):
        relative = source_file_reference(root, match.group("path"))
        if relative is None:
            continue
        symbol = match.group("symbol")
        key = (relative, symbol)
        if key in seen:
            continue
        seen.add(key)
        failures.append({"path": relative, "symbol": symbol, "kind": "pytest_failure"})
        if len(failures) >= 24:
            break
    return failures


def mentioned_source_files(root: Path, text: str) -> list[str]:
    seen: set[str] = set()
    files: list[str] = []
    for match in re.finditer(r"[A-Za-z0-9_.\-/]+\.(?:c|cc|cpp|cs|go|h|hpp|java|js|jsx|kt|lua|php|py|rb|rs|sh|swift|ts|tsx|vue)", text):
        relative = source_file_reference(root, match.group(0))
        if relative is None or relative in seen:
            continue
        seen.add(relative)
        files.append(relative)
        if len(files) >= 40:
            break
    return files


def symbol_mentions(text: str, trace_targets: list[dict[str, Any]], diagnostics: list[dict[str, Any]]) -> list[str]:
    symbols: list[str] = []
    seen: set[str] = set()
    for target in trace_targets:
        symbol = target.get("symbol")
        if isinstance(symbol, str) and symbol and symbol not in seen:
            seen.add(symbol)
            symbols.append(symbol)
    for pattern in (
        r"\b([A-Z][A-Za-z0-9_]+(?:\.[A-Za-z_][A-Za-z0-9_]*)+)\b",
        r"\b([A-Za-z_][A-Za-z0-9_]*(?:::|\.)(?:[A-Za-z_][A-Za-z0-9_]*))\b",
        r"\b(?:undefined reference to|NameError: name|AttributeError:).*?['`\"]([A-Za-z_][A-Za-z0-9_:]*)['`\"]",
    ):
        for match in re.finditer(pattern, text):
            symbol = match.group(1)
            if symbol in seen or len(symbol) < 3:
                continue
            seen.add(symbol)
            symbols.append(symbol[:160])
            if len(symbols) >= 32:
                return symbols
    for diagnostic in diagnostics:
        for token in INTENT_WORD_RE.findall(str(diagnostic.get("message") or "")):
            if token in seen or len(token) < 4 or token.lower() in INTENT_STOPWORDS:
                continue
            seen.add(token)
            symbols.append(token[:160])
            if len(symbols) >= 32:
                return symbols
    return symbols
