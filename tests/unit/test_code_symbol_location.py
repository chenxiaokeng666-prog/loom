"""code.symbol accepts `path:line`: a grep hit or review comment resolves to
the innermost function containing the line, body included, in one call."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

from server.settings import settings

FUNCS = [
    {
        "symbol_id": "a",
        "qualified_name": "DB::Foo::bar",
        "name": "bar",
        "signature": "void bar(int)",
        "path": "src/Foo.cpp",
        "start_line": 10,
        "end_line": 40,
        "tier": "treesitter",
        "kind": "method",
    },
    {
        "symbol_id": "b",
        "qualified_name": "DB::Foo::bar::$lambda",
        "name": "$lambda",
        "signature": "",
        "path": "src/Foo.cpp",
        "start_line": 20,
        "end_line": 25,
        "tier": "treesitter",
        "kind": "function",
    },
    {
        "symbol_id": "d",
        "qualified_name": "DB::Foo::qux",
        "name": "qux",
        "signature": "int qux()",
        "path": "src/Foo.cpp",
        "start_line": 60,
        "end_line": 70,
        "tier": "treesitter",
        "kind": "method",
    },
]
# the compiler row for bar: single-line span (scip-clang emits no enclosing_range)
SCIP_BAR = {
    "symbol_id": "a2",
    "qualified_name": "DB::Foo::bar",
    "name": "bar",
    "signature": "void bar(int)",
    "path": "src/Foo.cpp",
    "start_line": 10,
    "end_line": 10,
    "tier": "scip",
    "kind": "method",
}
# another overload of bar in the same file, both tiers, and a declaration in the header
OVERLOAD = [
    {
        "symbol_id": "e",
        "qualified_name": "DB::Foo::bar",
        "name": "bar",
        "signature": "void bar()",
        "path": "src/Foo.cpp",
        "start_line": 80,
        "end_line": 90,
        "tier": "treesitter",
        "kind": "method",
    },
    {
        "symbol_id": "e2",
        "qualified_name": "DB::Foo::bar",
        "name": "bar",
        "signature": "",
        "path": "src/Foo.cpp",
        "start_line": 80,
        "end_line": 80,
        "tier": "scip",
        "kind": "method",
    },
]
HEADER_BAR = {**SCIP_BAR, "symbol_id": "h", "path": "src/Foo.h", "start_line": 5, "end_line": 5}


class _FakeRepo:
    def __init__(self) -> None:
        self.by_name: list[str] = []
        self.fuzzy: list[str] = []

    async def functions_for_paths(self, org, ns, paths, *, limit=400, **_kw):
        # both tiers, uncollapsed: the compiler rows were indexed at another commit
        rows = [*FUNCS, SCIP_BAR, *OVERLOAD]
        return [
            {**r, "extent_commit": "old" if r["tier"] == "scip" else "new"}
            for r in rows
            if r["path"] in paths
        ]

    async def symbols_by_name(self, org, ns, name, limit=10):
        self.by_name.append(name)
        rows = [r for r in [*FUNCS, *OVERLOAD] if r["qualified_name"] == name]
        if name == "DB::Foo::bar":
            rows = [SCIP_BAR, HEADER_BAR, *rows]
        return rows

    async def symbols_fuzzy(self, org, ns, needle, *, limit=25):
        self.fuzzy.append(needle)
        return []

    async def symbols_by_ids(self, org, ns, ids):
        return [r for r in FUNCS if r["symbol_id"] in ids]


def _run(name: str) -> tuple[Any, _FakeRepo]:
    from server.code.api.models_symbol import CodeSymbolInput
    from server.code.app.symbol import outline
    from server.code.app.symbol import symbol as h

    fake = _FakeRepo()

    async def body(repo, org, ns, sym):
        return f"<body {sym['symbol_id']}>"

    async def go():
        with (
            patch.object(h, "CodeRepo", return_value=fake),
            patch.object(h, "symbol_body", new=body),
            patch.object(outline, "symbol_body", new=body),
            patch.object(h, "schedule_code_trace", new=lambda **k: None),
        ):
            return await h.handle_code_symbol(
                CodeSymbolInput(
                    name=name,
                    include_history=False,
                    include_examples=False,
                    include_lessons=False,
                )
            )

    return asyncio.run(go()), fake


def _settings(monkeypatch) -> None:
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_org", "o")
    monkeypatch.setattr(settings, "code_namespace", "n")


def test_path_line_resolves_innermost_function_with_body(monkeypatch):
    _settings(monkeypatch)
    out, fake = _run("./src/Foo.cpp:22")
    got = [(u.symbol, u.tier, u.start_line, u.end_line, u.body) for u in out.definitions]
    # innermost (lambda) first, then bar: its compiler row of another commit, the first
    # of the file's two, with the parser's extent
    assert got == [
        ("DB::Foo::bar::$lambda", "treesitter", 20, 25, "<body b>"),
        ("DB::Foo::bar", "scip", 10, 40, "<body a2>"),
    ]
    assert fake.by_name == [] and fake.fuzzy == []
    assert out.candidates == []


def test_path_line_inside_one_function_is_that_function_alone(monkeypatch):
    """The other overload in the file and the header declaration share the name but are
    not the code at the line, so the line does not read as ambiguous."""
    _settings(monkeypatch)
    out, _ = _run("src/Foo.cpp:30")
    assert [(u.symbol, u.start_line, u.end_line) for u in out.definitions] == [
        ("DB::Foo::bar", 10, 40)
    ]
    assert out.ambiguous is False
    out, _ = _run("src/Foo.cpp:85")
    assert [(u.symbol, u.unit_id, u.start_line, u.end_line) for u in out.definitions] == [
        ("DB::Foo::bar", "e2", 80, 90)
    ]
    assert out.ambiguous is False


def test_path_line_at_file_scope_lists_nearest_functions(monkeypatch):
    _settings(monkeypatch)
    out, fake = _run("src/Foo.cpp:50")
    assert out.definitions == []
    # line 50 is 10 from bar's end (40) and 10 from qux's start (60); the lambda is 25 away
    assert [c["qualified_name"] for c in out.candidates][:2] == ["DB::Foo::bar", "DB::Foo::qux"]
    assert out.candidates[0]["start_line"] == 10 and out.candidates[0]["end_line"] == 40
    assert fake.fuzzy == [], "location misses do not fall through to fuzzy name search"


def test_plain_names_still_take_the_name_path(monkeypatch):
    _settings(monkeypatch)
    out, fake = _run("DB::Foo::bar")
    assert fake.by_name == ["DB::Foo::bar"]
    assert {u.tier for u in out.definitions} == {"scip", "treesitter"}
    assert {u.path for u in out.definitions} == {"src/Foo.cpp", "src/Foo.h"}


def test_parse_location_rejects_symbol_shapes():
    from server.code.app.symbol.resolve import _parse_location

    assert _parse_location("src/Foo.cpp:12") == ("src/Foo.cpp", 12)
    assert _parse_location("./src/Foo.cpp:12") == ("src/Foo.cpp", 12)
    assert _parse_location("DB::Foo::bar") is None
    assert _parse_location("Foo:12") is None, "no extension -> not a location"
    assert _parse_location("src/Foo.cpp") is None


def _at(rows: list[dict[str, Any]], path: str, line: int) -> list[tuple[str, str, int, int]]:
    from server.code.app.symbol.resolve import _symbols_at_location

    class _Rows:
        async def functions_for_paths(self, org, ns, paths, **_kw):
            return [r for r in rows if r["path"] in paths]

    found = asyncio.run(_symbols_at_location(_Rows(), "o", "n", path, line))
    return [
        (r["name"], r["tier"], r["start_line"], r["end_line"], r.get("tier_ids")) for r in found
    ]


def _fn(sid: str, name: str, tier: str, start: int, end: int, commit: str) -> dict[str, Any]:
    return {
        "symbol_id": sid,
        "qualified_name": f"app::{name}",
        "name": name,
        "signature": "",
        "path": "app/jobs.cc",
        "start_line": start,
        "end_line": end,
        "tier": tier,
        "kind": "function",
        "extent_commit": commit,
    }


def test_a_compiler_row_of_another_revision_does_not_claim_the_line():
    """The compiler indexed an older revision, where `drain` started at line 12; the
    parser's read of the live file has `enqueue` there. Each compiler row still joins the
    parser row of its own name."""
    rows = [
        _fn("p1", "enqueue", "treesitter", 12, 20, "new"),
        _fn("c1", "drain", "scip", 12, 12, "old"),
        _fn("c2", "enqueue", "scip", 4, 4, "old"),
        _fn("p2", "drain", "treesitter", 22, 30, "new"),
    ]
    assert _at(rows, "app/jobs.cc", 12) == [("enqueue", "scip", 12, 20, ["c2", "p1"])]
    assert _at(rows, "app/jobs.cc", 25) == [("drain", "scip", 22, 30, ["c1", "p2"])]
    # one commit: both tiers describe the same revision, so neither row is dropped, and
    # rows `_prefer_scip` left apart are not joined
    same = [{**row, "extent_commit": "new"} for row in rows]
    assert [name for name, *_ in _at(same, "app/jobs.cc", 12)] == ["drain", "enqueue"]


def test_the_compiler_row_of_another_commit_joins_its_only_parser_twin():
    from server.code.app.symbol.resolve import _symbols_at_location

    rows = [
        _fn("p1", "flush", "treesitter", 40, 70, "new"),
        _fn("c1", "flush", "scip", 44, 44, "old"),
    ]
    assert _at(rows, "app/jobs.cc", 60) == [("flush", "scip", 40, 70, ["c1", "p1"])]

    class _Rows:
        async def functions_for_paths(self, org, ns, paths, **_kw):
            return rows

    (joined,) = asyncio.run(_symbols_at_location(_Rows(), "o", "n", "app/jobs.cc", 60))
    # the extent is the parser's, so the body is read at the parser's commit
    assert (joined["symbol_id"], joined["extent_commit"]) == ("c1", "new")


def test_overloads_that_moved_since_the_compiler_ran_join_their_own_compiler_rows():
    """The compiler saw `flush()` at 10 and `flush(int)` at 45; ten lines were added above
    both since, so the parser has them at 20-50 and 55-65. Line 45 is in `flush()` now,
    and each overload keeps its own compiler row."""
    rows = [
        _fn("c1", "flush", "scip", 10, 10, "old"),
        _fn("c2", "flush", "scip", 45, 45, "old"),
        _fn("p1", "flush", "treesitter", 20, 50, "new"),
        _fn("p2", "flush", "treesitter", 55, 65, "new"),
    ]
    assert _at(rows, "app/jobs.cc", 45) == [("flush", "scip", 20, 50, ["c1", "p1"])]
    assert _at(rows, "app/jobs.cc", 60) == [("flush", "scip", 55, 65, ["c2", "p2"])]
    # an overload added since the compiler ran: the name pairs no rows
    added = [*rows, _fn("p3", "flush", "treesitter", 70, 80, "new")]
    assert _at(added, "app/jobs.cc", 45) == [("flush", "treesitter", 20, 50, None)]
