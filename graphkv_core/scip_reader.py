"""Read a SCIP index into a compact symbol graph (definitions + calls/references/imports/
implements/contains edges).

Replaces the regex symbol scan + substring "references" edges of
tools/build_graphkv_artifacts.py with indexer-precise data, in pure Python (protobuf only),
for consumers that don't run the C++ engine.

Notes from real indexer output (scip-python 0.6.8):
- `SymbolInformation.kind` is often Unspecified and `display_name` empty, so kind and name
  are derived from the SCIP descriptor grammar instead.
- Symbol strings embed the package *version*, which scip-python sets to the git commit.
  `stable_key()` drops it for the indexed project so keys survive commits (graph learning
  keyed on symbols would otherwise reset on every commit).
- Definition occurrences of functions/classes carry `enclosing_range` (the full body), which
  gives containment and caller attribution without re-parsing the source.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .scip import scip_pb2

ROLE_DEFINITION = 0x1
ROLE_IMPORT = 0x2
_HEXISH = re.compile(r"^[0-9a-f]{7,40}$")


@dataclass(frozen=True)
class Descriptor:
    name: str
    suffix: str  # one of: namespace type term method parameter type_parameter meta macro


@dataclass(frozen=True)
class ScipSymbol:
    key: str  # stable key (version-normalised SCIP symbol)
    raw: str  # symbol string as emitted by the indexer
    name: str
    kind: str  # module | class | function | method | variable | parameter | type_parameter | macro
    path: str
    language: str
    start_line: int  # 1-based, inclusive (body if known, else the name line)
    end_line: int
    name_line: int
    documentation: str = ""
    parent_key: str | None = None


@dataclass(frozen=True)
class ScipEdge:
    src: str  # symbol key, or "file:<path>" for file-level occurrences
    dst: str
    kind: str  # calls | references | imports | implements | contains
    path: str
    line: int  # 1-based line of the first occurrence
    count: int = 1


@dataclass
class ScipGraph:
    project: str
    tool: str
    symbols: dict[str, ScipSymbol] = field(default_factory=dict)
    edges: list[ScipEdge] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)  # path -> language


# --------------------------------------------------------------------------- symbol grammar

def parse_symbol(symbol: str) -> tuple[list[str], list[Descriptor], str] | None:
    """Split a global SCIP symbol into its 4 header parts and its descriptors.

    Returns (header_parts, descriptors, raw_descriptor_string), or None for local symbols. Grammar: https://github.com/sourcegraph/scip
    (scip.proto, `Symbol` docs): `<scheme> ' ' <manager> ' ' <package> ' ' <version> ' ' <descriptors>`,
    where a space inside a header part is escaped as two spaces.
    """
    if symbol.startswith("local "):
        return None
    parts: list[str] = []
    i, n, buf = 0, len(symbol), []
    while len(parts) < 4 and i < n:
        ch = symbol[i]
        if ch == " ":
            if i + 1 < n and symbol[i + 1] == " ":
                buf.append(" ")
                i += 2
                continue
            parts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if len(parts) < 4:
        return None
    return parts, _parse_descriptors(symbol[i:]), symbol[i:]


def _read_name(s: str, i: int) -> tuple[str, int]:
    if i < len(s) and s[i] == "`":
        out, i = [], i + 1
        while i < len(s):
            if s[i] == "`":
                if i + 1 < len(s) and s[i + 1] == "`":
                    out.append("`")
                    i += 2
                    continue
                return "".join(out), i + 1
            out.append(s[i])
            i += 1
        return "".join(out), i
    j = i
    while j < len(s) and (s[j].isalnum() or s[j] in "_+-$"):
        j += 1
    return s[i:j], j


def _parse_descriptors(s: str) -> list[Descriptor]:
    out: list[Descriptor] = []
    i = 0
    while i < len(s):
        if s[i] == "(":  # parameter: (name)
            name, i = _read_name(s, i + 1)
            i += 1  # ')'
            out.append(Descriptor(name, "parameter"))
            continue
        if s[i] == "[":  # type parameter: [name]
            name, i = _read_name(s, i + 1)
            i += 1  # ']'
            out.append(Descriptor(name, "type_parameter"))
            continue
        name, i = _read_name(s, i)
        if i >= len(s):
            out.append(Descriptor(name, "meta"))
            break
        ch = s[i]
        if ch == "(":  # method: name(disambiguator).
            close = s.find(")", i)
            i = close + 2 if close != -1 else len(s)
            out.append(Descriptor(name, "method"))
        elif ch == "/":
            out.append(Descriptor(name, "namespace")); i += 1
        elif ch == "#":
            out.append(Descriptor(name, "type")); i += 1
        elif ch == ".":
            out.append(Descriptor(name, "term")); i += 1
        elif ch == ":":
            out.append(Descriptor(name, "meta")); i += 1
        elif ch == "!":
            out.append(Descriptor(name, "macro")); i += 1
        else:  # unknown char: skip it rather than loop forever
            i += 1
    return out


def stable_key(symbol: str, project: str | None = None) -> str | None:
    """Version-normalised key. The indexed project's version (a commit sha for scip-python)
    is replaced by '.', so keys are stable across commits; other packages keep theirs."""
    parsed = parse_symbol(symbol)
    if parsed is None:
        return None
    (scheme, manager, package, version), _, desc = parsed
    if (project and package == project) or _HEXISH.match(version):
        version = "."
    return " ".join(p.replace(" ", "  ") for p in (scheme, manager, package, version)) + " " + desc


def symbol_kind(descriptors: list[Descriptor]) -> tuple[str, str]:
    """(kind, name) from the last descriptor; methods inside a type are 'method'."""
    if not descriptors:
        return "unknown", ""
    last = descriptors[-1]
    name = last.name
    if last.suffix == "method":
        inside_type = len(descriptors) > 1 and descriptors[-2].suffix == "type"
        return ("method" if inside_type else "function"), name
    if last.suffix == "type":
        return "class", name
    if last.suffix == "term":
        return "variable", name
    if last.suffix in ("namespace", "meta"):
        return "module", (name if name not in ("__init__", "") else (descriptors[-2].name if len(descriptors) > 1 else name))
    return last.suffix, name


# --------------------------------------------------------------------------- reader

def _range_lines(r: Iterable[int]) -> tuple[int, int]:
    r = list(r)
    if len(r) == 3:
        return r[0] + 1, r[0] + 1
    if len(r) == 4:
        return r[0] + 1, r[2] + 1
    return 0, 0


def load_index(path: str | Path) -> scip_pb2.Index:
    idx = scip_pb2.Index()
    idx.ParseFromString(Path(path).read_bytes())
    return idx


def read_graph(
    index: scip_pb2.Index | str | Path,
    include: Callable[[str], bool] | None = None,
    project: str | None = None,
) -> ScipGraph:
    """Build a ScipGraph. `include(relative_path)` filters documents (e.g. skip vendor/)."""
    if not isinstance(index, scip_pb2.Index):
        index = load_index(index)
    tool = f"{index.metadata.tool_info.name} {index.metadata.tool_info.version}".strip()
    if project is None:
        project = _guess_project(index)
    graph = ScipGraph(project=project or "", tool=tool)
    docs = [d for d in index.documents if include is None or include(d.relative_path)]

    # pass 1: definitions
    doc_defs: dict[str, list[tuple[int, int, str]]] = {}
    for doc in docs:
        graph.files[doc.relative_path] = doc.language or ""
        info = {si.symbol: si for si in doc.symbols}
        spans: list[tuple[int, int, str]] = []
        for occ in doc.occurrences:
            if not occ.symbol_roles & ROLE_DEFINITION:
                continue
            key = stable_key(occ.symbol, project)
            parsed = parse_symbol(occ.symbol)
            if key is None or parsed is None:
                continue
            kind, name = symbol_kind(parsed[1])
            if kind in ("parameter", "type_parameter"):
                continue
            name_line, _ = _range_lines(occ.range)
            start, end = _range_lines(occ.enclosing_range) if occ.enclosing_range else (name_line, name_line)
            si = info.get(occ.symbol)
            doc_text = "\n".join(si.documentation) if si else ""
            if key not in graph.symbols:
                graph.symbols[key] = ScipSymbol(key, occ.symbol, name, kind, doc.relative_path, doc.language or "",
                                                start, end, name_line, doc_text)
            if occ.enclosing_range:
                spans.append((start, end, key))
        spans.sort(key=lambda s: (s[0], -s[1]))
        doc_defs[doc.relative_path] = spans

    # parents (innermost enclosing definition) + contains edges
    edges: dict[tuple[str, str, str], ScipEdge] = {}

    def add(src: str, dst: str, kind: str, path: str, line: int) -> None:
        if src == dst:
            return
        k = (src, dst, kind)
        e = edges.get(k)
        edges[k] = ScipEdge(src, dst, kind, path, line, 1) if e is None else ScipEdge(e.src, e.dst, e.kind, e.path, e.line, e.count + 1)

    for key, sym in list(graph.symbols.items()):
        parent = _enclosing(doc_defs.get(sym.path, []), sym)
        graph.symbols[key] = _with_parent(sym, parent)
        add(parent or f"file:{sym.path}", key, "contains", sym.path, sym.name_line)

    # pass 2: references
    for doc in docs:
        spans = doc_defs.get(doc.relative_path, [])
        for occ in doc.occurrences:
            if occ.symbol_roles & ROLE_DEFINITION:
                continue
            dst = stable_key(occ.symbol, project)
            if dst is None or dst not in graph.symbols:
                continue  # locals and symbols outside the included documents
            line, _ = _range_lines(occ.range)
            src = _innermost(spans, line) or f"file:{doc.relative_path}"
            if occ.symbol_roles & ROLE_IMPORT:
                kind = "imports"
            elif graph.symbols[dst].kind in ("function", "method"):
                kind = "calls"
            else:
                kind = "references"
            add(src, dst, kind, doc.relative_path, line)

    # relationships (implementation = subclass/implements)
    for doc in docs:
        for si in doc.symbols:
            src = stable_key(si.symbol, project)
            if src not in graph.symbols:
                continue
            for rel in si.relationships:
                dst = stable_key(rel.symbol, project)
                if rel.is_implementation and dst in graph.symbols:
                    add(src, dst, "implements", doc.relative_path, graph.symbols[src].name_line)

    graph.edges = sorted(edges.values(), key=lambda e: (e.kind, e.src, e.dst))
    return graph


def _innermost(spans: list[tuple[int, int, str]], line: int) -> str | None:
    best: tuple[int, str] | None = None
    for start, end, key in spans:
        if start > line:
            break
        if start <= line <= end:
            width = end - start
            if best is None or width <= best[0]:
                best = (width, key)
    return best[1] if best else None


def _enclosing(spans: list[tuple[int, int, str]], sym: ScipSymbol) -> str | None:
    """The innermost definition around `sym`. It must be wider than `sym`, or as wide and named as its owner
    (a name that starts with the owner's also decides between owners of one width):
    a file compiled twice with a renamed function (`#define main other_main`) gives the same lines two symbols,
    and taking either as the other's parent makes a cycle."""
    own = sym.end_line - sym.start_line
    best: tuple[tuple[int, bool, int], str] | None = None
    for start, end, key in spans:
        if start > sym.name_line:
            break
        if key == sym.key or end < sym.name_line:
            continue
        width, foreign = end - start, not sym.key.startswith(key)
        if width < own or (width == own and foreign):
            continue
        rank = (width, foreign, -len(key))
        if best is None or rank <= best[0]:
            best = (rank, key)
    return best[1] if best else None


def _with_parent(sym: ScipSymbol, parent: str | None) -> ScipSymbol:
    return ScipSymbol(sym.key, sym.raw, sym.name, sym.kind, sym.path, sym.language, sym.start_line,
                      sym.end_line, sym.name_line, sym.documentation, parent)


def _guess_project(index: scip_pb2.Index) -> str | None:
    """The package that owns definitions in the index (most frequent among definition occurrences)."""
    counts: dict[str, int] = {}
    for doc in index.documents[:200]:
        for occ in doc.occurrences:
            if occ.symbol_roles & ROLE_DEFINITION:
                parsed = parse_symbol(occ.symbol)
                if parsed:
                    counts[parsed[0][2]] = counts.get(parsed[0][2], 0) + 1
    return max(counts, key=counts.get) if counts else None
