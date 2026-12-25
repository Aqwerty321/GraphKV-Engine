"""graphkv_core.association: moved verbatim from mcp-server/server.py (no behaviour change)."""
from __future__ import annotations

import re
from pathlib import Path
from .constants import CONFIG_DEPENDENCY_FILES, MAX_INTENT_ROUTER_FILES
from .source import iter_source_files, resolve_workspace_path
from .symbols import intent_terms


def config_dependencies_for_path(root: Path, relative_path: str) -> list[str]:
    dependencies: list[str] = []
    try:
        source_path = resolve_workspace_path(root, relative_path)
    except ValueError:
        return dependencies
    current = source_path.parent if source_path.suffix else source_path
    while True:
        try:
            current.relative_to(root)
        except ValueError:
            break
        for filename in CONFIG_DEPENDENCY_FILES:
            candidate = current / filename
            if candidate.is_file():
                dependencies.append(candidate.relative_to(root).as_posix())
        if current == root:
            break
        current = current.parent
    deduped: list[str] = []
    seen: set[str] = set()
    for dependency in dependencies:
        if dependency in seen:
            continue
        seen.add(dependency)
        deduped.append(dependency)
    return deduped[:6]


def likely_test_paths(
    root: Path,
    relative_path: str,
    symbol: str | None,
    terms: list[str],
    cached_files: list[tuple[Path, str, list[str], dict[str, int]]] | None,
    max_tests: int = 3,
) -> list[str]:
    candidate_terms = set(terms[:6])
    path_stem = Path(relative_path).stem.lower()
    candidate_terms.update(part for part in re.split(r"[^a-z0-9]+", path_stem) if len(part) >= 3)
    if symbol:
        candidate_terms.update(intent_terms(symbol))
        candidate_terms.add(symbol.lower())
    if not candidate_terms:
        return []
    if cached_files is None:
        files, _truncated = iter_source_files(root, root, min(400, MAX_INTENT_ROUTER_FILES))
        file_rows = [(path, "", [], {}) for path in files]
    else:
        file_rows = cached_files
    scored: list[tuple[int, str]] = []
    for path, _source_text, _lines, _counts in file_rows:
        relative = path.relative_to(root).as_posix()
        lower = relative.lower()
        if "test" not in lower and "spec" not in lower:
            continue
        score = sum(1 for term in candidate_terms if term in lower)
        if score <= 0:
            continue
        scored.append((score, relative))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [relative for _score, relative in scored[:max_tests]]
