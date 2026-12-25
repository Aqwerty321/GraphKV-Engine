"""graphkv_core.intent: moved verbatim from mcp-server/server.py (no behaviour change)."""
from __future__ import annotations

import json
import math
import re
import shlex
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from .constants import COMPLEXITY_RE, MAX_FAILURE_MEMORY_HITS, MAX_INTENT_ROUTER_FILES, MAX_INTENT_ROUTER_RESULTS, MAX_QUERY_CONTEXT_CANDIDATES, TRACE_FAST_TERMS
from .association import config_dependencies_for_path, likely_test_paths
from .failure_memory import failure_path_scores, match_failure_memory
from .git import git_heat_scores
from .proof import attach_candidate_proof, sha256_text
from .source import iter_source_files, read_bounded_text, resolve_workspace_path
from .symbols import intent_line_window, intent_terms, symbol_name_for_line, symbol_range_near_line
from .traces import stack_trace_targets


def candidate_span_lines(candidate: dict[str, Any]) -> int:
    edit_range = candidate.get("edit_range")
    if not isinstance(edit_range, dict):
        return 1
    start_line = int(edit_range.get("start_line") or candidate.get("line") or 1)
    end_line = int(edit_range.get("end_line") or start_line)
    return max(0, end_line - start_line + 1)


def attach_causal_chain(
    root: Path,
    candidate: dict[str, Any],
    terms: list[str],
    cached_files: list[tuple[Path, str, list[str], dict[str, int]]] | None,
    failure_hits: list[dict[str, Any]],
) -> dict[str, Any]:
    path = str(candidate.get("path") or "")
    symbol = candidate.get("symbol") if isinstance(candidate.get("symbol"), str) else None
    matching_failures = [
        hit.get("signature")
        for hit in failure_hits
        for target in hit.get("evidence_targets") or []
        if isinstance(target, dict) and target.get("path") == path
    ]
    candidate["causal_chain"] = {
        "primary_span": {
            "path": path,
            "line": candidate.get("line"),
            "symbol": symbol,
            "edit_range": candidate.get("edit_range"),
            "evidence_id": candidate.get("evidence_id"),
            "range_sha256": candidate.get("range_sha256"),
        },
        "signals": candidate.get("reasons", []),
        "config_dependencies": config_dependencies_for_path(root, path),
        "likely_tests": likely_test_paths(root, path, symbol, terms, cached_files),
        "failure_memory_signatures": list(dict.fromkeys(signature for signature in matching_failures if signature))[:3],
        "runtime_trace": "execution_trace_graft" in candidate.get("reasons", []),
    }
    return candidate


def confidence_score(targets: list[dict[str, Any]]) -> float:
    if not targets:
        return 0.0
    top = targets[0]
    if top.get("confidence") == "trace":
        return 0.95
    score = float(top.get("score") or 0.0)
    if score >= 40:
        base = 0.9
    elif score >= 24:
        base = 0.78
    elif score >= 10:
        base = 0.58
    else:
        base = 0.34
    if len(targets) > 1:
        runner_up = float(targets[1].get("score") or 0.0)
        if runner_up and score and runner_up / score >= 0.85:
            base -= 0.12
    return round(max(0.0, min(0.99, base)), 2)


def risk_level(query: str, targets: list[dict[str, Any]], confidence: float) -> str:
    broad_markers = {"architecture", "refactor", "rename", "security", "concurrency", "auth", "database", "storage"}
    terms = set(intent_terms(query))
    if not targets or confidence < 0.45 or broad_markers.intersection(terms):
        return "high"
    if confidence < 0.7 or candidate_span_lines(targets[0]) > 80:
        return "medium"
    return "low"


def validation_strategy_for_targets(targets: list[dict[str, Any]]) -> dict[str, Any]:
    commands: list[str] = []
    test_paths: list[str] = []
    for target in targets[:3]:
        path = str(target.get("path") or "")
        if not path:
            continue
        causal_chain = target.get("causal_chain") if isinstance(target.get("causal_chain"), dict) else {}
        for test_path in causal_chain.get("likely_tests", []) if isinstance(causal_chain, dict) else []:
            if test_path not in test_paths:
                test_paths.append(test_path)
        suffix = Path(path).suffix.lower()
        if suffix == ".py":
            commands.append(f"python3 -m py_compile {shlex.quote(path)}")
        elif suffix in {".ts", ".tsx", ".js", ".jsx"}:
            commands.append("npm test -- --runInBand")
        elif suffix in {".c", ".cc", ".cpp", ".h", ".hpp"}:
            commands.append("cmake --build build")
        elif suffix == ".rs":
            commands.append("cargo test")
    for test_path in test_paths[:2]:
        if test_path.endswith(".py"):
            commands.insert(0, f"python3 -m pytest {shlex.quote(test_path)}")
    deduped_commands = list(dict.fromkeys(commands))[:4]
    return {
        "primary": "validate the edited span and its nearest tests, then inspect git diff",
        "suggested_commands": deduped_commands,
        "fallback": "run the smallest build/test command that covers the top causal dependency",
    }


def likely_subsystem_from_targets(targets: list[dict[str, Any]]) -> str | None:
    if not targets:
        return None
    path = str(targets[0].get("path") or "")
    if not path:
        return None
    parts = Path(path).parts
    if len(parts) <= 1:
        return "."
    return parts[0]


def structured_task_payload(query: str, observed_error: str | None, targets: list[dict[str, Any]]) -> dict[str, Any]:
    confidence = confidence_score(targets)
    risk = risk_level(query, targets, confidence)
    probable_files = [
        {
            "path": target.get("path"),
            "symbol": target.get("symbol"),
            "edit_range": target.get("edit_range"),
            "confidence": target.get("confidence"),
            "evidence_id": target.get("evidence_id"),
        }
        for target in targets[:5]
    ]
    return {
        "objective": " ".join(query.strip().split())[:240],
        "likely_subsystem": likely_subsystem_from_targets(targets),
        "probable_files": probable_files,
        "confidence": confidence,
        "risk_level": risk,
        "runtime_signal_present": bool(observed_error and observed_error.strip()) or any(
            "execution_trace_graft" in target.get("reasons", []) for target in targets
        ),
        "validation_strategy": validation_strategy_for_targets(targets),
        "rollback_strategy": "use inspect_git_state(diff, target_file) and restore the exact edit_source_code proof range if validation fails",
    }


def edit_beam_payload(targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    beam: list[dict[str, Any]] = []
    for index, target in enumerate(targets[:4], start=1):
        beam.append(
            {
                "hypothesis_id": f"H{index}",
                "path": target.get("path"),
                "symbol": target.get("symbol"),
                "edit_range": target.get("edit_range"),
                "evidence_id": target.get("evidence_id"),
                "range_sha256": target.get("range_sha256"),
                "score": target.get("score"),
                "confidence": target.get("confidence"),
                "why": target.get("reasons", []),
                "span_lines": candidate_span_lines(target),
            }
        )
    return beam


def adversarial_review_payload(targets: list[dict[str, Any]], task: dict[str, Any]) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    if not targets:
        findings.append({"severity": "block", "issue": "no ranked edit target", "action": "narrow intent or provide runtime evidence"})
    else:
        top = targets[0]
        if candidate_span_lines(top) > 80:
            findings.append({"severity": "warn", "issue": "top edit span is broad", "action": "search_source for a narrower anchor before editing"})
        if task.get("confidence", 0.0) < 0.65:
            findings.append({"severity": "warn", "issue": "low target confidence", "action": "prefer execution-guided evidence or a more specific source search"})
        if len(targets) > 1:
            top_score = float(top.get("score") or 0.0)
            second_score = float(targets[1].get("score") or 0.0)
            if top_score and second_score / top_score >= 0.85:
                findings.append(
                    {
                        "severity": "warn",
                        "issue": "close competing edit target",
                        "challenger": {
                            "path": targets[1].get("path"),
                            "symbol": targets[1].get("symbol"),
                            "edit_range": targets[1].get("edit_range"),
                            "evidence_id": targets[1].get("evidence_id"),
                        },
                        "action": "compare the challenger evidence before committing a broad change",
                    }
                )
        validation = task.get("validation_strategy") if isinstance(task.get("validation_strategy"), dict) else {}
        if not validation.get("suggested_commands"):
            findings.append({"severity": "warn", "issue": "no deterministic validation command inferred", "action": "choose the smallest local build/test command after editing"})
    verdict = "block" if any(finding.get("severity") == "block" for finding in findings) else "proceed_with_caution" if findings else "proceed"
    return {"verdict": verdict, "findings": findings}


def rank_response_payload(
    root: Path,
    query: str,
    observed_error: str | None,
    terms: list[str],
    truncated: bool,
    targets: list[dict[str, Any]],
    intent_contract: str,
    cached_files: list[tuple[Path, str, list[str], dict[str, int]]] | None,
    failure_hits: list[dict[str, Any]],
) -> dict[str, Any]:
    annotated_targets = [attach_causal_chain(root, target, terms, cached_files, failure_hits) for target in targets]
    structured_task = structured_task_payload(query, observed_error, annotated_targets)
    edit_beam = edit_beam_payload(annotated_targets)
    adversarial_review = adversarial_review_payload(annotated_targets, structured_task)
    return {
        "ok": True,
        "intent_contract": intent_contract,
        "terms": terms,
        "truncated": truncated,
        "structured_task": structured_task,
        "edit_beam": edit_beam,
        "adversarial_review": adversarial_review,
        "failure_memory_hits": failure_hits,
        "observability": {
            "ranking_trace_id": sha256_text(
                json.dumps(
                    {
                        "query": query,
                        "observed_error": observed_error,
                        "target_ids": [target.get("evidence_id") for target in annotated_targets],
                        "failure_signatures": [hit.get("signature") for hit in failure_hits],
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )[:24],
            "beam_width": len(edit_beam),
            "top_confidence": structured_task.get("confidence"),
            "risk_level": structured_task.get("risk_level"),
        },
        "targets": annotated_targets,
    }


def rank_intent_targets_payload(
    root: Path,
    target: Path,
    query: str,
    observed_error: str | None,
    max_results: int,
) -> dict[str, Any]:
    combined_query = "\n".join(part for part in (query.strip(), (observed_error or "").strip()) if part)
    terms = intent_terms(combined_query)
    if not terms and not observed_error:
        raise ValueError("query must contain at least one non-generic intent term")
    max_results = max(1, min(max_results, MAX_INTENT_ROUTER_RESULTS))
    failure_hits = match_failure_memory(root, query, observed_error, MAX_FAILURE_MEMORY_HITS)
    remembered_path_scores = failure_path_scores(failure_hits)
    trace_targets = stack_trace_targets(root, combined_query, max_results)
    if trace_targets and (observed_error or any(term in TRACE_FAST_TERMS for term in terms)):
        for candidate in trace_targets:
            candidate["next_step"] = "Call query_context with target_node=path, then search_source on the returned symbol/anchor, then edit_source_code immediately."
        return rank_response_payload(
            root,
            query,
            observed_error,
            terms,
            False,
            trace_targets,
            "execution_trace_fast_path_before_zero_hesitation_edit",
            None,
            failure_hits,
        )
    files, scan_truncated = iter_source_files(target, root, MAX_INTENT_ROUTER_FILES)
    cached_files: list[tuple[Path, str, list[str], dict[str, int]]] = []
    document_frequency = {term: 0 for term in terms}
    for path in files:
        source_text = read_bounded_text(path)
        if source_text is None:
            continue
        relative = path.relative_to(root).as_posix()
        lower_blob = f"{relative}\n{source_text}".lower()
        term_counts = {term: lower_blob.count(term) for term in terms}
        for term, count in term_counts.items():
            if count > 0:
                document_frequency[term] += 1
        cached_files.append((path, source_text, source_text.splitlines(), term_counts))

    file_count = max(1, len(cached_files))
    inverse_document_frequency = {
        term: 1.0 + math.log((file_count + 1) / (document_frequency[term] + 1)) for term in terms
    }
    now_timestamp = int(datetime.now(UTC).timestamp())
    git_heat = git_heat_scores(root)
    preliminary: list[dict[str, Any]] = []

    for path, source_text, lines, term_counts in cached_files:
        relative = path.relative_to(root).as_posix()
        lower_path = relative.lower()
        lexical_score = sum(min(count, 12) * inverse_document_frequency[term] for term, count in term_counts.items())
        path_score = sum(4.0 * inverse_document_frequency[term] for term in terms if term in lower_path)
        if lexical_score <= 0 and path_score <= 0:
            continue

        best_line = 1
        best_line_score = path_score
        best_symbol: str | None = None
        for line_index, line in enumerate(lines, start=1):
            lower_line = line.lower()
            line_score = sum((lower_line.count(term) * 3.0) * inverse_document_frequency[term] for term in terms)
            symbol_name = symbol_name_for_line(line)
            if symbol_name:
                lower_symbol = symbol_name.lower()
                if any(term in lower_symbol for term in terms):
                    line_score += 8.0
            if line_score > best_line_score:
                best_line = line_index
                best_line_score = line_score
                best_symbol = symbol_name

        symbol, edit_start_line, edit_end_line, range_kind = symbol_range_near_line(lines, best_line)
        symbol = best_symbol or symbol
        complexity_hits = sum(1 for line in lines if COMPLEXITY_RE.search(line))
        entropy_score = min(4.0, complexity_hits / 8.0)
        latest_timestamp, touches = git_heat.get(relative, (0, 0))
        age_days = max(0.0, (now_timestamp - latest_timestamp) / 86_400.0) if latest_timestamp else 3650.0
        recency_score = 2.0 / (1.0 + (age_days / 30.0)) if latest_timestamp else 0.0
        touch_score = min(2.0, touches / 4.0)
        lower_name = path.name.lower()
        test_rebound_score = 2.0 if ("test" in lower_path or lower_name.startswith("test_")) and best_line_score > 0 else 0.0
        remembered_failure_score = remembered_path_scores.get(relative, 0.0)
        total_score = (
            lexical_score
            + path_score
            + best_line_score
            + entropy_score
            + recency_score
            + touch_score
            + test_rebound_score
            + remembered_failure_score
        )
        reasons: list[str] = []
        if lexical_score > 0:
            reasons.append("lexical_tfidf")
        if path_score > 0:
            reasons.append("path_fingerprint")
        if entropy_score >= 1.0:
            reasons.append("entropy_sieve")
        if recency_score or touch_score:
            reasons.append("git_heatmap")
        if test_rebound_score:
            reasons.append("semantic_rebound_tests")
        if remembered_failure_score:
            reasons.append("failure_memory")
        if symbol and any(term in symbol.lower() for term in terms):
            reasons.append("symbol_name_match")
        preliminary.append(
            attach_candidate_proof(
                {
                    "path": relative,
                    "line": best_line,
                    "symbol": symbol,
                    "edit_range": {
                        "start_line": edit_start_line,
                        "end_line": edit_end_line,
                        "kind": range_kind,
                    },
                    "score": total_score,
                    "confidence": "high" if total_score >= 24 else "medium" if total_score >= 10 else "low",
                    "reasons": reasons,
                    "numbered_text": intent_line_window(lines, best_line),
                },
                lines,
            )
        )

    preliminary.sort(key=lambda item: item["score"], reverse=True)
    top_candidates = preliminary[: max_results * 4]
    if top_candidates:
        lower_blobs = [source_text.lower() for _path, source_text, _lines, _counts in cached_files]
        for candidate in top_candidates:
            symbol = candidate.get("symbol")
            if not isinstance(symbol, str) or len(symbol) < 3:
                continue
            reference_count = sum(1 for lower_blob in lower_blobs if symbol.lower() in lower_blob)
            if reference_count > 1:
                candidate["score"] = round(float(candidate["score"]) + min(4.0, reference_count / 3.0), 3)
                candidate["reasons"].append("centrality_proxy")

    merged: list[dict[str, Any]] = []
    seen_targets: set[tuple[str, int]] = set()
    for candidate in [*trace_targets, *sorted(top_candidates, key=lambda item: item["score"], reverse=True)]:
        key = (str(candidate["path"]), int(candidate["line"]))
        if key in seen_targets:
            continue
        seen_targets.add(key)
        candidate["score"] = round(float(candidate["score"]), 3)
        candidate["next_step"] = "Call query_context with target_node=path, then search_source on the returned symbol/anchor, then edit_source_code immediately."
        merged.append(candidate)
        if len(merged) >= max_results:
            break

    return rank_response_payload(
        root,
        query,
        observed_error,
        terms,
        scan_truncated,
        merged,
        "vague_intent_collapse_before_zero_hesitation_edit",
        cached_files,
        failure_hits,
    )


def graph_context_status(context_text: str) -> dict[str, Any]:
    def extract_int(name: str) -> int | None:
        match = re.search(rf"^{re.escape(name)}:\s*(\d+)", context_text, flags=re.MULTILINE)
        return int(match.group(1)) if match else None

    selected_nodes = extract_int("selected_nodes")
    selected_edges = extract_int("selected_edges")
    snapshot_unavailable = "snapshot: unavailable" in context_text or "doc_snapshot: unavailable" in context_text
    thin = not context_text.strip() or selected_nodes == 0 or snapshot_unavailable
    return {
        "selected_nodes": selected_nodes,
        "selected_edges": selected_edges,
        "snapshot_unavailable": snapshot_unavailable,
        "thin": thin,
    }


def target_node_path(root: Path, target_node: str | None) -> tuple[Path, str]:
    if not target_node:
        return root, "workspace_root"
    requested = target_node.split(":", 1)[0].strip()
    if not requested:
        return root, "workspace_root"
    try:
        candidate = resolve_workspace_path(root, requested)
    except ValueError:
        return root, "symbol_or_external_target"
    if candidate.exists():
        return candidate, "target_node_path"
    return root, "symbol_or_missing_target"


def file_symbol_candidates(root: Path, target: Path, max_results: int) -> list[dict[str, Any]]:
    source_text = read_bounded_text(target)
    if source_text is None:
        return []
    lines = source_text.splitlines()
    candidates: list[dict[str, Any]] = []
    for line_number, line in enumerate(lines, start=1):
        symbol = symbol_name_for_line(line)
        if not symbol:
            continue
        _symbol, start_line, end_line, range_kind = symbol_range_near_line(lines, line_number)
        candidates.append(
            attach_candidate_proof(
                {
                    "path": target.relative_to(root).as_posix(),
                    "line": line_number,
                    "symbol": symbol,
                    "edit_range": {"start_line": start_line, "end_line": end_line, "kind": range_kind},
                    "score": 1.0,
                    "confidence": "fallback",
                    "reasons": ["target_file_symbol_index"],
                    "numbered_text": intent_line_window(lines, line_number),
                },
                lines,
            )
        )
        if len(candidates) >= max_results:
            break
    if candidates or not lines:
        return candidates
    return [
        attach_candidate_proof(
            {
                "path": target.relative_to(root).as_posix(),
                "line": 1,
                "symbol": None,
                "edit_range": {"start_line": 1, "end_line": min(1, len(lines)), "kind": "file_start"},
                "score": 0.5,
                "confidence": "fallback",
                "reasons": ["target_file_start"],
                "numbered_text": intent_line_window(lines, 1),
            },
            lines,
        )
    ]


def compact_local_candidates(candidates: list[dict[str, Any]], max_results: int) -> list[dict[str, Any]]:
    compacted: list[dict[str, Any]] = []
    for candidate in candidates[:max_results]:
        compacted.append(
            {
                "path": candidate.get("path"),
                "line": candidate.get("line"),
                "symbol": candidate.get("symbol"),
                "edit_range": candidate.get("edit_range"),
                "evidence_id": candidate.get("evidence_id"),
                "range_sha256": candidate.get("range_sha256"),
                "score": candidate.get("score"),
                "confidence": candidate.get("confidence"),
                "reasons": candidate.get("reasons", []),
                "numbered_text": candidate.get("numbered_text"),
            }
        )
    return compacted


def query_context_local_evidence(
    root: Path,
    query: str,
    target_node: str | None,
    graph_status: dict[str, Any],
) -> dict[str, Any]:
    target, target_basis = target_node_path(root, target_node)
    combined_query = "\n".join(part for part in (query.strip(), (target_node or "").strip()) if part)
    ranker_error: str | None = None
    ranker_contract: str | None = None
    structured_task: dict[str, Any] | None = None
    edit_beam: list[dict[str, Any]] = []
    adversarial_review: dict[str, Any] | None = None
    failure_hits: list[dict[str, Any]] = []
    observability: dict[str, Any] | None = None
    try:
        ranked = rank_intent_targets_payload(root, target, combined_query, None, MAX_QUERY_CONTEXT_CANDIDATES)
        ranker_contract = str(ranked.get("intent_contract") or "")
        candidates = compact_local_candidates(list(ranked.get("targets") or []), MAX_QUERY_CONTEXT_CANDIDATES)
        structured_task = ranked.get("structured_task") if isinstance(ranked.get("structured_task"), dict) else None
        edit_beam = list(ranked.get("edit_beam") or [])[:MAX_QUERY_CONTEXT_CANDIDATES]
        adversarial_review = ranked.get("adversarial_review") if isinstance(ranked.get("adversarial_review"), dict) else None
        failure_hits = list(ranked.get("failure_memory_hits") or [])[:MAX_FAILURE_MEMORY_HITS]
        observability = ranked.get("observability") if isinstance(ranked.get("observability"), dict) else None
    except Exception as error:
        ranker_error = str(error)
        candidates = compact_local_candidates(
            file_symbol_candidates(root, target, MAX_QUERY_CONTEXT_CANDIDATES) if target.is_file() else [],
            MAX_QUERY_CONTEXT_CANDIDATES,
        )
        structured_task = structured_task_payload(query, None, candidates)
        edit_beam = edit_beam_payload(candidates)
        adversarial_review = adversarial_review_payload(candidates, structured_task)
    proof_payload = {
        "query": query,
        "target_node": target_node,
        "graph_status": graph_status,
        "candidate_ids": [candidate.get("evidence_id") for candidate in candidates],
    }
    graph_thin = bool(graph_status.get("thin"))
    return {
        "ok": bool(candidates),
        "evidence_packet_id": sha256_text(json.dumps(proof_payload, sort_keys=True, separators=(",", ":")))[:24],
        "routing": "graph_thin_local_ranker" if graph_thin else "graph_plus_local_ranker",
        "target_basis": target_basis,
        "ranker_contract": ranker_contract,
        "ranker_error": ranker_error,
        "candidate_count": len(candidates),
        "structured_task": structured_task,
        "edit_beam": edit_beam,
        "adversarial_review": adversarial_review,
        "failure_memory_hits": failure_hits,
        "observability": observability,
        "targets": candidates,
        "decision_contract": (
            "For edits, use a returned evidence_id/edit_range as the patch site or call search_source on the top "
            "path+symbol before edit_source_code; do not fall back to directory browsing after coordinates exist."
        ),
    }
