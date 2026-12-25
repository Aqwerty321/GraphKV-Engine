"""graphkv_core.failure_memory: moved verbatim from mcp-server/server.py (no behaviour change)."""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from .constants import FAILURE_MEMORY_DIR, FAILURE_MEMORY_FILE, MAX_EXECUTION_EVIDENCE_TEXT, MAX_FAILURE_MEMORY_HITS, MAX_FAILURE_MEMORY_RECORDS
from .proof import sha256_text
from .symbols import intent_terms
from .traces import compact_result_text, compiler_diagnostics, error_excerpt, mentioned_source_files, pytest_failures, stack_trace_targets, symbol_mentions


def failure_memory_path(root: Path) -> Path:
    return root / FAILURE_MEMORY_DIR / FAILURE_MEMORY_FILE


def execution_failure_signature(command: str, result: dict[str, Any], text: str, targets: list[dict[str, Any]]) -> str:
    payload = {
        "command": command[:300],
        "exit_code": result.get("exit_code"),
        "timed_out": result.get("timed_out"),
        "excerpt": error_excerpt(text, 8),
        "targets": [(target.get("path"), target.get("line"), target.get("symbol")) for target in targets[:8]],
    }
    return sha256_text(json.dumps(payload, sort_keys=True, separators=(",", ":")))[:24]


def execution_log_document(result: dict[str, Any], evidence: dict[str, Any], text: str) -> dict[str, Any]:
    execution_id = str(result.get("execution_id") or "execution")
    heading = f"{result.get('execution_tier', 'tier_unknown')} exit={result.get('exit_code')} command={result.get('command', '')[:120]}"
    body = "\n".join(
        [
            "# GraphKV Execution Session",
            f"execution_id: {execution_id}",
            f"snapshot_id: {result.get('snapshot_id')}",
            f"patch_id: {result.get('patch_id')}",
            f"tier: {result.get('execution_tier')}",
            f"exit_code: {result.get('exit_code')}",
            f"timed_out: {result.get('timed_out')}",
            f"duration_ms: {result.get('duration_ms')}",
            f"failure_signature: {evidence.get('failure_signature')}",
            f"files: {', '.join(evidence.get('files', []))}",
            f"symbols: {', '.join(evidence.get('symbols', []))}",
            "\n## Error Excerpt",
            str(evidence.get("error_excerpt") or ""),
            "\n## Raw Logs",
            text[:MAX_EXECUTION_EVIDENCE_TEXT],
        ]
    )
    return {
        "document_id": execution_id,
        "chunk_id": f"{execution_id}:logs",
        "path": f"execution/{execution_id}.log",
        "heading": heading,
        "language": "log",
        "type": "execution_log",
        "text": body,
    }


def extract_execution_evidence(root: Path, command: str, result: dict[str, Any]) -> dict[str, Any]:
    text = compact_result_text(result, MAX_EXECUTION_EVIDENCE_TEXT)
    trace_targets = compact_evidence_targets(stack_trace_targets(root, text, 12))
    diagnostics = compiler_diagnostics(root, text)
    test_failures = pytest_failures(root, text)
    files = list(
        dict.fromkeys(
            [target["path"] for target in trace_targets if isinstance(target.get("path"), str)]
            + [diagnostic["path"] for diagnostic in diagnostics if isinstance(diagnostic.get("path"), str)]
            + [failure["path"] for failure in test_failures if isinstance(failure.get("path"), str)]
            + mentioned_source_files(root, text)
        )
    )[:40]
    symbols = symbol_mentions(text, trace_targets, diagnostics)
    signature = execution_failure_signature(command, result, text, trace_targets) if not result.get("ok") else None
    evidence: dict[str, Any] = {
        "schema_version": 1,
        "evidence_contract": "execution_derived_retrieval_signal",
        "files": files,
        "symbols": symbols,
        "stack_traces": trace_targets,
        "compiler_diagnostics": diagnostics,
        "test_failures": test_failures,
        "error_excerpt": error_excerpt(text),
        "failure_signature": signature,
        "confidence_delta": 0.25 if result.get("ok") else -0.4,
        "graph_updates": {
            "execution_node": result.get("execution_id"),
            "patch_node": result.get("patch_id"),
            "edges": execution_graph_edges(result, files, symbols, signature),
        },
    }
    evidence["log_document"] = execution_log_document(result, evidence, text)
    return evidence


def execution_graph_edges(result: dict[str, Any], files: list[str], symbols: list[str], signature: str | None) -> list[dict[str, Any]]:
    execution_id = result.get("execution_id")
    edges: list[dict[str, Any]] = []
    if result.get("patch_id"):
        edges.append({"from": result.get("patch_id"), "to": execution_id, "type": "validated_by"})
    for path in files[:12]:
        edges.append({"from": execution_id, "to": path, "type": "implicated_file"})
    for symbol in symbols[:12]:
        edges.append({"from": execution_id, "to": symbol, "type": "implicated_symbol"})
    if signature:
        edges.append({"from": execution_id, "to": signature, "type": "observed_failure_signature"})
    return edges


def compact_evidence_targets(targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    compacted: list[dict[str, Any]] = []
    for target in targets:
        compacted.append(
            {
                "path": target.get("path"),
                "line": target.get("line"),
                "symbol": target.get("symbol"),
                "edit_range": target.get("edit_range"),
                "evidence_id": target.get("evidence_id"),
                "range_sha256": target.get("range_sha256"),
                "confidence": target.get("confidence"),
                "reasons": target.get("reasons", []),
            }
        )
    return compacted


def load_failure_memory(root: Path, max_records: int = MAX_FAILURE_MEMORY_RECORDS) -> list[dict[str, Any]]:
    path = failure_memory_path(root)
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-max_records:]
    except OSError:
        return []
    records: list[dict[str, Any]] = []
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def record_failure_memory(root: Path, command: str, result: dict[str, Any]) -> dict[str, Any] | None:
    if result.get("ok"):
        return None
    text = compact_result_text(result)
    excerpt = error_excerpt(text)
    evidence = result.get("evidence") if isinstance(result.get("evidence"), dict) else {}
    evidence_targets = evidence.get("stack_traces") if isinstance(evidence, dict) else None
    targets = list(evidence_targets or compact_evidence_targets(stack_trace_targets(root, text, 4)))[:8]
    signature_payload = {
        "command": command,
        "exit_code": result.get("exit_code"),
        "timed_out": result.get("timed_out"),
        "excerpt": excerpt,
        "targets": [(target.get("path"), target.get("line")) for target in targets],
    }
    signature = str(evidence.get("failure_signature") or "") if isinstance(evidence, dict) else ""
    if not signature:
        signature = sha256_text(json.dumps(signature_payload, sort_keys=True, separators=(",", ":")))[:24]
    record = {
        "schema_version": 1,
        "kind": "sandbox_failure",
        "signature": signature,
        "observed_at": datetime.now(UTC).isoformat(),
        "execution_id": result.get("execution_id"),
        "snapshot_id": result.get("snapshot_id"),
        "patch_id": result.get("patch_id"),
        "execution_tier": result.get("execution_tier"),
        "command": command[:500],
        "exit_code": result.get("exit_code"),
        "timed_out": result.get("timed_out"),
        "error_excerpt": excerpt,
        "evidence_targets": targets,
        "files": evidence.get("files", []) if isinstance(evidence, dict) else [],
        "symbols": evidence.get("symbols", []) if isinstance(evidence, dict) else [],
    }
    path = failure_memory_path(root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")
    except OSError:
        return None
    return {"recorded": True, "signature": signature, "path": path.relative_to(root).as_posix()}


def match_failure_memory(
    root: Path,
    query: str,
    observed_error: str | None,
    max_hits: int = MAX_FAILURE_MEMORY_HITS,
) -> list[dict[str, Any]]:
    terms = set(intent_terms("\n".join(part for part in (query, observed_error or "") if part)))
    if not terms and not observed_error:
        return []
    hits: list[dict[str, Any]] = []
    for record in reversed(load_failure_memory(root)):
        haystack_parts = [
            str(record.get("command") or ""),
            str(record.get("error_excerpt") or ""),
        ]
        for target in record.get("evidence_targets") or []:
            if isinstance(target, dict):
                haystack_parts.extend(str(target.get(field) or "") for field in ("path", "symbol"))
        haystack = "\n".join(haystack_parts).lower()
        term_hits = sum(1 for term in terms if term in haystack)
        target_bonus = 3 if any(
            isinstance(target, dict) and str(target.get("path") or "").lower() in (observed_error or "").lower()
            for target in record.get("evidence_targets") or []
        ) else 0
        score = term_hits + target_bonus
        if score <= 0:
            continue
        hits.append(
            {
                "signature": record.get("signature"),
                "score": score,
                "observed_at": record.get("observed_at"),
                "command": record.get("command"),
                "exit_code": record.get("exit_code"),
                "timed_out": record.get("timed_out"),
                "error_excerpt": record.get("error_excerpt"),
                "evidence_targets": record.get("evidence_targets") or [],
            }
        )
        if len(hits) >= max_hits:
            break
    hits.sort(key=lambda item: item["score"], reverse=True)
    return hits[:max_hits]


def failure_path_scores(hits: list[dict[str, Any]]) -> dict[str, float]:
    scores: dict[str, float] = {}
    for hit in hits:
        for target in hit.get("evidence_targets") or []:
            if not isinstance(target, dict):
                continue
            path = target.get("path")
            if not isinstance(path, str) or not path:
                continue
            scores[path] = scores.get(path, 0.0) + min(10.0, float(hit.get("score") or 1) * 2.0)
    return scores
