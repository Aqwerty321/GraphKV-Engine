"""graphkv_core.symbols: moved verbatim from mcp-server/server.py (no behaviour change)."""
from __future__ import annotations

import re
from .constants import CONTROL_FLOW_PREFIXES, CPP_FUNCTION_RE, INTENT_CONTEXT_LINES, INTENT_STOPWORDS, INTENT_WORD_RE, SYMBOL_DEFINITION_RE
from .proof import numbered_lines


def intent_terms(text: str) -> list[str]:
    terms: list[str] = []
    for token in INTENT_WORD_RE.findall(text):
        camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", token)
        for part in camel_split.replace("_", " ").replace("-", " ").lower().split():
            if len(part) < 3 or part in INTENT_STOPWORDS:
                continue
            terms.append(part)
    deduped: list[str] = []
    seen: set[str] = set()
    for term in terms:
        if term in seen:
            continue
        seen.add(term)
        deduped.append(term)
    return deduped[:16]


def leading_indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def symbol_name_for_line(line: str) -> str | None:
    if line.lstrip().startswith(CONTROL_FLOW_PREFIXES):
        return None
    match = SYMBOL_DEFINITION_RE.match(line)
    if match:
        return match.group(1).split("::")[-1]
    match = CPP_FUNCTION_RE.match(line)
    if match:
        return match.group(1).split("::")[-1]
    return None


def symbol_near_line(lines: list[str], line_number: int) -> str | None:
    search_start = max(0, min(line_number - 1, len(lines) - 1))
    for index in range(search_start, -1, -1):
        symbol = symbol_name_for_line(lines[index])
        if symbol:
            return symbol
    return None


def symbol_range_near_line(lines: list[str], line_number: int) -> tuple[str | None, int, int, str]:
    if not lines:
        return None, 1, 0, "empty"
    clamped_line = max(1, min(line_number, len(lines)))
    search_start = clamped_line - 1
    definition_index = -1
    symbol: str | None = None
    for index in range(search_start, -1, -1):
        symbol = symbol_name_for_line(lines[index])
        if symbol:
            definition_index = index
            break
    if definition_index < 0:
        return None, clamped_line, clamped_line, "line"

    definition = lines[definition_index]
    definition_indent = leading_indent(definition)
    brace_balance = definition.count("{") - definition.count("}")
    last_index = definition_index
    max_end = min(len(lines), definition_index + 120)
    for index in range(definition_index + 1, max_end):
        line = lines[index]
        stripped = line.strip()
        if not stripped:
            continue
        current_indent = leading_indent(line)
        if brace_balance > 0:
            brace_balance += line.count("{") - line.count("}")
            last_index = index
            if brace_balance <= 0:
                break
            continue
        if symbol_name_for_line(line) and current_indent <= definition_indent:
            break
        if definition.rstrip().endswith(":") and current_indent <= definition_indent and not stripped.startswith(("#", "//")):
            break
        last_index = index
    return symbol, definition_index + 1, last_index + 1, "symbol_block"


def intent_line_window(lines: list[str], line_number: int) -> str:
    if not lines:
        return ""
    start_line = max(1, line_number - INTENT_CONTEXT_LINES)
    end_line = min(len(lines), line_number + INTENT_CONTEXT_LINES)
    return numbered_lines(lines[start_line - 1 : end_line], start_line)
