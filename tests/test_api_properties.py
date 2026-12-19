"""The invariants `api.py` promises, checked over tables of inputs.

Table-driven rather than hypothesis-generated because hypothesis is not a dev
dependency here. The tables are deterministic (a seeded generator plus
hand-picked edge cases: empty, unicode, nested and generic .NET names,
duplicates, boundary limits), so a failure names the row that broke.

The subprocess tests drive a real child process (`sys.executable`), not a stub:
`_run` is a system boundary and a stub cannot disagree with `subprocess` about
what a timeout or an unstartable command looks like.
"""

from __future__ import annotations

import itertools
import os
import random
import sys
from pathlib import Path

import pytest

from tmodloader_mcp import api

# ---- the tables -------------------------------------------------------------

#: Real .NET name forms: a plain field, a method with parameters, a nested
#: type and a member of one, a generic type and a member of one, a nested type
#: of a generic type, unicode, and a method whose parameter types carry dots.
_EDGE_ROWS = (
    ("Terraria.Main.raining", "field", "System.Boolean"),
    ("Terraria.Main.StopRain()", "method", "System.Void"),
    ("Terraria.NPC+HitInfo", "type", "struct"),
    ("Terraria.NPC+HitInfo.Damage", "field", "System.Int32"),
    ("Terraria.ModLoader.ModType`2", "type", "class"),
    ("Terraria.ModLoader.ModType`2.Mod", "property", "Terraria.ModLoader.Mod"),
    ("Terraria.Outer`1+Inner", "type", "class"),
    ("Terraria.Ünïcødé.naïve", "field", "System.String"),
    (
        (
            "Terraria.Player.QuickSpawnItem(Terraria.DataStructures.IEntitySource "
            "source, System.Int32 item)"
        ),
        "method",
        "System.Int32",
    ),
    ("Terraria.Main", "type", "class"),
)

_WORDS = ("rain", "Main", "hit", "Info", "Item", "spawn", "NPC", "x", "ü", "Rain")


def _random_rows(seed: int, count: int) -> list[tuple[str, str, str]]:
    rng = random.Random(seed)
    rows = []
    for _ in range(count):
        depth = rng.randint(1, 4)
        owner = ".".join(rng.choice(_WORDS) for _ in range(depth))
        sep = rng.choice((".", "+"))
        name = "".join(rng.choice(_WORDS) for _ in range(rng.randint(1, 3)))
        kind = rng.choice(api.KINDS)
        path = f"Terraria.{owner}{sep}{name}"
        if kind == "method":
            path += f"(System.{rng.choice(_WORDS)} a)"
        rows.append((path, kind, f"System.{rng.choice(_WORDS)}"))
    return rows


#: Edge rows, the edge rows twice (duplicates), and seeded random tables.
_TABLES = [
    pytest.param(list(_EDGE_ROWS), id="edge"),
    pytest.param(list(_EDGE_ROWS) * 2, id="duplicates"),
    *(pytest.param(_random_rows(seed, 60), id=f"seed{seed}") for seed in range(8)),
]

_QUERIES = ("rain", "RAIN", " hit ", "info", "Main", "ü", "System", "(", "+", "x")


def _index(rows) -> str:
    return "\n".join("\t".join(row) for row in rows)


def _members(rows) -> list[api.Member]:
    return [api.Member(*row) for row in rows]


def _rank(member: api.Member, needle: str) -> int | None:
    """The documented ranking, restated independently of `search`."""
    if member.name.lower() == needle:
        return 0
    if needle in member.name.lower():
        return 1
    if needle in member.path.lower():
        return 2
    if needle in member.type.lower():
        return 3
    return None


# ---- parse ------------------------------------------------------------------


@pytest.mark.parametrize("rows", _TABLES)
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("trailing", ["", "\n"])
def test_parse_round_trips_every_well_formed_row(rows, newline, trailing):
    """What the indexer wrote is what comes back, in order, for either line
    ending and with or without a final newline."""
    text = newline.join("\t".join(row) for row in rows) + trailing.replace(
        "\n", newline
    )

    assert api.parse(text) == _members(rows)


@pytest.mark.parametrize(
    "junk",
    [
        "",
        "no tabs at all",
        "one\ttab",
        "four\tfields\tare\ttoo many",
        "\t",
        "Terraria.A Terraria.B\ttype",  # two fields once U+2028 is kept
        "\x85\x0c\x0b\x1c",
    ],
)
def test_parse_skips_a_malformed_line_and_keeps_its_neighbours(junk):
    """One bad line costs that line and nothing else."""
    rows = list(_EDGE_ROWS)
    text = _index(rows[:3]) + "\n" + junk + "\n" + _index(rows[3:])

    assert api.parse(text) == _members(rows)


def test_parse_of_nothing_is_nothing():
    assert api.parse("") == []
    assert api.parse("\n\n\r\n") == []


# ---- Member.name ------------------------------------------------------------


@pytest.mark.parametrize("rows", _TABLES)
def test_the_short_name_is_the_last_segment_of_the_path(rows):
    """No namespace, no owner type, no parameter list - and still a suffix of
    the path's head, so it is a piece of what the index said and not an
    invention."""
    for member in _members(rows):
        head = member.path.split("(", 1)[0]

        assert member.name, member.path
        assert not set(member.name) & {".", "+", "("}, member.path
        assert head.endswith(member.name), member.path


@pytest.mark.parametrize(
    ("path", "name"),
    [
        ("Terraria.Main", "Main"),
        ("Main", "Main"),
        ("Terraria.Main.StopRain()", "StopRain"),
        ("Terraria.NPC+HitInfo", "HitInfo"),
        ("Terraria.NPC+HitInfo.Damage", "Damage"),
        ("Terraria.Outer`1+Inner", "Inner"),
        ("Terraria.Player.Give(Terraria.A.B c, Terraria.D+E f)", "Give"),
    ],
)
def test_the_short_name_table(path, name):
    assert api.Member(path, "field", "X").name == name


# ---- search -----------------------------------------------------------------


@pytest.mark.parametrize("rows", _TABLES)
@pytest.mark.parametrize("query", _QUERIES)
def test_search_returns_exactly_the_ranked_matches_in_order(rows, query):
    """THE MAIN INVARIANT. Every result matches; every match is returned (with
    a limit that cannot bite); the order is rank, then path length, then path.
    """
    members = _members(rows)
    needle = query.strip().lower()

    found = api.search(members, query, limit=len(members) + 1)

    expected = sorted(
        (m for m in members if _rank(m, needle) is not None),
        key=lambda m: (_rank(m, needle), len(m.path), m.path),
    )
    assert found == expected


@pytest.mark.parametrize("rows", _TABLES)
@pytest.mark.parametrize("query", ("rain", "Main", "info"))
def test_search_does_not_depend_on_index_order(rows, query):
    """The assembly's member order is not the caller's business. Reversed and
    shuffled indexes answer identically."""
    members = _members(rows)
    shuffled = members[:]
    random.Random(0).shuffle(shuffled)

    want = api.search(members, query)
    assert api.search(members[::-1], query) == want
    assert api.search(shuffled, query) == want


@pytest.mark.parametrize("rows", _TABLES)
@pytest.mark.parametrize("query", _QUERIES)
def test_search_ignores_case_and_surrounding_space(rows, query):
    members = _members(rows)
    want = api.search(members, query)

    assert api.search(members, query.upper()) == want
    assert api.search(members, query.lower()) == want
    assert api.search(members, f"  {query}\t") == want


@pytest.mark.parametrize("rows", _TABLES)
@pytest.mark.parametrize("query", ("rain", "Main", "x"))
def test_a_smaller_limit_is_a_prefix_of_a_larger_one(rows, query):
    """The limit truncates the ranking; it never reorders it."""
    members = _members(rows)
    full = api.search(members, query, limit=len(members) + 1)

    for limit in range(len(full) + 2):
        assert api.search(members, query, limit=limit) == full[:limit]


@pytest.mark.parametrize("rows", _TABLES)
@pytest.mark.parametrize("kind", api.KINDS)
def test_a_kind_filter_is_the_unfiltered_answer_restricted_to_that_kind(rows, kind):
    members = _members(rows)
    every = api.search(members, "a", limit=len(members) + 1)
    narrowed = api.search(members, "a", kind=kind, limit=len(members) + 1)

    assert narrowed == [m for m in every if m.kind == kind]


@pytest.mark.parametrize("limit", [-1, -2, -(10**9)])
def test_every_negative_limit_is_refused(limit):
    members = _members(_EDGE_ROWS)
    with pytest.raises(ValueError, match="limit must be 0 or more"):
        api.search(members, "rain", limit=limit)

    # POSITIVE CONTROL: the boundary itself, and well past the index size.
    assert api.search(members, "rain", limit=0) == []
    assert api.search(members, "rain", limit=10**9)


@pytest.mark.parametrize("kind", ["", "Field", "fields", "types", "event", " field"])
def test_every_kind_outside_the_column_is_refused(kind):
    members = _members(_EDGE_ROWS)
    with pytest.raises(ValueError, match="is not one of"):
        api.search(members, "rain", kind=kind)

    # POSITIVE CONTROL: each real kind is accepted.
    for real in api.KINDS:
        api.search(members, "rain", kind=real)


@pytest.mark.parametrize("query", ["", " ", "\t", "\n", "　"])
def test_every_blank_query_is_refused(query):
    members = _members(_EDGE_ROWS)
    with pytest.raises(ValueError, match="something to look for"):
        api.search(members, query)

    # POSITIVE CONTROL: a real query over the same members answers.
    assert api.search(members, "rain")


def test_searching_an_empty_index_finds_nothing():
    assert api.search([], "rain") == []


# ---- the cache path ---------------------------------------------------------


class _Cfg:
    def __init__(self, dll: Path) -> None:
        self.tml_dll = dll


@pytest.mark.parametrize("xdg", [None, "", "rel", "./rel", "~/cache", "/abs/cache"])
@pytest.mark.parametrize("dll_bytes", [None, b"", b"x", b"x" * 4096])
def test_the_cache_path_is_always_absolute_and_in_its_own_folder(
    tmp_path, monkeypatch, xdg, dll_bytes
):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    if xdg is None:
        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    else:
        monkeypatch.setenv("XDG_CACHE_HOME", xdg)

    dll = tmp_path / "tModLoader.dll"
    if dll_bytes is not None:
        dll.write_bytes(dll_bytes)

    path = api.index_path_for(_Cfg(dll))

    assert path.is_absolute()
    assert path.parent.name == "tmodloader-mcp"
    assert path.name.startswith("api-") and path.name.endswith(".txt")
    expected_root = Path(xdg) if xdg == "/abs/cache" else tmp_path / "home" / ".cache"
    assert path.parent.parent == expected_root
    if dll_bytes is None:
        assert path.name == "api-absent.txt"
    else:
        assert path.name.startswith(f"api-{len(dll_bytes)}-")


def test_a_directory_where_the_dll_should_be_is_absent(tmp_path, monkeypatch):
    """A folder named tModLoader.dll is not an assembly to index."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    dll = tmp_path / "tModLoader.dll"
    dll.mkdir()

    assert api.index_path_for(_Cfg(dll)).name == "api-absent.txt"
    with pytest.raises(api.ApiError, match="TMODLOADER_DIR"):
        api.ensure_index(_Cfg(dll))


# ---- ensure_index's other refusals and steps ----------------------------------


@pytest.fixture
def install(tmp_path, monkeypatch):
    """A fake DLL, a private cache, and an indexer tree under tmp_path (the
    module finds the indexer relative to its own file)."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    dll = tmp_path / "game" / "tModLoader.dll"
    dll.parent.mkdir()
    dll.write_bytes(b"not really a dll")

    package = tmp_path / "repo" / "src" / "tmodloader_mcp"
    package.mkdir(parents=True)
    monkeypatch.setattr(api, "__file__", str(package / "api.py"))
    tool = tmp_path / "repo" / "tools" / "ApiIndex"
    return _Cfg(dll), tool


def test_a_missing_indexer_is_refused_by_name(install, monkeypatch):
    cfg, tool = install
    monkeypatch.setattr(api, "_dotnet", lambda: "/fake/dotnet")
    with pytest.raises(api.ApiError, match="indexer is missing"):
        api.ensure_index(cfg)

    # POSITIVE CONTROL: with the project there it gets past that refusal.
    tool.mkdir(parents=True)
    (tool / "ApiIndex.csproj").write_text("<Project/>")
    calls = []

    def records(command, *, timeout, what):
        calls.append(what)
        if what == "indexing the API":
            Path(command[-1]).write_text("Terraria.Main\ttype\tclass\n")

    monkeypatch.setattr(api, "_run", records)
    api.ensure_index(cfg)
    assert calls == ["building the API indexer", "indexing the API"]


def test_an_installed_package_builds_the_indexer_it_ships(install, monkeypatch):
    """An installed wheel carries the indexer inside the package, and there is
    no tools/ApiIndex above it. Looking only there made every installed
    api_search refuse with "the indexer is missing"."""
    cfg, checkout_tool = install
    package = Path(api.__file__).parent
    monkeypatch.setattr(api, "_dotnet", lambda: "/fake/dotnet")
    built = []

    def records(command, *, timeout, what):
        if what == "building the API indexer":
            built.append(command[2])
        else:
            Path(command[-1]).write_text("Terraria.Main\ttype\tclass\n")

    monkeypatch.setattr(api, "_run", records)

    # POSITIVE CONTROL: a checkout builds the project at tools/ApiIndex.
    checkout_tool.mkdir(parents=True)
    (checkout_tool / "ApiIndex.csproj").write_text("<Project/>")
    api.ensure_index(cfg)
    assert built == [str(checkout_tool)]

    # The installed layout: the project shipped beside api.py is the one built.
    shipped = package / "ApiIndex"
    shipped.mkdir()
    (shipped / "ApiIndex.csproj").write_text("<Project/>")
    api.index_path_for(cfg).unlink()
    built.clear()
    api.ensure_index(cfg)
    assert built == [str(shipped)]


def test_an_already_built_indexer_is_not_rebuilt(install, monkeypatch):
    cfg, tool = install
    (tool / "bin" / "Debug" / "net8.0").mkdir(parents=True)
    (tool / "ApiIndex.csproj").write_text("<Project/>")
    (tool / "bin" / "Debug" / "net8.0" / "ApiIndex.dll").write_bytes(b"built")
    monkeypatch.setattr(api, "_dotnet", lambda: "/fake/dotnet")
    commands = []

    def records(command, *, timeout, what):
        commands.append((what, command, timeout))
        Path(command[-1]).write_text("Terraria.Main\ttype\tclass\n")

    monkeypatch.setattr(api, "_run", records)
    cached = api.ensure_index(cfg, timeout=7.0)

    assert [c[0] for c in commands] == ["indexing the API"]
    _, command, timeout = commands[0]
    assert command[:3] == [
        "/fake/dotnet",
        str(tool / "bin" / "Debug" / "net8.0" / "ApiIndex.dll"),
        str(cfg.tml_dll),
    ]
    assert Path(command[3]).name.endswith(f".{os.getpid()}.partial")
    assert timeout == 7.0

    # A second call is served from the cache and runs nothing at all.
    commands.clear()
    assert api.ensure_index(cfg) == cached
    assert commands == []


@pytest.mark.parametrize("written", [None, ""])
def test_an_indexer_that_writes_nothing_is_refused(install, monkeypatch, written):
    cfg, tool = install
    tool.mkdir(parents=True)
    (tool / "ApiIndex.csproj").write_text("<Project/>")
    monkeypatch.setattr(api, "_dotnet", lambda: "/fake/dotnet")

    def silent(command, *, timeout, what):
        if what == "indexing the API" and written is not None:
            Path(command[-1]).write_text(written)

    monkeypatch.setattr(api, "_run", silent)
    cached = api.index_path_for(cfg)
    with pytest.raises(api.ApiError, match="wrote nothing"):
        api.ensure_index(cfg)

    assert not cached.exists()
    assert not list(cached.parent.glob("*.partial"))


def test_an_empty_cached_index_is_rebuilt_rather_than_served(install, monkeypatch):
    cfg, tool = install
    tool.mkdir(parents=True)
    (tool / "ApiIndex.csproj").write_text("<Project/>")
    cached = api.index_path_for(cfg)
    cached.parent.mkdir(parents=True)
    cached.write_text("")
    monkeypatch.setattr(api, "_dotnet", lambda: "/fake/dotnet")

    def writes(command, *, timeout, what):
        if what == "indexing the API":
            Path(command[-1]).write_text("Terraria.Main\ttype\tclass\n")

    monkeypatch.setattr(api, "_run", writes)

    assert api.ensure_index(cfg).read_text() == "Terraria.Main\ttype\tclass\n"


# ---- _dotnet ----------------------------------------------------------------


def test_dotnet_on_path_wins_over_the_home_install(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    on_path = bin_dir / "dotnet"
    on_path.write_text("#!/bin/sh\n")
    on_path.chmod(0o755)
    home_sdk = tmp_path / "home" / ".dotnet" / "dotnet"
    home_sdk.parent.mkdir(parents=True)
    home_sdk.write_text("#!/bin/sh\n")
    home_sdk.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    assert api._dotnet() == str(on_path)

    # POSITIVE CONTROL for the fallback: off PATH, the home install answers.
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))
    assert api._dotnet() == str(home_sdk)

    # And with neither, the refusal says what to install.
    home_sdk.unlink()
    with pytest.raises(api.ApiError, match="Install the .NET 8 SDK"):
        api._dotnet()


# ---- _run, against a real child process --------------------------------------


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def test_run_returns_quietly_on_success():
    assert api._run(_py("print('fine')"), timeout=60, what="a step") is None


@pytest.mark.parametrize("code", [1, 2, 255])
def test_run_reports_the_exit_code_and_both_streams(code):
    script = (
        "import sys; print('to stdout'); print('to stderr', file=sys.stderr); "
        f"sys.exit({code})"
    )
    with pytest.raises(api.ApiError) as raised:
        api._run(_py(script), timeout=60, what="a step")

    message = str(raised.value)
    assert message.startswith(f"a step failed ({code}):\n")
    assert "to stdout" in message and "to stderr" in message


def test_run_keeps_only_the_tail_of_a_long_failure():
    """The last 2000 characters: the end of a build log is where the error is."""
    script = "import sys; sys.stdout.write('a' * 5000 + 'THE END'); sys.exit(1)"
    with pytest.raises(api.ApiError) as raised:
        api._run(_py(script), timeout=60, what="a step")

    body = str(raised.value).split(":\n", 1)[1]
    assert len(body) == 2000
    assert body.endswith("THE END")


def test_run_turns_a_timeout_into_a_refusal():
    with pytest.raises(api.ApiError, match=r"a step did not finish within 1s"):
        api._run(_py("import time; time.sleep(30)"), timeout=1, what="a step")


@pytest.mark.parametrize("missing", ["/definitely/not/a/program", "not-a-real-cmd-x9"])
def test_run_turns_an_unstartable_command_into_a_refusal(tmp_path, missing):
    with pytest.raises(api.ApiError, match="a step could not start"):
        api._run([missing], timeout=60, what="a step")

    # POSITIVE CONTROL: the same call shape with a real program runs.
    api._run(_py("pass"), timeout=60, what="a step")


@pytest.mark.parametrize(
    "payload", [b"\xff", b"\xc3", b"\xed\xa0\x80", b"ok \xe2\x82", b"\x00\xfe"]
)
def test_run_never_leaks_a_decode_error(payload):
    for exit_code, raises in itertools.product((0, 1), (False, True)):
        script = (
            f"import sys; sys.stdout.buffer.write({payload!r}); "
            f"sys.stderr.buffer.write({payload!r}); sys.exit({exit_code})"
        )
        if exit_code:
            with pytest.raises(api.ApiError, match=r"failed \(1\)"):
                api._run(_py(script), timeout=60, what="a step")
        else:
            api._run(_py(script), timeout=60, what="a step")
