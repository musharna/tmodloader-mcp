"""Error reporting audit: every refusal reachable from a public entry point.

WHAT THIS FILE CHECKS, AND THE ONE QUESTION EACH TEST ASKS

For an error path reachable from a tool: is the exception the type the MCP
boundary surfaces (`RuntimeError`/`ValueError` become a `ToolError` whose text
the model reads; anything else becomes `Error executing tool <name>` with the
reason kept server-side), does its message name the bad input, and does the
legitimate call beside it still succeed?

THE DISPATCHER IS REAL. Most tests here call `server.mcp.call_tool` /
`read_resource` in-process, the same code the SDK runs for a client request,
so the `ToolError` versus `UnexpectedToolError` split is the SDK's own, not a
belief about it. No server process is started and no game is spawned: the
"tModLoader" here is a temporary directory, and the two Windows tools a launch
or a build execute (`powershell.exe`, `dotnet.exe`) are tiny shell scripts that
are really executed.

THE `xfail(strict=True)` TESTS ARE BUGS. Each reproduces a defect found in this
audit and fails today for the reason in its `reason=`. (Five more were found
and have since been fixed; their tests stay, unmarked.) Strict, so a fix that
lands without removing the marker turns the suite red and the marker has to go.
No source module was edited by this audit; the fixes are left to the modules'
owners.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import zipfile
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import (
    ResourceError,
    ToolError,
    UnexpectedResourceError,
    UnexpectedToolError,
)

from tmodloader_mcp import api as api_mod
from tmodloader_mcp import build as build_mod
from tmodloader_mcp import captures as captures_mod
from tmodloader_mcp import config as config_mod
from tmodloader_mcp import logs as logs_mod
from tmodloader_mcp import saves as saves_mod
from tmodloader_mcp import server as server_mod
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.diag import Diag
from tmodloader_mcp.triggers import TriggerError, artifacts_for

# ---- a fake install, real files -------------------------------------------


def _script(path: Path, body: str) -> Path:
    """An executable shell script standing in for a Windows tool.

    Real execution, not a monkeypatched `subprocess`: the code under test
    builds the command line, spawns it and reads its exit status and output
    exactly as it would against the real `.exe`.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


def _install(root: Path, *, world: str | None = r"C:\T\Worlds\W.wld"):
    """A Config over a temporary tree, with a process query that reports no
    tModLoader running (a powershell stand-in that prints nothing, exit 0)."""
    tml = root / "game"
    save = root / "save"
    (tml / logs_mod.LOG_DIR).mkdir(parents=True)
    (save / "Worlds").mkdir(parents=True)
    (save / "Players").mkdir(parents=True)
    return config_mod.Config(
        tml_dir=tml,
        save_dir=save,
        mod_source=root / "src",
        mod_source_win=r"C:\src",
        mod_name="Yours",
        world_win=world,
        taskkill=_script(root / "bin" / "taskkill", "exit 0"),
        tasklist=_script(root / "bin" / "tasklist", "exit 0"),
        powershell=_script(root / "bin" / "powershell", "exit 0"),
    )


@pytest.fixture
def served(tmp_path, monkeypatch):
    """The server module wired to a fake install, with no session running."""
    cfg = _install(tmp_path)
    monkeypatch.setattr(server_mod, "_cfg", lambda: cfg)
    monkeypatch.setattr(server_mod, "_session", None)
    monkeypatch.setattr(server_mod, "_last_world", None)
    return cfg


def _call(name: str, arguments: dict):
    """One tool call through the SDK's own dispatcher, in-process."""
    return asyncio.run(server_mod.mcp.call_tool(name, arguments))


def _refusal(name: str, arguments: dict) -> str:
    """The text a client reads for an anticipated refusal.

    `UnexpectedToolError` subclasses `ToolError`, so catching the parent alone
    would accept a masked crash; the exact type is what separates "the model
    is told why" from "the model is told nothing".
    """
    with pytest.raises(ToolError) as refused:
        _call(name, arguments)
    assert type(refused.value) is ToolError, (
        f"{name} crashed instead of refusing - the client sees only "
        f"{str(refused.value)!r}, cause {refused.value.__cause__!r}"
    )
    return str(refused.value)


def _log(cfg, name: str, text: str) -> Path:
    path = logs_mod.directory(cfg.tml_dir) / name
    path.write_text(text)
    return path


# ==== correct error paths, pinned at the MCP boundary =======================


def test_log_since_names_a_negative_offset_and_reads_from_zero(served):
    _log(served, "client.log", "one\ntwo\n")

    assert _refusal("log_since", {"name": "client.log", "offset": -1}) == (
        "Error executing tool log_since: offset=-1 is not a position in a file"
    )

    # Positive control: the same log from offset 0, whole lines and the
    # resume point after them.
    got = _call("log_since", {"name": "client.log", "offset": 0}).structured_content
    assert got["lines"] == ["one", "two"]
    assert got["next_offset"] == 8
    assert got["restarted"] is False
    assert got["truncated"] is False


def test_logs_refuses_a_path_and_reports_an_absent_log_as_data(served):
    assert _refusal("logs", {"name": "../client.log"}) == (
        "Error executing tool logs: '../client.log' is not a log filename. "
        "Pass a name from `available`, such as client.log - never a path."
    )

    # Absent is an answer, not a refusal - the tool's own contract.
    absent = _call("logs", {"name": "server.log"}).structured_content
    assert absent["found"] is False
    assert absent["lines"] == []
    assert absent["note"] == (
        f"there is no 'server.log' in {logs_mod.directory(served.tml_dir)}. Present: []"
    )

    # Positive control: a present log is tailed.
    _log(served, "client.log", "a\nb\nc\n")
    present = _call("logs", {"name": "client.log", "lines": 2}).structured_content
    assert present["found"] is True
    assert present["lines"] == ["b", "c"]


def test_log_watch_refuses_an_empty_needle_and_a_missing_log(served):
    assert _refusal("log_watch", {"name": "client.log", "contains": ""}) == (
        "Error executing tool log_watch: watch_for needs `contains` to say what "
        "to wait for. Without one it matches the first line written and is "
        "`read_since` wearing a longer name"
    )
    assert _refusal("log_watch", {"name": "client.log", "contains": "x"}) == (
        "Error executing tool log_watch: there is no 'client.log' in "
        f"{logs_mod.directory(served.tml_dir)}. Present: []"
    )

    # Positive control: a line already there is matched on the first look.
    _log(served, "client.log", "boot\nmod loaded: Yours\n")
    got = _call(
        "log_watch", {"name": "client.log", "contains": "MOD LOADED", "timeout": 0}
    ).structured_content
    assert got["matched"] is True
    assert got["lines"] == ["mod loaded: Yours"]
    assert got["polls"] == 1


def test_prune_captures_refuses_a_negative_keep_and_deletes_nothing(served):
    stem = artifacts_for("Yours", "n43n").shot[: -len(".png")]
    old = served.save_dir / f"{stem}-001-topleft.png"
    new = served.save_dir / f"{stem}-002-topleft.png"
    old.write_bytes(b"old")
    new.write_bytes(b"new")
    os.utime(old, (1_000, 1_000))
    os.utime(new, (2_000, 2_000))

    assert _refusal("prune_captures", {"keep": -1}) == (
        "Error executing tool prune_captures: keep must be 0 or more, not -1"
    )
    assert old.is_file() and new.is_file(), "a refused prune deleted something"

    # Positive control: keep=1 removes exactly the older one.
    got = _call("prune_captures", {"keep": 1}).structured_content
    assert got == {"removed": [old.name], "remaining": [new.name]}


def test_inventory_names_an_unreadable_mod_list(served):
    mods = served.save_dir / "Mods"
    mods.mkdir()
    manifest = mods / "enabled.json"
    manifest.write_text('{"Yours": true}')

    assert _refusal("inventory", {}) == (
        f"Error executing tool inventory: {manifest} is dict, expected a list"
    )

    manifest.write_text("[not json")
    assert _refusal("inventory", {}).startswith(
        f"Error executing tool inventory: {manifest} exists and is not valid JSON: "
    )

    # Positive control: a list parses, and enabled/built stay separate facts.
    manifest.write_text('["Yours", "CheatSheet"]')
    (mods / "Yours.tmod").write_bytes(b"")
    got = _call("inventory", {}).structured_content
    assert got["mods"] == [
        {"name": "CheatSheet", "enabled": True, "built_here": False},
        {"name": "Yours", "enabled": True, "built_here": True},
    ]


def test_save_snapshots_refuses_an_unreadable_restore_record(served):
    record = saves_mod.snapshot_root(served) / saves_mod.RESTORE_STATE
    record.parent.mkdir(parents=True)
    record.write_text('{"state": "half", "from": "a", "undo": null}')

    assert _refusal("save_snapshots", {}) == (
        f"Error executing tool save_snapshots: the restore record {record} "
        "holds an unknown state: {'state': 'half', 'from': 'a', 'undo': None}"
    )

    # Positive control: a well-formed record is reported, not refused.
    record.write_text('{"state": "restored", "from": "a", "undo": null}')
    got = _call("save_snapshots", {}).structured_content
    assert got["restore_state"] == {"state": "restored", "from": "a", "undo": None}
    assert got["snapshots"] == []


def test_save_restore_names_the_missing_label_and_the_ones_that_exist(served):
    (served.save_dir / "Worlds" / "W.wld").write_bytes(b"world-v1")

    held = _call("save_snapshot", {"label": "before"}).structured_content
    assert held["files"] == ["Worlds/W.wld"]

    assert _refusal("save_restore", {"label": "nope"}) == (
        "Error executing tool save_restore: there is no snapshot called 'nope'. "
        "There is: before."
    )
    assert _refusal("save_restore", {"label": "../x"}).startswith(
        "Error executing tool save_restore: '../x' is not a usable label."
    )

    # Positive control: the label that exists restores.
    (served.save_dir / "Worlds" / "W.wld").write_bytes(b"world-MUTATED")
    put = _call("save_restore", {"label": "before"}).structured_content
    assert put["files"] == ["Worlds/W.wld"]
    assert (served.save_dir / "Worlds" / "W.wld").read_bytes() == b"world-v1"


def test_api_search_names_an_unknown_kind_and_an_empty_query(
    served, tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    served.tml_dll.write_bytes(b"")
    index = api_mod.index_path_for(served)
    index.parent.mkdir(parents=True)
    index.write_text("Terraria.Main.raining\tfield\tbool\n")

    assert _refusal("api_search", {"query": "rain", "kind": "event"}) == (
        "Error executing tool api_search: 'event' is not one of type, field, "
        "property, method"
    )
    assert _refusal("api_search", {"query": "   "}).startswith(
        "Error executing tool api_search: search needs something to look for."
    )

    # Positive control: the cached index answers.
    got = _call("api_search", {"query": "rain", "kind": "field"}).structured_content
    assert got["matches"] == [
        {"path": "Terraria.Main.raining", "kind": "field", "type": "bool"}
    ]
    assert got["indexed"] == 1


# ==== bugs: a strict xfail fails today for the reason in its marker ========
# The three tests here without a marker were bugs when the audit ran and were
# fixed on master since; they stay as regression tests.


@pytest.mark.xfail(
    strict=True,
    reason="launch(mode=<unknown>) says \"expected 'server' or 'server_client'\", "
    "but 'server' is itself refused (NO_EMPTY_SERVER)",
)
def test_an_unknown_mode_is_pointed_only_at_the_mode_that_launches(tmp_path):
    cfg = _install(tmp_path)

    # Positive control for the advice: 'server_client' gets past the mode
    # check (stopped here by the player check, before any process query), and
    # 'server' does not - it is refused outright.
    with pytest.raises(session_mod.SessionError) as past_mode:
        session_mod.launch(cfg, "server_client", player=" n43n")
    assert "the character name ' n43n'" in str(past_mode.value)
    with pytest.raises(session_mod.SessionError) as server_only:
        session_mod.launch(cfg, "server")
    assert str(server_only.value) == session_mod.NO_EMPTY_SERVER

    with pytest.raises(session_mod.SessionError) as unknown:
        session_mod.launch(cfg, "client")
    message = str(unknown.value)
    assert "'client'" in message
    assert "'server_client'" in message
    # The bug: the refusal recommends a mode the very next call refuses.
    assert "'server'" not in message


class _Clock:
    """A monotonic clock that only moves when something sleeps."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def install(self, monkeypatch) -> None:
        monkeypatch.setattr(session_mod.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(session_mod.time, "sleep", self.advance)

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.mark.xfail(
    strict=True,
    reason="wait_until(poll=-1) takes a diag, then fails with time.sleep's "
    "'sleep length must be non-negative', which names neither `poll` nor -1",
)
def test_wait_until_refuses_a_negative_poll_by_name(monkeypatch):
    taken = []

    def diag(**_kwargs):
        taken.append(1)
        return Diag(fields={"items": 0}, records={})

    session = session_mod.Session(
        cfg=None, mode="server_client", port=7810, player="n43n"
    )
    monkeypatch.setattr(session, "diag", diag)

    # Positive control, on a clock that moves only when slept on: a wait that
    # never matches polls every 2s across its 4s budget and reports it.
    clock = _Clock()
    clock.install(monkeypatch)
    got = session.wait_until("items", ">=", "5", timeout=4.0, poll=2.0)
    assert (got.matched, got.polls, got.last, got.elapsed) == (False, 2, 0, 4.0)
    monkeypatch.undo()
    monkeypatch.setattr(session, "diag", diag)
    taken.clear()

    # Real clock from here: a refusal cannot hang on it, and a fix that
    # quietly clamped the poll would spin out only this short budget.
    with pytest.raises((TriggerError, ValueError)) as refused:
        session.wait_until("items", ">=", "5", timeout=0.5, poll=-1)
    assert "poll" in str(refused.value)
    assert "-1" in str(refused.value)
    assert taken == [], "the game was asked before the argument was checked"


def test_log_watch_refuses_a_negative_poll_by_name(served):
    """Was a bug when this audit ran (log_watch(poll=-1) read the log, then
    failed with time.sleep's 'sleep length must be non-negative', which named
    neither `poll` nor -1); fixed by #133, kept as a regression test at the
    MCP boundary."""
    _log(served, "client.log", "boot\n")

    # Positive control: zero budget still gets one look, and reports it.
    got = _call(
        "log_watch",
        {"name": "client.log", "contains": "never", "timeout": 0, "poll": 1.0},
    ).structured_content
    assert (got["matched"], got["polls"], got["next_offset"]) == (False, 1, 5)

    text = _refusal(
        "log_watch",
        {"name": "client.log", "contains": "never", "timeout": 0.5, "poll": -1},
    )
    assert "poll" in text
    assert "-1" in text


def test_api_search_refuses_a_negative_limit(served, tmp_path, monkeypatch):
    """Was a bug when this audit ran (api.search sliced `scored[:-1]` and
    returned every match but the last); fixed on master, kept as a regression
    test at the MCP boundary."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    served.tml_dll.write_bytes(b"")
    index = api_mod.index_path_for(served)
    index.parent.mkdir(parents=True)
    index.write_text("".join(f"T.rain{i}\tfield\tint\n" for i in range(5)))

    # Positive control: a limit is a cap, best (shortest path, then name) first.
    got = _call("api_search", {"query": "rain", "limit": 2}).structured_content
    assert [m["path"] for m in got["matches"]] == ["T.rain0", "T.rain1"]
    assert got["truncated"] is True

    text = _refusal("api_search", {"query": "rain", "limit": -1})
    assert "limit" in text
    assert "-1" in text


def test_a_corrupt_archive_is_refused_naming_the_archive(served):
    """Was a bug when this audit ran (logs(previous=True) on a truncated newest
    archive raised zipfile.BadZipFile, masked at the MCP boundary and never
    naming the archive); fixed by #133, kept as a regression test at the MCP
    boundary."""
    old = logs_mod.directory(served.tml_dir) / logs_mod.ARCHIVE_DIR
    old.mkdir()
    good = old / "2026-12-14_10-00-00.zip"
    with zipfile.ZipFile(good, "w") as archive:
        archive.writestr("client.log", "previous run\n")
    os.utime(good, (1_000, 1_000))

    # Positive control: the newest archive is read when it is whole.
    got = _call("logs", {"name": "client.log", "previous": True}).structured_content
    assert got["lines"] == ["previous run"]

    # A run killed while tModLoader was zipping leaves a truncated archive.
    torn = old / "2026-12-15_10-00-00.zip"
    torn.write_bytes(good.read_bytes()[:20])
    os.utime(torn, (2_000, 2_000))

    with pytest.raises(logs_mod.LogError) as refused:
        logs_mod.read(served.tml_dir, "client.log", previous=True)
    assert torn.name in str(refused.value)
    assert torn.name in _refusal("logs", {"name": "client.log", "previous": True})


def test_a_snapshot_that_cannot_stage_is_refused_by_name(served):
    """Was a bug when this audit ran (saves.take made its staging directory
    outside the try that turns OSError into SaveError); fixed on master, kept
    as a regression test at the MCP boundary."""
    (served.save_dir / "Worlds" / "W.wld").write_bytes(b"world-v1")

    # Positive control: an ordinary snapshot is taken.
    assert _call("save_snapshot", {"label": "pre"}).structured_content["files"] == [
        "Worlds/W.wld"
    ]

    # Anything in the way of the staging directory - here a FILE on its name,
    # deterministically; on a real machine a read-only parent, a full disk or
    # a /mnt/c lock - makes the mkdir fail.
    blocker = saves_mod.snapshot_root(served) / ".post.partial"
    blocker.write_text("in the way")

    with pytest.raises(saves_mod.SaveError) as refused:
        saves_mod.take(served, "post", pids=lambda _cfg: set())
    assert "'post'" in str(refused.value)
    assert "'post'" in _refusal("save_snapshot", {"label": "post"})


def test_a_build_whose_dotnet_cannot_start_is_refused_naming_it(served):
    """Was a bug when this audit ran (build() let Popen's FileNotFoundError
    escape, a masked crash at the boundary); fixed on master, kept as a
    regression test."""
    dotnet = served.tml_dir / "dotnet" / "dotnet.exe"
    _script(dotnet, "echo 'Compilation finished with 0 errors and 0 warnings'")

    # Positive control: the build ran the executable and read its output.
    got = _call("build_mod", {"timeout": 30}).structured_content
    assert (got["ok"], got["errors"], got["warnings"]) == (True, 0, 0)

    dotnet.unlink()  # config.check does not look for it; only the build does

    with pytest.raises(RuntimeError) as refused:
        build_mod.build(served, timeout=30)
    assert str(dotnet) in str(refused.value)
    assert str(dotnet) in _refusal("build_mod", {"timeout": 30})


@pytest.mark.xfail(
    strict=True,
    reason="launch() re-raises Popen's FileNotFoundError when dotnet.exe cannot "
    "be started, so the launch tool is a masked crash rather than a refusal "
    "naming the path",
)
def test_a_launch_whose_dotnet_cannot_start_is_refused_naming_it(served):
    dotnet = _script(served.dotnet, "exit 0")

    # Positive control: with a dotnet that starts (and exits at once), the
    # failure is the readiness refusal, surfaced to the client with its text.
    assert _refusal("launch", {"timeout": 0}).startswith(
        "Error executing tool launch: no live heartbeat within 0s"
    )

    dotnet.unlink()

    with pytest.raises(RuntimeError) as refused:
        session_mod.launch(served, "server_client", timeout=0)
    assert str(dotnet) in str(refused.value)
    assert str(dotnet) in _refusal("launch", {"timeout": 0})


class _Spawned(Exception):
    """Raised in place of starting the game, once its command line is seen."""


@pytest.mark.xfail(
    strict=True,
    reason="launch() never checks `port`: 70000 (or 0, -1) is handed to the "
    "server, which can never become ready, and the wait blames the heartbeat",
)
def test_a_port_outside_tcp_range_is_refused_before_anything_starts(
    served, monkeypatch
):
    real_popen = subprocess.Popen
    games: list[list[str]] = []

    def popen(cmd, *args, **kwargs):
        # The process query still runs for real; only the game is stopped.
        if cmd and cmd[0] == str(served.dotnet):
            games.append(list(cmd))
            raise _Spawned(cmd)
        return real_popen(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)

    # Positive control: a valid port reaches the server's command line.
    with pytest.raises(_Spawned):
        session_mod.launch(served, "server_client", port=7810, timeout=0)
    assert games[0][games[0].index("-port") + 1] == "7810"
    games.clear()

    for port in (70000, 65536, 0, -1):
        with pytest.raises(session_mod.SessionError) as refused:
            session_mod.launch(served, "server_client", port=port, timeout=0)
        assert str(port) in str(refused.value)
        assert games == [], f"port {port} started a game before being refused"


def test_the_capture_resource_says_why_it_refuses(served):
    stem = artifacts_for("Yours", "n43n").shot[: -len(".png")]
    name = f"{stem}-001-topleft.png"
    (served.save_dir / name).write_bytes(b"\x89PNG-bytes")
    (served.save_dir / "yours-diag.txt").write_text("not a capture")
    assert captures_mod.capture_pattern("Yours").match(name)

    # Positive control: the resource serves a real capture's bytes.
    got = asyncio.run(server_mod.mcp.read_resource(f"capture://{name}"))
    assert [c.content for c in got] == [b"\x89PNG-bytes"]

    # The tool beside it tells the model why a name is refused...
    assert "'yours-diag.txt' is not a capture name" in _refusal(
        "read_capture", {"name": "yours-diag.txt"}
    )

    # ...and the resource, "same reader, same refusals", should too.
    with pytest.raises(ResourceError) as refused:
        asyncio.run(server_mod.mcp.read_resource("capture://yours-diag.txt"))
    assert not isinstance(refused.value, UnexpectedResourceError), (
        f"masked: the client reads only {str(refused.value)!r}"
    )
    assert "'yours-diag.txt' is not a capture name" in str(refused.value)


def test_the_capture_resource_still_masks_a_genuine_bug(served, monkeypatch):
    """Surfacing refusals must not unmask crashes: a KeyError is not in
    `_REFUSALS`, so the client gets the URI and none of the exception's text."""

    def broken(*_args):
        raise KeyError("a genuine bug")

    # Positive control: a refusal from the same reader does reach the client.
    with pytest.raises(ResourceError, match="is not a capture name") as refused:
        asyncio.run(server_mod.mcp.read_resource("capture://yours-diag.txt"))
    assert not isinstance(refused.value, UnexpectedResourceError)

    monkeypatch.setattr(server_mod.captures_mod, "read", broken)
    with pytest.raises(UnexpectedResourceError) as crashed:
        asyncio.run(server_mod.mcp.read_resource("capture://yours-diag.txt"))
    assert "a genuine bug" not in str(crashed.value)
    assert isinstance(crashed.value.__cause__, KeyError)


def test_the_refusal_helper_tells_a_masked_crash_from_a_refusal(served, monkeypatch):
    """Control for `_refusal` itself: every xfail above leans on it telling a
    masked crash from a refusal, so it is seen to do both here. The crash is
    a KeyError, which `_REFUSALS` keeps masked ON PURPOSE (a genuine bug), so
    this stays true whatever the fixes above change."""
    assert _refusal("restart", {}).startswith(
        "Error executing tool restart: no session to restart"
    )

    def broken(_tml_dir):
        raise KeyError("a genuine bug")

    monkeypatch.setattr(server_mod.logs_mod, "available", broken)
    with pytest.raises(AssertionError, match="crashed instead of refusing"):
        _refusal("log_files", {})
    with pytest.raises(UnexpectedToolError) as crashed:
        _call("log_files", {})
    assert str(crashed.value) == "Error executing tool log_files"
    assert isinstance(crashed.value.__cause__, KeyError)
