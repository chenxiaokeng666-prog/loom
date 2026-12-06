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
        if name == "Foo":  # a suffix match: a function and the lambda inside it
            rows = FUNCS[:2]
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
    # innermost (lambda) first, then bar's parser row: bar has two overloads in each
    # tier, so it keeps its own identity and carries both compiler ids
    assert got == [
        ("DB::Foo::bar::$lambda", "treesitter", 20, 25, "<body b>"),
        ("DB::Foo::bar", "treesitter", 10, 40, "<body a>"),
    ]
    assert fake.by_name == [] and fake.fuzzy == []
    assert out.candidates == []
    # the enclosing function is the lambda's context, not a second answer to choose from
    assert out.ambiguous is False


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
        ("DB::Foo::bar", "e", 80, 90)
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


def test_a_name_that_matches_a_function_and_a_definition_inside_it_is_ambiguous(monkeypatch):
    """Only a `path:line` answer serves the definitions around the line as its context."""
    _settings(monkeypatch)
    out, _ = _run("Foo")
    assert {u.symbol for u in out.definitions} == {"DB::Foo::bar", "DB::Foo::bar::$lambda"}
    assert out.ambiguous is True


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
    # route and package directories spell parameters, groups and scopes in their names
    route = "web/pages/api/[orgId]/(admin)/index.ts"
    assert _parse_location(f"{route}:32") == (route, 32)
    assert _parse_location("packages/@app/core/x.ts:4") == ("packages/@app/core/x.ts", 4)


def _at(rows: list[dict[str, Any]], line: int) -> list[dict[str, Any]]:
    from server.code.app.symbol.resolve import _symbols_at_location

    class _Rows:
        async def functions_for_paths(self, org, ns, paths, **_kw):
            return [r for r in rows if r["path"] in paths]

    return asyncio.run(_symbols_at_location(_Rows(), "o", "n", "app/jobs.cc", line))


def _shape(found: list[dict[str, Any]]) -> list[tuple[str, str, int, int, Any]]:
    return [
        (r["qualified_name"], r["tier"], r["start_line"], r["end_line"], r.get("tier_ids"))
        for r in found
    ]


def _fn(sid: str, name: str, tier: str, start: int, end: int, commit: str) -> dict[str, Any]:
    return {
        "symbol_id": sid,
        "qualified_name": f"app::{name}",
        "name": name.rsplit("::", 1)[-1],
        "signature": "",
        "path": "app/jobs.cc",
        "start_line": start,
        "end_line": end,
        "tier": tier,
        "kind": "function",
        "extent_commit": commit,
    }


def test_the_compiler_row_of_another_commit_joins_its_only_parser_twin():
    """It keeps the compiler identity, whose call edges it carries, with the parser's
    extent and commit, so the body is read at the parser's commit."""
    rows = [
        {**_fn("p1", "flush", "treesitter", 40, 70, "new"), "signature": "void flush()"},
        {**_fn("c1", "flush", "scip", 44, 44, "old"), "signature": "(scip:0a1b)"},
    ]
    (joined,) = _at(rows, 60)
    assert _shape([joined]) == [("app::flush", "scip", 40, 70, ["c1", "p1"])]
    assert (joined["symbol_id"], joined["extent_commit"]) == ("c1", "new")
    assert joined["signature"] == "void flush()"


def test_a_template_member_and_a_file_local_name_join_across_the_tiers_spellings():
    rows = [
        _fn("p1", "Queue<T>::push", "treesitter", 10, 30, "new"),
        _fn("c1", "Queue::push", "scip", 12, 12, "old"),
        _fn("p2", "Reader::open", "treesitter", 40, 50, "new"),
        {
            **_fn("c2", "Reader::open", "scip", 40, 40, "old"),
            "qualified_name": "app::$anonymous_namespace_app/jobs.cc::Reader::open",
        },
    ]
    assert [r["tier_ids"] for r in _at(rows, 20)] == [["c1", "p1"]]
    assert [r["tier_ids"] for r in _at(rows, 45)] == [["c2", "p2"]]


def test_the_spaceship_operator_is_a_name_not_a_template_argument_list():
    from server.code.app.symbol.resolve import _definition_key

    assert _definition_key({"qualified_name": "app::Map<K, V<int>>::find"}) == "app::Map::find"
    assert _definition_key({"qualified_name": "app::Key::operator<=>"}) == "app::Key::operator<=>"


def test_a_file_local_call_operator_joins_across_the_tiers_spellings():
    """The anonymous namespace is dropped without cutting the name at its parentheses."""
    rows = [
        _fn("p", "Less::operator()", "treesitter", 10, 20, "new"),
        {
            **_fn("c", "Less::operator()", "scip", 10, 10, "old"),
            "qualified_name": "app::$anonymous_namespace_app/jobs.cc::Less::operator()",
        },
    ]
    assert [r["tier_ids"] for r in _at(rows, 15)] == [["c", "p"]]


def test_overloads_keep_the_parser_identity_and_carry_every_compiler_id():
    """The compiler saw `flush()` at 10 and `flush(int)` at 45; since then lines were
    added above both, or one overload was replaced by another. Line numbers cannot tell
    which compiler row is which, so the line answers with the parser row and the
    overloads' compiler ids, which a lookup by name reaches too."""
    compilers = [
        _fn("c1", "flush", "scip", 10, 10, "old"),
        _fn("c2", "flush", "scip", 45, 45, "old"),
    ]
    rows = [
        *compilers,
        _fn("p1", "flush", "treesitter", 20, 50, "new"),
        _fn("p2", "flush", "treesitter", 55, 65, "new"),
    ]
    assert _shape(_at(rows, 45)) == [("app::flush", "treesitter", 20, 50, ["p1", "c1", "c2"])]
    assert _shape(_at(rows, 60)) == [("app::flush", "treesitter", 55, 65, ["p2", "c1", "c2"])]


def test_a_definition_moved_past_another_keeps_its_own_compiler_row():
    """`B::size` moved above `A::size` since the compiler ran: each parser row still
    takes the compiler row of its own qualified name."""
    rows = [
        _fn("ca", "A::size", "scip", 10, 10, "old"),
        _fn("cb", "B::size", "scip", 40, 40, "old"),
        _fn("pb", "B::size", "treesitter", 10, 20, "new"),
        _fn("pa", "A::size", "treesitter", 40, 50, "new"),
    ]
    assert _shape(_at(rows, 15)) == [("app::B::size", "scip", 10, 20, ["cb", "pb"])]
    assert _shape(_at(rows, 45)) == [("app::A::size", "scip", 40, 50, ["ca", "pa"])]


def test_a_compiler_row_of_another_revision_does_not_claim_the_line():
    """The compiler indexed an older revision, where `drain` started at line 12; the
    parser's read of the live file has `enqueue` there, and line 35 is now blank."""
    rows = [
        _fn("p1", "enqueue", "treesitter", 12, 20, "new"),
        _fn("c1", "drain", "scip", 12, 12, "old"),
        _fn("c2", "enqueue", "scip", 4, 4, "old"),
        _fn("c3", "gone", "scip", 35, 35, "old"),
        _fn("p2", "drain", "treesitter", 22, 30, "new"),
    ]
    assert _shape(_at(rows, 12)) == [("app::enqueue", "scip", 12, 20, ["c2", "p1"])]
    assert _shape(_at(rows, 25)) == [("app::drain", "scip", 22, 30, ["c1", "p2"])]
    assert _at(rows, 35) == []


def test_parser_rows_of_several_commits_still_own_their_lines():
    """Ingest keeps an unchanged definition's row, and its commit, so one file's parser
    rows carry several commits; a compiler row of either commit lends to its own."""
    rows = [
        _fn("p1", "enqueue", "treesitter", 12, 20, "a"),
        _fn("p2", "drain", "treesitter", 22, 30, "c"),
        _fn("c1", "enqueue", "scip", 14, 14, "c"),
        _fn("c2", "drain", "scip", 9, 9, "a"),
    ]
    assert _shape(_at(rows, 15)) == [("app::enqueue", "scip", 12, 20, ["c1", "p1"])]
    assert _shape(_at(rows, 25)) == [("app::drain", "scip", 22, 30, ["c2", "p2"])]


def test_a_compiler_row_the_parser_does_not_hold_owns_a_line_only_without_parser_rows():
    """Its one-line span is its definition's name, which in a parsed file may have moved
    since the compiler ran; in a file the parser does not read, it is the only row."""
    rows = [
        _fn("p1", "enqueue", "treesitter", 12, 20, "new"),
        _fn("c1", "generated", "scip", 12, 12, "new"),
        _fn("c2", "generated_too", "scip", 30, 30, "new"),
    ]
    assert [r["symbol_id"] for r in _at(rows, 12)] == ["p1"]
    assert _at(rows, 30) == []
    assert _shape(_at(rows[1:], 30)) == [("app::generated_too", "scip", 30, 30, None)]


def test_rows_the_store_joined_by_a_shared_id_own_their_lines():
    """Both tiers can hash a definition to one id (a function without parameters); at
    one commit `_prefer_scip` keeps the compiler row with the parser's extent and the
    shared id in `tier_ids`. It owns its lines, and the file still counts as parsed, so a
    stale compiler row of another function, with a span or without, claims none."""
    from server.code.store.index.symbol_rank import _prefer_scip

    rows = _prefer_scip(
        [
            _fn("x", "reset", "treesitter", 10, 30, "c"),
            _fn("x", "reset", "scip", 10, 10, "c"),
            _fn("g", "gone", "scip", 40, 40, "b"),
            _fn("s", "split", "scip", 12, 18, "b"),
        ]
    )
    assert _shape(_at(rows, 15)) == [("app::reset", "scip", 10, 30, ["x"])]
    assert _at(rows, 40) == []
    with_parser_row = [*rows, _fn("o", "other", "treesitter", 50, 60, "c")]
    assert _shape(_at(with_parser_row, 20)) == [("app::reset", "scip", 10, 30, ["x"])]


def test_a_shared_id_across_commits_is_listed_once():
    rows = [_fn("x", "reset", "treesitter", 10, 30, "c"), _fn("x", "reset", "scip", 10, 10, "b")]
    assert _shape(_at(rows, 20)) == [("app::reset", "scip", 10, 30, ["x"])]
    overload = _fn("y", "reset", "scip", 40, 40, "b")
    assert _shape(_at([*rows, overload], 20)) == [("app::reset", "treesitter", 10, 30, ["x", "y"])]


def test_a_compiler_row_with_a_span_of_another_revision_claims_no_line():
    """Some converters write a definition's span, which may describe an older file: a
    function renamed since keeps its old compiler row, at the same span or a narrower
    one, and the line still answers the parser's definition alone. A compiler row of the
    parser row's name is its twin wherever its span sits."""
    load = _fn("p1", "load", "treesitter", 50, 60, "new")
    for start, end in ((50, 60), (52, 58)):
        renamed = _fn("c1", "read", "scip", start, end, "old")
        assert _shape(_at([load, renamed], 55)) == [("app::load", "treesitter", 50, 60, None)]
    moved = _fn("c2", "load", "scip", 10, 20, "old")
    assert _shape(_at([load, moved], 55)) == [("app::load", "scip", 50, 60, ["c2", "p1"])]
    assert _at([load, moved], 15) == []
    assert _shape(_at([moved], 15)) == [("app::load", "scip", 10, 20, None)]


def test_an_enclosing_definition_is_context_and_overloads_stay_alternatives():
    from server.code.api.models_symbol import CodeSymbolInput
    from server.code.app.symbol.symbol import _alternatives
    from server.code.domain.units import CodeUnit

    def unit(symbol, start, end, signature="", path="jobs/publish.py"):
        return CodeUnit(
            unit_id=f"{symbol}{signature}",
            path=path,
            start_line=start,
            end_line=end,
            symbol=symbol,
            signature=signature,
        )

    def at_line(units):
        return _alternatives(CodeSymbolInput(name="jobs/publish.py:80"), units)

    outer, inner = unit("jobs.publish::publish", 78, 86), unit("jobs.publish::publish::run", 79, 84)
    assert at_line([inner, outer]) == {("jobs.publish::publish::run", "")}
    elsewhere = unit("jobs.publish::publish", 78, 86, path="jobs/other.py")
    assert len(at_line([inner, elsewhere])) == 2
    overloads = [unit("app::get", 10, 20, "(int)"), unit("app::get", 10, 20, "(str)")]
    assert len(at_line(overloads)) == 2
