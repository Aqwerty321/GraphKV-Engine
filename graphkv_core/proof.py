"""graphkv_core.proof: moved verbatim from mcp-server/server.py (no behaviour change)."""
from __future__ import annotations

import hashlib
import json
from typing import Any


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def source_range_text(lines: list[str], start_line: int, end_line: int) -> str:
    if start_line < 1 or end_line < start_line or not lines:
        return ""
    selected = lines[start_line - 1 : min(end_line, len(lines))]
    return "\n".join(selected)


def attach_candidate_proof(candidate: dict[str, Any], lines: list[str]) -> dict[str, Any]:
    edit_range = candidate.get("edit_range")
    if not isinstance(edit_range, dict):
        return candidate
    start_line = int(edit_range.get("start_line") or candidate.get("line") or 1)
    end_line = int(edit_range.get("end_line") or start_line)
    range_sha256 = sha256_text(source_range_text(lines, start_line, end_line))
    proof_payload = {
        "path": candidate.get("path"),
        "line": candidate.get("line"),
        "symbol": candidate.get("symbol"),
        "edit_range": edit_range,
        "range_sha256": range_sha256,
    }
    candidate["range_sha256"] = range_sha256
    candidate["evidence_id"] = sha256_text(json.dumps(proof_payload, sort_keys=True, separators=(",", ":")))[:24]
    return candidate


def numbered_lines(lines: list[str], first_line: int) -> str:
    return "\n".join(f"{line_number:>6}: {line}" for line_number, line in enumerate(lines, start=first_line))
