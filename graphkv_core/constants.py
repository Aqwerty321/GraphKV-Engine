"""Shared limits, regexes and vocabularies (moved verbatim from mcp-server/server.py)."""
from __future__ import annotations

import re

MAX_LOG_LINES = 2000

MAX_EXECUTION_EVIDENCE_TEXT = 24_000

SOURCE_SKIP_DIRS = {
    ".cache",
    ".graphkv",
    ".git",
    ".hg",
    ".mypy_cache",
    ".next",
    ".pnpm-store",
    ".pytest_cache",
    ".ruff_cache",
    ".svn",
    ".turbo",
    ".venv",
    "_deps",
    "__pycache__",
    "build",
    "build-benchmark",
    "build-core",
    "build-doc-plane",
    "build-impl",
    "build-impl-server",
    "build-require-folly",
    "CMakeFiles",
    "coverage",
    "dist",
    "field-trials",
    "htmlcov",
    "node_modules",
    "target",
    "tmp",
    "uploads",
    "venv",
}

SOURCE_EXTENSIONS = {
    ".c",
    ".cc",
    ".cpp",
    ".cs",
    ".css",
    ".go",
    ".h",
    ".hpp",
    ".java",
    ".js",
    ".json",
    ".jsonc",
    ".jsx",
    ".kt",
    ".lua",
    ".md",
    ".mdx",
    ".php",
    ".proto",
    ".py",
    ".rb",
    ".rs",
    ".rst",
    ".sh",
    ".swift",
    ".ts",
    ".tsx",
    ".toml",
    ".txt",
    ".vue",
    ".yaml",
    ".yml",
}

MAX_SOURCE_FILE_BYTES = 512 * 1024

MAX_SOURCE_SLICE_LINES = 240

MAX_SOURCE_SEARCH_FILES = 1500

MAX_SOURCE_SEARCH_RESULTS = 80

MAX_INTENT_ROUTER_RESULTS = 12

MAX_INTENT_ROUTER_FILES = 1500

MAX_QUERY_CONTEXT_CANDIDATES = 3

MAX_FAILURE_MEMORY_RECORDS = 200

MAX_FAILURE_MEMORY_HITS = 5

INTENT_CONTEXT_LINES = 2

FAILURE_MEMORY_DIR = ".graphkv"

FAILURE_MEMORY_FILE = "failure_memory.jsonl"

CONFIG_DEPENDENCY_FILES = (
    "CMakeLists.txt",
    "Cargo.toml",
    "go.mod",
    "package.json",
    "pyproject.toml",
    "requirements.txt",
    "setup.py",
    "tsconfig.json",
)

INTENT_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_\-]*")

SYMBOL_DEFINITION_RE = re.compile(
    r"^\s*(?:(?:export\s+)?(?:async\s+)?(?:def|class|function|const|let|var|interface|type)\s+|"
    r"(?:pub\s+)?(?:async\s+)?fn\s+|(?:pub\s+)?(?:struct|enum|trait|impl)\s+)([A-Za-z_][A-Za-z0-9_]*)"
)

CPP_FUNCTION_RE = re.compile(
    r"^\s*(?:(?:inline|static|constexpr|consteval|virtual|explicit)\s+)*"
    r"(?:[A-Za-z_][A-Za-z0-9_:<>~*&]*\s+)+([A-Za-z_~][A-Za-z0-9_:~]*)\s*\([^;]*\)"
    r"(?:\s*(?:const|noexcept|override|final))*\s*(?:\{|$)"
)

COMPLEXITY_RE = re.compile(r"\b(if|elif|else|for|while|case|catch|except|match|switch|try|await|guard)\b|&&|\|\|")

STACK_FRAME_RE = re.compile(
    r"(?P<path>(?:[A-Za-z0-9_.\-/]+)\.(?:c|cc|cpp|cs|go|h|hpp|java|js|jsx|kt|lua|php|py|rb|rs|sh|swift|ts|tsx|vue))"
    r"(?::|\(|[\"']?,?\s+line\s+)(?P<line>\d+)"
)

TRACE_FAST_TERMS = frozenset({"crash", "exception", "failed", "failure", "panic", "segfault", "traceback"})

NETWORK_COMMAND_RE = re.compile(r"\b(curl|wget|ssh|scp|rsync|git\s+clone|pip\s+install|npm\s+install|pnpm\s+install|yarn\s+add|cargo\s+fetch|go\s+get)\b")

DEPENDENCY_INSTALL_RE = re.compile(r"\b(apt-get|apk|dnf|yum|brew|pip\s+install|npm\s+install|pnpm\s+install|yarn\s+add|cargo\s+install)\b")

COMPILER_DIAGNOSTIC_RE = re.compile(
    r"(?P<path>(?:[A-Za-z0-9_.\-/]+)\.(?:c|cc|cpp|cs|go|h|hpp|java|js|jsx|kt|lua|php|py|rb|rs|sh|swift|ts|tsx|vue))"
    r":(?P<line>\d+)(?::(?P<column>\d+))?:\s*(?P<severity>fatal error|error|warning|note):\s*(?P<message>[^\n]+)",
    re.IGNORECASE,
)

PYTEST_FAILURE_RE = re.compile(r"(?:FAILED|ERROR)\s+(?P<path>[A-Za-z0-9_.\-/]+\.py)(?:::(?P<symbol>[A-Za-z_][A-Za-z0-9_:.\[\]-]*))?")

CONTROL_FLOW_PREFIXES = (
    "if ",
    "elif ",
    "else",
    "for ",
    "while ",
    "switch ",
    "case ",
    "catch ",
    "return ",
    "raise ",
    "yield ",
    "await ",
    "with ",
    "assert ",
)

INTENT_STOPWORDS = frozenset(
    {
        "a",
        "about",
        "an",
        "and",
        "are",
        "bug",
        "code",
        "does",
        "error",
        "fix",
        "for",
        "from",
        "how",
        "in",
        "is",
        "it",
        "issue",
        "of",
        "on",
        "or",
        "the",
        "thing",
        "this",
        "to",
        "why",
        "where",
        "which",
        "with",
        "work",
        "works",
    }
)

