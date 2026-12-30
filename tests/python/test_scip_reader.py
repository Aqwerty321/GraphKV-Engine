"""Unit tests for graphkv_core.scip_reader on a hand-built SCIP index (no indexer needed)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from graphkv_core.scip import scip_pb2  # noqa: E402
from graphkv_core.scip_reader import parse_symbol, read_graph, stable_key, symbol_kind  # noqa: E402

SHA = "95aacd3f021099d29f7da492a6562e18accd6986"
P = f"scip-python python proj {SHA} "


def sym(desc: str) -> str:
    return P + desc


def test_descriptor_grammar_and_kinds():
    _, d, _ = parse_symbol(sym("`pkg.mod`/Store#validate_token()."))
    assert [x.suffix for x in d] == ["namespace", "type", "method"]
    assert symbol_kind(d) == ("method", "validate_token")
    assert symbol_kind(parse_symbol(sym("`pkg.mod`/login()."))[1]) == ("function", "login")
    assert symbol_kind(parse_symbol(sym("`pkg.mod`/Store#"))[1]) == ("class", "Store")
    assert symbol_kind(parse_symbol(sym("`pkg.mod`/MAX."))[1]) == ("variable", "MAX")
    assert symbol_kind(parse_symbol(sym("`pkg.mod`/login().(user_id)"))[1])[0] == "parameter"
    assert parse_symbol("local 4") is None


def test_stable_key_drops_commit_version_but_keeps_external_versions():
    assert stable_key(sym("`pkg.mod`/login().")) == "scip-python python proj . `pkg.mod`/login()."
    ext = "scip-python python numpy 2.3.1 `numpy`/array()."
    assert stable_key(ext, project="proj") == ext
    # escaped spaces in header parts survive
    assert stable_key("scheme manager my  pkg 1.0 a/b().", project="my pkg") == "scheme manager my  pkg . a/b()."


def _occ(doc, symbol, rng, roles=0, enclosing=None):
    o = doc.occurrences.add()
    o.symbol, o.symbol_roles = symbol, roles
    o.range.extend(rng)
    if enclosing:
        o.enclosing_range.extend(enclosing)


def test_read_graph_builds_contains_calls_references_implements():
    idx = scip_pb2.Index()
    idx.metadata.tool_info.name = "scip-python"
    a = idx.documents.add(); a.relative_path = "pkg/session.py"; a.language = "python"
    store, validate, base, maxv = sym("`pkg.session`/Store#"), sym("`pkg.session`/Store#validate()."), sym("`pkg.session`/Base#"), sym("`pkg.session`/MAX.")
    _occ(a, base, [0, 6, 10], 1, [0, 0, 1, 8])
    _occ(a, store, [3, 6, 11], 1, [3, 0, 9, 20])
    _occ(a, validate, [4, 8, 16], 1, [4, 4, 9, 20])
    _occ(a, maxv, [11, 0, 3], 1)
    _occ(a, maxv, [6, 10, 13], 0)          # Store#validate reads MAX
    si = a.symbols.add(); si.symbol = store
    r = si.relationships.add(); r.symbol = base; r.is_implementation = True
    b = idx.documents.add(); b.relative_path = "pkg/login.py"; b.language = "python"
    login = sym("`pkg.login`/login().")
    _occ(b, login, [2, 4, 9], 1, [2, 0, 5, 10])
    _occ(b, validate, [4, 10, 18], 0)      # login() calls Store.validate
    _occ(b, store, [0, 20, 25], 2)          # import
    _occ(b, "local 1", [3, 2, 3], 0)        # locals ignored
    vend = idx.documents.add(); vend.relative_path = "vendor/x.py"
    _occ(vend, sym("`vendor.x`/f()."), [0, 4, 5], 1, [0, 0, 1, 1])

    g = read_graph(idx, include=lambda p: not p.startswith("vendor/"))
    assert g.project == "proj"
    k = lambda s: stable_key(s, "proj")  # noqa: E731
    assert set(g.symbols) == {k(store), k(validate), k(base), k(maxv), k(login)}
    v = g.symbols[k(validate)]
    assert (v.kind, v.start_line, v.end_line, v.name_line, v.parent_key) == ("method", 5, 10, 5, k(store))
    edges = {(e.src, e.dst, e.kind) for e in g.edges}
    assert (k(store), k(validate), "contains") in edges
    assert ("file:pkg/session.py", k(store), "contains") in edges
    assert (k(login), k(validate), "calls") in edges
    assert (k(validate), k(maxv), "references") in edges
    assert ("file:pkg/login.py", k(store), "imports") in edges
    assert (k(store), k(base), "implements") in edges
    assert not any("vendor" in e.src or "vendor" in e.dst for e in g.edges)


def test_a_file_compiled_twice_gives_no_parent_cycle():
    """`#define main chain_main` in a second build: the same lines carry two symbols, one per build."""
    idx = scip_pb2.Index()
    d = idx.documents.add(); d.relative_path = "chain.cpp"; d.language = "CPP"
    for f in ("main", "chain_main"):
        fn, hit = f"cxx . . $ {f}(ab).", f"cxx . . $ {f}(ab).Hit#"
        _occ(d, fn, [0, 4, 8], 1, [0, 0, 9, 1])
        _occ(d, hit, [3, 9, 12], 1, [3, 2, 6, 3])
        _occ(d, hit + "lane.", [4, 8, 12], 1)
    g = read_graph(idx, project="demo")
    for key in g.symbols:
        seen, k = set(), key
        while k:
            assert k not in seen, f"{key} is its own ancestor"
            seen.add(k)
            k = g.symbols[k].parent_key
    assert g.symbols["cxx . . $ main(ab).Hit#"].parent_key == "cxx . . $ main(ab)."
    assert g.symbols["cxx . . $ chain_main(ab).Hit#"].parent_key == "cxx . . $ chain_main(ab)."
    assert g.symbols["cxx . . $ main(ab).Hit#lane."].parent_key.endswith("Hit#")


def test_one_line_nesting_keeps_its_owner():
    idx = scip_pb2.Index()
    d = idx.documents.add(); d.relative_path = "a.cpp"; d.language = "CPP"
    _occ(d, "cxx . . $ A#", [0, 7, 8], 1, [0, 0, 0, 30])
    _occ(d, "cxx . . $ A#B#", [0, 18, 19], 1, [0, 11, 0, 25])
    g = read_graph(idx, project="demo")
    assert g.symbols["cxx . . $ A#B#"].parent_key == "cxx . . $ A#"
    assert g.symbols["cxx . . $ A#"].parent_key is None
