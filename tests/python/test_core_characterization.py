"""Characterization (golden) tests for the pure helpers behind the Binary Star MCP server.

They pin today's behaviour so helpers can be moved into the importable `graphkv_core`
package without changing outputs. Regenerate goldens only on purpose:

    GRAPHKV_UPDATE_GOLDEN=1 pytest tests/python
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "mcp-server"))
sys.path.insert(0, str(REPO))
import server  # noqa: E402

GOLDEN = Path(__file__).parent / "golden" / "core.json"
FROZEN_NOW = datetime(2026, 11, 1, 12, 0, 0, tzinfo=UTC)
FIXTURE_FILES = {
    "app/auth/session.py": '''"""Session handling."""
import hashlib


class SessionStore:
    def __init__(self):
        self.sessions = {}

    def create_session(self, user_id):
        token = hashlib.sha256(str(user_id).encode()).hexdigest()
        self.sessions[token] = user_id
        return token

    def validate_token(self, token):
        if not token:
            raise ValueError("missing token")
        if token not in self.sessions:
            raise KeyError("expired session")
        return self.sessions[token]
''',
    "app/auth/login.py": '''from app.auth.session import SessionStore

store = SessionStore()


def login(user_id, password):
    if password != "secret":
        raise PermissionError("bad password")
    return store.create_session(user_id)


async def logout(token):
    store.validate_token(token)
    return True
''',
    "app/billing/invoice.ts": '''export interface Invoice { id: string; total: number }

export function computeTotal(lines: number[]): number {
  let total = 0;
  for (const line of lines) {
    if (line < 0) { throw new Error("negative line"); }
    total += line;
  }
  return total;
}
''',
    "tests/test_session.py": '''from app.auth.session import SessionStore


def test_validate_token_rejects_missing():
    store = SessionStore()
    try:
        store.validate_token("")
    except ValueError:
        pass
''',
    "pyproject.toml": "[project]\nname = 'fixture'\n",
    "README.md": "# Fixture\n\nAuth and billing.\n",
}
TRACE = '''Traceback (most recent call last):
  File "app/auth/login.py", line 13, in logout
    store.validate_token(token)
  File "app/auth/session.py", line 17, in validate_token
    raise KeyError("expired session")
KeyError: 'expired session'
'''
PYTEST_OUT = "FAILED tests/test_session.py::test_validate_token_rejects_missing - KeyError\n"
COMPILER_OUT = "app/billing/invoice.ts:6:11 - error TS2322: Type 'string' is not assignable to type 'number'.\n"


def _git(root: Path, *args: str, date: str) -> None:
    env = {**os.environ, "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date,
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True)


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "fixture"
    for rel, text in FIXTURE_FILES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    _git(root, "init", "-q", "-b", "main", date="2026-10-01T00:00:00Z")
    _git(root, "add", "-A", date="2026-10-01T00:00:00Z")
    _git(root, "commit", "-qm", "init", date="2026-10-01T00:00:00Z")
    (root / "app/auth/session.py").write_text(FIXTURE_FILES["app/auth/session.py"] + "\n# touched\n")
    _git(root, "commit", "-qam", "touch session", date="2026-10-20T00:00:00Z")
    return root


@pytest.fixture(autouse=True)
def frozen_time(monkeypatch):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return FROZEN_NOW if tz else FROZEN_NOW.replace(tzinfo=None)
    # Patch `datetime` in every module that defines a helper (server.py today, graphkv_core.* after the move).
    modules = {getattr(server, n).__module__ for n in dir(server) if callable(getattr(server, n)) and hasattr(getattr(server, n), "__module__")}
    for name in modules:
        mod = sys.modules.get(name)
        if mod is not None and getattr(mod, "datetime", None) is datetime:
            monkeypatch.setattr(mod, "datetime", Frozen)


def _norm(obj, root: Path):
    """JSON-normalize: tuples->lists, Paths->str, fixture root -> <ROOT>."""
    text = json.dumps(obj, sort_keys=True, default=str)
    return json.loads(text.replace(str(root.resolve()), "<ROOT>").replace(str(root), "<ROOT>"))


def collect(root: Path) -> dict:
    s = server
    lines = (root / "app/auth/session.py").read_text().splitlines()
    out: dict = {}
    out["intent_terms"] = s.intent_terms("fix the expired session token validation in auth")
    out["symbol_name_for_line"] = [s.symbol_name_for_line(l) for l in lines]
    out["symbol_range_near_line"] = [s.symbol_range_near_line(lines, n) for n in (1, 9, 16, 19)]
    out["intent_line_window"] = s.intent_line_window(lines, 16)
    out["attach_candidate_proof"] = s.attach_candidate_proof(
        {"path": "app/auth/session.py", "line": 15, "symbol": "validate_token", "edit_range": {"start_line": 15, "end_line": 20, "kind": "symbol"}}, lines)
    out["numbered_lines"] = s.numbered_lines(lines[:3], 1)
    files, trunc = s.iter_source_files(root, root, 100)
    out["iter_source_files"] = [sorted(p.relative_to(root).as_posix() for p in files), trunc]
    out["source_slice_payload"] = s.source_slice_payload(root, root / "app/auth/login.py", 5, 9)
    out["search_source_payload"] = s.search_source_payload(root, root, "validate_token", False, 1, 10)
    out["git_heat_scores"] = s.git_heat_scores(root)
    out["stack_trace_targets"] = s.stack_trace_targets(root, TRACE, 5)
    out["compiler_diagnostics"] = s.compiler_diagnostics(root, COMPILER_OUT)
    out["pytest_failures"] = s.pytest_failures(root, PYTEST_OUT)
    out["mentioned_source_files"] = s.mentioned_source_files(root, TRACE + PYTEST_OUT)
    out["error_excerpt"] = s.error_excerpt(TRACE)
    fail_result = {"exit_code": 1, "stdout": PYTEST_OUT, "stderr": TRACE, "execution_id": "exec-1", "tier": "local"}
    out["extract_execution_evidence"] = s.extract_execution_evidence(root, "pytest -q", fail_result)
    out["record_failure_memory"] = s.record_failure_memory(root, "pytest -q", fail_result)
    out["load_failure_memory"] = s.load_failure_memory(root)
    hits = s.match_failure_memory(root, "expired session token", TRACE)
    out["match_failure_memory"] = hits
    out["failure_path_scores"] = s.failure_path_scores(hits)
    out["config_dependencies_for_path"] = s.config_dependencies_for_path(root, "app/auth/session.py")
    out["likely_test_paths"] = s.likely_test_paths(root, "app/auth/session.py", "validate_token", ["session", "token"], None)
    out["rank_intent_targets_payload"] = s.rank_intent_targets_payload(root, root, "fix expired session token validation", None, 5)
    out["rank_intent_targets_payload_trace"] = s.rank_intent_targets_payload(root, root, "crash on logout", TRACE, 5)
    out["file_symbol_candidates"] = s.file_symbol_candidates(root, root / "app/auth/session.py", 5)
    out["query_context_local_evidence"] = s.query_context_local_evidence(root, "session token", "app/auth/session.py", s.graph_context_status("nodes=3 edges=2"))
    out["sandbox_policy"] = [s.sandbox_policy(c, None) for c in ("pytest -q", "pip install requests", "rm -rf /")]
    out["truncate_lines"] = s.truncate_lines("\n".join(f"l{i}" for i in range(10)), 4)
    return _norm(out, root)


def test_core_helpers_match_golden(repo: Path):
    got = collect(repo)
    if os.getenv("GRAPHKV_UPDATE_GOLDEN") == "1" or not GOLDEN.exists():
        GOLDEN.write_text(json.dumps(got, indent=1, sort_keys=True) + "\n")
        pytest.skip("golden written")
    want = json.loads(GOLDEN.read_text())
    for key in want:
        assert got.get(key) == want[key], f"behaviour changed: {key}"
    assert set(got) == set(want)


def test_server_reexports_core_objects():
    """server.py must keep exposing the same helper objects it imports from graphkv_core."""
    import graphkv_core.intent, graphkv_core.proof, graphkv_core.failure_memory
    assert server.attach_candidate_proof is graphkv_core.proof.attach_candidate_proof
    assert server.rank_intent_targets_payload is graphkv_core.intent.rank_intent_targets_payload
    assert server.record_failure_memory is graphkv_core.failure_memory.record_failure_memory
