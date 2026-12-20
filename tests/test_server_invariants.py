"""What every tool in `server.py` promises, checked as tables.

`hypothesis` is not a dev dependency here, so the properties are table-driven:
each table is the set of cases an invariant has to hold across - the edges
(empty, None, unicode, boundaries, duplicates) named rather than sampled.

Real files wherever the module beneath reads a directory: logs, captures,
heartbeats, worlds, characters and snapshots are written into `tmp_path` and
read back through the tool. Only the game, the build and the Windows process
tools are stood in for, because nothing in CI can run them.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from plr_fixture import plr_bytes

from tmodloader_mcp import build as build_mod
from tmodloader_mcp import commands as commands_mod
from tmodloader_mcp import config as config_mod
from tmodloader_mcp import diag as diag_mod
from tmodloader_mcp import saves as saves_mod
from tmodloader_mcp import server as server_mod
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.triggers import Reply

PNG = b"\x89PNG\r\n\x1a\nthe tools hand back bytes; nothing here decodes them"


def _install(tmp_path: Path) -> config_mod.Config:
    tml = tmp_path / "tml"
    (tml / "tModLoader-Logs" / "Old").mkdir(parents=True)
    save = tmp_path / "save"
    save.mkdir()
    return config_mod.Config(
        tml_dir=tml,
        save_dir=save,
        mod_source=tmp_path / "src",
        mod_source_win=r"C:\src",
        mod_name="Fakemod",
        world_win=r"C:\T\Worlds\Configured.wld",
        taskkill=Path("/taskkill"),
        tasklist=Path("/tasklist"),
        powershell=Path("/powershell"),
    )


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    built = _install(tmp_path)
    monkeypatch.setattr(server_mod, "_cfg", lambda: built)
    monkeypatch.setattr(server_mod, "_session", None)
    monkeypatch.setattr(server_mod, "_last_world", None)
    return built


class Session:
    """The fields the tools read off a session, and a record of what they asked."""

    def __init__(self, *, started=(4808, 42224), joined=("tst2",)):
        self.mode = "server_client"
        self.port = 7810
        self.player = "n43n"
        self.world = r"C:\T\Worlds\Launched.wld"
        self.started = set(started)
        self.joined = list(joined)
        self.calls: list[tuple] = []
        self.published: object = commands_mod.CommandSet(
            commands=(
                commands_mod.Command("diag", False, "dump state"),
                commands_mod.Command("give", True, "give an item"),
            )
        )

    def commands(self, *, server=False):
        self.calls.append(("commands", server))
        if isinstance(self.published, Exception):
            raise self.published
        return self.published

    def ask(self, command, *, target, argument, server, timeout):
        self.calls.append(("ask", command, target, argument, server, timeout))
        return Reply(command=command, text="REFUSED: not here", note="lock broken")

    def diag(self, *, server, target, timeout):
        self.calls.append(("diag", server, target, timeout))
        return diag_mod.Diag(fields={"side": "server netmode=2"}, records={})

    def wait_until(self, field, op, value, *, server, target, timeout, poll):
        self.calls.append(
            ("wait_until", field, op, value, server, target, timeout, poll)
        )
        return session_mod.Watch(
            matched=False, elapsed=1.5, polls=3, last=12, note="cut"
        )

    def shot(self, region, *, target, timeout):
        self.calls.append(("shot", region, target, timeout))
        return Path(f"/save/fakemod-shot-n43n-003f-001-{region}.png")


@pytest.fixture
def running(cfg, monkeypatch):
    fake = Session()
    monkeypatch.setattr(server_mod, "_session", fake)
    return fake


def _unlocked() -> bool:
    return (
        not server_mod._ONE_AT_A_TIME.locked() and not server_mod._CONFIG_LOCK.locked()
    )


# ---- the boundary: which failures reach the caller as text ----------------


@pytest.mark.parametrize(
    ("raised", "surfaced"),
    [
        (RuntimeError("call `launch` first"), True),
        (ValueError("lines=-1 is not a number of lines"), True),
        (saves_mod.SaveError("no snapshot called 'x'"), True),
        (session_mod.SessionError("no live heartbeat"), True),
        (commands_mod.CommandsError("cannot read the list"), True),
        # A ValueError subclass, so it is a refusal by the convention's rule.
        (UnicodeDecodeError("ascii", b"\xc3", 0, 1, "ordinal not in range"), True),
        (TypeError("unsupported operand"), False),
        (KeyError("side"), False),
        (AttributeError("no attribute 'x'"), False),
        (OSError(5, "I/O error"), False),
    ],
    ids=lambda v: type(v).__name__ if isinstance(v, BaseException) else str(v),
)
def test_a_refusal_reaches_the_caller_and_a_bug_stays_masked(
    cfg, monkeypatch, raised, surfaced
):
    """Through a real tool, not the bare decorator: `captures` with the module
    beneath it failing. Either way the lock is released, or every later call
    would wait forever behind a tool that already returned."""

    def fails(*_args):
        raise raised

    monkeypatch.setattr(server_mod.captures_mod, "available", fails)

    if surfaced:
        with pytest.raises(ToolError) as got:
            server_mod.captures()
        assert str(got.value) == str(raised)
        assert got.value.__cause__ is raised
    else:
        with pytest.raises(type(raised)) as got:
            server_mod.captures()
        assert got.value is raised
    assert _unlocked()

    # POSITIVE CONTROL: the same tool, the module beneath answering.
    monkeypatch.setattr(server_mod.captures_mod, "available", lambda *_a: ["a.png"])
    assert server_mod.captures() == {"captures": ["a.png"]}


def test_an_unusable_configuration_names_every_problem_and_releases_both_locks(
    tmp_path, monkeypatch
):
    built = _install(tmp_path)
    monkeypatch.setattr(server_mod.config_mod, "load", lambda: built)
    problems = ["no tModLoader install at /x", "TMODLOADER_MOD_NAME is 'a/b'"]
    monkeypatch.setattr(server_mod.config_mod, "check", lambda _cfg: list(problems))

    with pytest.raises(ToolError, match="configuration is unusable") as got:
        server_mod.captures()
    assert all(p in str(got.value) for p in problems)
    assert _unlocked()

    monkeypatch.setattr(server_mod.config_mod, "check", lambda _cfg: [])
    assert server_mod.captures() == {"captures": []}


# ---- the tools that need a session, without one ----------------------------

NEEDS_A_SESSION = [
    ("join", ("tst2",)),
    ("trigger", ("diag",)),
    ("commands", ()),
    ("diag", ()),
    ("wait_until", ("items", ">", "1")),
    ("shot", ("full",)),
    ("restart", ()),
]


@pytest.mark.parametrize(("tool", "args"), NEEDS_A_SESSION)
def test_every_session_tool_refuses_with_none_and_starts_nothing(
    cfg, monkeypatch, tool, args
):
    started = []
    for name in ("launch", "join", "stop"):
        monkeypatch.setattr(
            server_mod.session_mod, name, lambda *a, _n=name, **k: started.append(_n)
        )

    with pytest.raises(ToolError, match="`launch`"):
        getattr(server_mod, tool)(*args)

    assert started == []
    assert server_mod._session is None
    assert _unlocked()


# ---- the tools that pass a session's answer through -------------------------


def test_trigger_passes_every_argument_down_and_every_field_back(running):
    out = server_mod.trigger(
        "give", target="tst2", argument="1 2", server=True, timeout=5.0
    )

    assert running.calls == [("ask", "give", "tst2", "1 2", True, 5.0)]
    assert out == {
        "command": "give",
        "ok": False,
        "refused": True,
        "text": "REFUSED: not here",
        "note": "lock broken",
    }


def test_diag_reports_the_side_by_name(running):
    out = server_mod.diag(server=True, target="tst2", timeout=7.0)

    assert running.calls == [("diag", True, "tst2", 7.0)]
    assert out == {
        "side": "server",
        "fields": {"side": "server netmode=2"},
        "records": {},
    }


def test_wait_until_reports_a_miss_as_an_answer_with_its_note(running):
    out = server_mod.wait_until(
        "items", ">=", "10", server=True, target="tst2", timeout=9.0, poll=0.5
    )

    assert running.calls == [
        ("wait_until", "items", ">=", "10", True, "tst2", 9.0, 0.5)
    ]
    assert out == {
        "matched": False,
        "last": 12,
        "polls": 3,
        "elapsed": 1.5,
        "note": "cut",
    }


def test_shot_returns_the_path_as_text_and_the_region_asked_for(running):
    out = server_mod.shot("topleft", target="tst2", timeout=3.0)

    assert running.calls == [("shot", "topleft", "tst2", 3.0)]
    assert out == {
        "path": str(Path("/save/fakemod-shot-n43n-003f-001-topleft.png")),
        "region": "topleft",
    }


def test_commands_tells_no_responder_apart_from_an_unreadable_one(running):
    listed = server_mod.commands(server=True)
    assert listed == {
        "responder": True,
        "commands": [
            {"name": "diag", "takes_argument": False, "summary": "dump state"},
            {"name": "give", "takes_argument": True, "summary": "give an item"},
        ],
        "note": None,
    }
    assert running.calls == [("commands", True)]

    running.published = commands_mod.CommandsMissing("nothing published")
    assert server_mod.commands() == {
        "responder": False,
        "commands": [],
        "note": "nothing published",
    }

    running.published = commands_mod.CommandsError("line 3 is not a command")
    with pytest.raises(ToolError, match="line 3"):
        server_mod.commands()


@pytest.mark.parametrize(
    ("started", "joined"),
    [
        ((), ()),
        ((7,), ()),
        ((42224, 4808, 1, 2**31 - 1), ("tst2", "Ünïcode", "")),
    ],
)
def test_status_reports_sorted_pids_and_a_copy_of_who_joined(
    monkeypatch, started, joined
):
    fake = Session(started=started, joined=joined)
    monkeypatch.setattr(server_mod, "_session", fake)

    out = server_mod.status()
    out["joined"].append("not really")
    out["started_pids"].append(-1)

    assert set(out) == set(server_mod.StatusOut.__annotations__)
    assert out["started_pids"][:-1] == sorted(started)
    assert fake.joined == list(joined), "status handed out the session's own list"
    assert fake.started == set(started)


# ---- launch, join, restart, stop: what happens to `_session` ---------------


def _fake_launch(seen):
    def launch(cfg, mode, *, port, player, world, timeout):
        seen.append(("launch", mode, port, player, world, timeout))
        made = Session(started=(9, 3))
        made.mode, made.port, made.player = mode, port, player
        made.world = world or cfg.world_win
        return made

    return launch


def test_launch_refuses_over_a_running_session_and_records_the_world(cfg, monkeypatch):
    seen: list = []
    monkeypatch.setattr(server_mod.session_mod, "launch", _fake_launch(seen))
    old = Session()
    monkeypatch.setattr(server_mod, "_session", old)

    with pytest.raises(ToolError, match="already running"):
        server_mod.launch()
    assert seen == [] and server_mod._session is old

    monkeypatch.setattr(server_mod, "_session", None)
    out = server_mod.launch(port=7811, player="tst2", world=r"C:\W\Other.wld")

    assert seen == [("launch", "server_client", 7811, "tst2", r"C:\W\Other.wld", 300.0)]
    assert out == {
        "mode": "server_client",
        "port": 7811,
        "player": "tst2",
        "world": r"C:\W\Other.wld",
        "started_pids": [3, 9],
    }
    assert server_mod._last_world == r"C:\W\Other.wld"


def test_a_launch_that_fails_leaves_no_session_and_the_last_world_alone(
    cfg, monkeypatch
):
    def refuses(*_a, **_k):
        raise session_mod.SessionError("no live heartbeat within 300s")

    monkeypatch.setattr(server_mod.session_mod, "launch", refuses)
    monkeypatch.setattr(server_mod, "_last_world", r"C:\W\Before.wld")

    with pytest.raises(ToolError, match="no live heartbeat"):
        server_mod.launch()

    assert server_mod._session is None
    assert server_mod._last_world == r"C:\W\Before.wld"


def test_join_replaces_the_session_with_the_one_that_has_the_new_client(
    running, monkeypatch
):
    def join(cfg, session, player, *, timeout):
        grown = Session(
            started=(*session.started, 77), joined=(*session.joined, player)
        )
        return grown

    monkeypatch.setattr(server_mod.session_mod, "join", join)

    out = server_mod.join("Ünïcode", timeout=12.0)

    assert out == {
        "player": "Ünïcode",
        "joined": ["tst2", "Ünïcode"],
        "started_pids": [77, 4808, 42224],
    }
    assert server_mod._session.joined == ["tst2", "Ünïcode"]


def test_a_join_that_fails_keeps_the_session_it_was_given(running, monkeypatch):
    def refuses(*_a, **_k):
        raise session_mod.SessionError("'n43n' is already in this session")

    monkeypatch.setattr(server_mod.session_mod, "join", refuses)

    with pytest.raises(ToolError, match="already in this session"):
        server_mod.join("N43N")
    assert server_mod._session is running


def _result(ok: bool) -> build_mod.BuildResult:
    return build_mod.BuildResult(
        ok=ok,
        errors=0 if ok else 2,
        warnings=1,
        game_was_open=False,
        output="",
    )


def test_build_mod_reports_the_result_beneath_it(cfg, monkeypatch):
    seen = []

    def build(cfg, *, timeout):
        seen.append(timeout)
        return _result(False)

    monkeypatch.setattr(server_mod.build_mod_impl, "build", build)

    out = server_mod.build_mod(timeout=42.0)

    assert seen == [42.0]
    assert out == {
        "ok": False,
        "errors": 2,
        "warnings": 1,
        "game_was_open": False,
        "summary": _result(False).summary,
    }


@pytest.mark.parametrize("build", [True, False])
def test_restart_relaunches_with_the_sessions_own_settings(running, monkeypatch, build):
    seen: list = []
    monkeypatch.setattr(server_mod.session_mod, "launch", _fake_launch(seen))
    monkeypatch.setattr(
        server_mod.session_mod,
        "stop",
        lambda cfg, session: seen.append(("stop", session)) or [4808, 42224],
    )
    monkeypatch.setattr(
        server_mod.build_mod_impl,
        "build",
        lambda cfg, *, timeout: seen.append(("build", timeout)) or _result(True),
    )
    running.port, running.player = 7811, "tst2"

    out = server_mod.restart(build=build, timeout=33.0, build_timeout=44.0)

    expected = [("stop", running)]
    expected += [("build", 44.0)] if build else []
    expected += [("launch", "server_client", 7811, "tst2", running.world, 33.0)]
    assert seen == expected
    assert out["killed_pids"] == [4808, 42224]
    assert out["built"] is (True if build else None)
    assert out["build_summary"] == (_result(True).summary if build else None)
    assert (out["port"], out["player"], out["world"]) == (7811, "tst2", running.world)
    assert out["started_pids"] == [3, 9]
    assert server_mod._session is not running
    assert server_mod._last_world == running.world


def test_restart_does_not_relaunch_a_build_that_failed(running, monkeypatch):
    seen: list = []
    monkeypatch.setattr(server_mod.session_mod, "launch", _fake_launch(seen))
    monkeypatch.setattr(server_mod.session_mod, "stop", lambda cfg, session: [1])
    monkeypatch.setattr(
        server_mod.build_mod_impl, "build", lambda cfg, *, timeout: _result(False)
    )

    with pytest.raises(ToolError, match="nothing was relaunched"):
        server_mod.restart()

    assert seen == []
    assert server_mod._session is None


@pytest.mark.parametrize("tool", ["restart", "stop"])
def test_a_stop_that_leaves_survivors_keeps_the_session_owned(
    running, monkeypatch, tool
):
    def survives(*_a, **_k):
        raise session_mod.SessionError("pid 4808 survived taskkill")

    monkeypatch.setattr(server_mod.session_mod, "stop", survives)

    with pytest.raises(ToolError, match="4808 survived"):
        getattr(server_mod, tool)()
    assert server_mod._session is running

    # POSITIVE CONTROL: once the kill lands, the session is released.
    monkeypatch.setattr(server_mod.session_mod, "stop", lambda *a, **k: [4808])
    assert server_mod.stop(settle=0.5) == {"killed_pids": [4808], "note": None}
    assert server_mod._session is None
    assert server_mod.stop() == {"killed_pids": [], "note": "no session was running"}


# ---- `_save_world`: which world a save verb acts on ------------------------

CONFIGURED = r"C:\T\Worlds\Configured.wld"


@pytest.mark.parametrize(
    ("last", "world", "default", "expected"),
    [
        # Nothing driven yet: the default, whatever it is.
        (None, None, CONFIGURED, CONFIGURED),
        (None, None, None, None),
        # The same world spelled differently is the same world.
        (CONFIGURED, None, CONFIGURED, CONFIGURED),
        ("C:/T/Worlds/configured.WLD", None, CONFIGURED, CONFIGURED),
        (r"D:\elsewhere\Configured.wld", None, "Configured", "Configured"),
        (r"C:\W\Ünïcode.wld", None, r"C:\W\üNÏCODE.wld", r"C:\W\üNÏCODE.wld"),
        # Nothing to compare against: not a refusal.
        (r"C:\W\Launched.wld", None, None, None),
        # Named explicitly: taken as named, whatever was driven.
        (r"C:\W\Launched.wld", CONFIGURED, CONFIGURED, CONFIGURED),
        (None, r"C:\W\Other.WLD", CONFIGURED, r"C:\W\Other.WLD"),
        # Refusals.
        (r"C:\W\Launched.wld", None, CONFIGURED, "Launched"),
        (None, "/mnt/c/W/Other.wld", CONFIGURED, "WSL path"),
        (None, r"C:\W\Other", CONFIGURED, "does not name a .wld"),
        (None, "", CONFIGURED, "does not name a .wld"),
    ],
)
def test_the_save_verbs_act_on_the_named_world_or_the_one_last_driven(
    cfg, monkeypatch, last, world, default, expected
):
    monkeypatch.setattr(server_mod, "_last_world", last)
    refusal = expected is not None and not expected.startswith(("C:", "Conf"))

    if refusal:
        with pytest.raises(saves_mod.SaveError, match=expected):
            server_mod._save_world(cfg, world, default)
    else:
        assert server_mod._save_world(cfg, world, default) == expected


def test_save_snapshots_lists_what_was_taken_and_what_the_last_restore_left(
    cfg, monkeypatch
):
    monkeypatch.setattr(server_mod.session_mod, "_tml_pids", lambda _cfg: set())
    worlds = cfg.save_dir / "Worlds"
    worlds.mkdir()
    (worlds / "Configured.wld").write_bytes(b"v1")
    (cfg.save_dir / "Players").mkdir()
    (cfg.save_dir / "Players" / "n43n.plr").write_bytes(b"p1")

    empty = server_mod.save_snapshots()
    assert empty == {
        "snapshots": [],
        "root": str(saves_mod.snapshot_root(cfg)),
        "restore_state": None,
    }

    server_mod.save_snapshot("first")
    (worlds / "Configured.wld").write_bytes(b"v2")
    put = server_mod.save_restore("first")
    assert put["label"] == "first" and put["undo"] == "auto-before-restore"

    listed = server_mod.save_snapshots()
    assert {s["label"] for s in listed["snapshots"]} == {"first", "auto-before-restore"}
    assert listed["restore_state"] == {
        "state": "restored",
        "from": "first",
        "undo": "auto-before-restore",
    }
    assert (worlds / "Configured.wld").read_bytes() == b"v1"


# ---- captures, on real files -----------------------------------------------


def _captures(save: Path, count: int) -> list[str]:
    names = [f"fakemod-shot-n43n-003f-{i:03d}-full.png" for i in range(1, count + 1)]
    for age, name in enumerate(reversed(names)):
        (save / name).write_bytes(PNG + name.encode())
        os.utime(save / name, (1_000_000 - age, 1_000_000 - age))
    (save / "fakemod-diag.txt").write_text("not a capture")
    return names


@pytest.mark.parametrize("keep", [0, 1, 2, 3, 10])
def test_prune_keeps_the_newest_and_reports_both_halves(cfg, keep):
    names = _captures(cfg.save_dir, 3)

    out = server_mod.prune_captures(keep)

    assert out["remaining"] == names[len(names) - min(keep, 3) :]
    assert sorted(out["removed"] + out["remaining"]) == sorted(names)
    assert (cfg.save_dir / "fakemod-diag.txt").exists()


def test_a_refused_prune_removes_nothing(cfg):
    names = _captures(cfg.save_dir, 2)

    with pytest.raises(ToolError, match="keep must be 0 or more"):
        server_mod.prune_captures(-1)

    assert server_mod.captures() == {"captures": names}


def test_a_capture_reads_back_by_name_and_never_by_path(cfg):
    names = _captures(cfg.save_dir, 2)

    image = server_mod.read_capture(names[0])
    assert image.data == PNG + names[0].encode()
    assert server_mod.capture_resource(names[1]) == PNG + names[1].encode()

    for bad in (f"../save/{names[0]}", "fakemod-diag.txt", "", "Ünïcode.png"):
        with pytest.raises(ToolError):
            server_mod.read_capture(bad)


# ---- logs, on real files ---------------------------------------------------


def _log(cfg, name: str, data: bytes) -> Path:
    path = cfg.tml_dir / "tModLoader-Logs" / name
    path.write_bytes(data)
    return path


@pytest.mark.parametrize(
    ("lines", "contains", "expected"),
    [
        (80, None, ["one", "two", "Three é"]),
        (2, None, ["two", "Three é"]),
        (0, None, []),
        (80, "T", ["two", "Three é"]),
        (1, "o", ["two"]),
        (80, "É", ["Three é"]),
        (80, "absent", []),
    ],
)
def test_logs_returns_the_last_n_matching_lines(cfg, lines, contains, expected):
    _log(cfg, "client.log", "one\ntwo\nThree é\n".encode())

    out = server_mod.logs(contains=contains, lines=lines)

    assert out == {
        "name": "client.log",
        "previous": False,
        "found": True,
        "lines": expected,
    }


def test_a_log_never_written_is_an_answer_and_a_bad_name_is_a_refusal(cfg):
    absent = server_mod.logs("server.log")
    assert absent["found"] is False and absent["lines"] == []
    assert "server.log" in absent["note"]
    assert server_mod.logs(previous=True)["found"] is False

    for bad in ("../secrets.log", "client.txt"):
        with pytest.raises(ToolError, match="not a log filename"):
            server_mod.logs(bad)
    with pytest.raises(ToolError, match="lines=-1"):
        _log(cfg, "client.log", b"x\n")
        server_mod.logs(lines=-1)


def test_log_files_lists_what_is_on_disk_and_counts_the_archives(cfg):
    assert server_mod.log_files() == {"logs": [], "archived_runs": 0}

    _log(cfg, "client.log", b"x\n")
    _log(cfg, "Launch.log", b"x\n")
    (cfg.tml_dir / "tModLoader-Logs" / "Old" / "run-1.zip").write_bytes(b"PK")
    (cfg.tml_dir / "tModLoader-Logs" / "notes.txt").write_text("not a log")

    assert server_mod.log_files() == {
        "logs": ["Launch.log", "client.log"],
        "archived_runs": 1,
    }


@pytest.mark.parametrize(
    ("data", "contains"),
    [
        (b"", None),
        (b"one\n", None),
        (b"one\ntwo\n", None),
        (b"one\r\ntwo\r\n", None),
        ("caf\u00e9\nna\u00efve\n".encode(), None),
        (b"keep me\ndrop\nKEEP too\n", "keep"),
        (b"a\nb\nc\n" * 50, "b"),
        (b"whole\nhalf a li", None),
    ],
)
def test_log_since_returns_every_whole_line_once_and_resumes_after_it(
    cfg, data, contains
):
    """The invariant: across a read and the read that resumes from it, every
    whole line comes back exactly once (filtered, if asked) and nothing past
    the last newline is consumed before its newline arrives."""
    _log(cfg, "client.log", data)
    whole = data[: data.rfind(b"\n") + 1]
    expected = [
        line
        for line in whole.decode("utf-8").splitlines()
        if contains is None or contains.lower() in line.lower()
    ]

    first = server_mod.log_since("client.log", contains=contains)
    again = server_mod.log_since(
        "client.log", offset=first["next_offset"], fingerprint=first["fingerprint"]
    )

    assert first["lines"] == expected
    assert first["next_offset"] == len(whole)
    assert (first["restarted"], first["truncated"]) == (False, False)
    assert again["lines"] == [] and again["next_offset"] == len(whole)


def test_a_log_past_the_byte_cap_comes_back_in_pieces_that_drop_nothing(cfg):
    line = b"x" * 99 + b"\n"
    count = server_mod._LOG_SINCE_LIMIT // len(line) * 2 + 7
    _log(cfg, "client.log", line * count)

    got: list[str] = []
    offset, fingerprint, calls = 0, None, 0
    while True:
        calls += 1
        part = server_mod.log_since(
            "client.log", offset=offset, fingerprint=fingerprint
        )
        got += part["lines"]
        offset, fingerprint = part["next_offset"], part["fingerprint"]
        if not part["truncated"]:
            break

    assert calls == 3
    assert len(got) == count and offset == len(line) * count


def test_log_since_refuses_a_negative_offset_and_names_a_missing_log(cfg):
    with pytest.raises(ToolError, match="offset=-1"):
        server_mod.log_since("client.log", offset=-1)
    with pytest.raises(ToolError, match="client.log"):
        server_mod.log_since("client.log")


def test_log_watch_finds_a_line_already_there_and_answers_a_miss(cfg):
    _log(cfg, "client.log", b"booting\nMod Fakemod loaded\nidle\n")

    hit = server_mod.log_watch("client.log", "fakemod LOADED", timeout=0.0)
    assert hit["matched"] is True
    assert hit["lines"] == ["Mod Fakemod loaded"]
    assert hit["polls"] == 1
    assert hit["next_offset"] == len(b"booting\nMod Fakemod loaded\n")

    miss = server_mod.log_watch(
        "client.log",
        "crash",
        offset=hit["next_offset"],
        fingerprint=hit["fingerprint"],
        timeout=0.0,
    )
    assert miss["matched"] is False and miss["lines"] == []
    assert miss["next_offset"] == len(b"booting\nMod Fakemod loaded\nidle\n")

    with pytest.raises(ToolError, match="needs `contains`"):
        server_mod.log_watch("client.log", "", timeout=0.0)


# ---- heartbeats and the install, on real files -----------------------------

LIVE = "dedServ: False\nworld-ready: True\narmed: True\n"


def test_heartbeat_reports_every_client_and_the_server_separately(cfg):
    out = server_mod.heartbeat()
    assert out["clients"] == []
    assert out["server"]["present"] is False and out["server"]["player"] is None

    (cfg.save_dir / "fakemod-hooks.txt").write_text(LIVE)
    (cfg.save_dir / "fakemod-hooks-n43n-003f.txt").write_text(LIVE)
    (cfg.save_dir / "fakemod-hooks-server.txt").write_text(
        "dedServ: True\nworld-ready: True\narmed: False\n"
    )
    (cfg.save_dir / "fakemod-hooks-Bad.txt").write_text(LIVE)  # not a token

    out = server_mod.heartbeat()

    assert [c["player"] for c in out["clients"]] == ["n43n-003f", None]
    assert all(c["live"] and c["armed"] and c["world_ready"] for c in out["clients"])
    assert all(c["side"] == "client" for c in out["clients"])
    server = out["server"]
    assert (server["side"], server["present"], server["armed"]) == (
        "server",
        True,
        False,
    )
    assert "not armed" in server["diagnosis"]
    for side in [*out["clients"], server]:
        assert set(side) == set(server_mod.HeartbeatSideOut.__annotations__)


def test_inventory_lists_worlds_characters_and_mods(cfg):
    assert server_mod.inventory() == {"worlds": [], "players": [], "mods": []}

    (cfg.save_dir / "Worlds").mkdir()
    (cfg.save_dir / "Worlds" / "Ünïcode.wld").write_bytes(b"")
    (cfg.save_dir / "Worlds" / "Ünïcode.wld.bak").write_bytes(b"")
    (cfg.save_dir / "Players").mkdir()
    (cfg.save_dir / "Players" / "n43n.plr").write_bytes(plr_bytes("n43n_Inside", 3))
    (cfg.save_dir / "Players" / "broken.plr").write_bytes(b"short")
    (cfg.save_dir / "Mods").mkdir()
    (cfg.save_dir / "Mods" / "Fakemod.tmod").write_bytes(b"")
    (cfg.save_dir / "Mods" / "enabled.json").write_text(json.dumps(["Workshopped"]))

    out = server_mod.inventory()

    # Not under /mnt/<drive>, so there is no Windows path to offer.
    assert out["worlds"] == [{"name": "Ünïcode", "path_win": None}]
    assert [p["file"] for p in out["players"]] == ["broken", "n43n"]
    assert out["players"][1] == {
        "name": "n43n_Inside",
        "file": "n43n",
        "difficulty": "journey",
        "error": None,
    }
    assert out["players"][0]["name"] is None and out["players"][0]["error"]
    assert out["mods"] == [
        {"name": "Fakemod", "enabled": False, "built_here": True},
        {"name": "Workshopped", "enabled": True, "built_here": False},
    ]


# ---- the prompts: rendered, whatever state the install is in ---------------


def test_diagnose_silence_renders_the_readings_it_could_take(cfg, monkeypatch):
    (cfg.save_dir / "fakemod-hooks-n43n-003f.txt").write_text(LIVE)
    (cfg.save_dir / "Mods").mkdir()
    (cfg.save_dir / "Mods" / "enabled.json").write_text("{not json")
    _log(cfg, "client.log", b"x\n")

    text = server_mod.diagnose_silence()

    assert "mod under test: Fakemod" in text
    assert "client heartbeat (n43n-003f): live, world loaded, bridge armed" in text
    assert "server heartbeat: no heartbeat on disk" in text
    # One reading failing is reported in place; the rest still render.
    assert "mods installed: could not be read - InventoryError" in text
    assert "logs present: ['client.log']" in text


def test_diagnose_silence_says_when_no_client_ever_wrote_a_heartbeat(cfg):
    text = server_mod.diagnose_silence()

    assert "client heartbeat: none found" in text
    assert "mods installed: []" in text


@pytest.mark.parametrize("prompt", ["diagnose_silence", "start_a_session"])
def test_a_prompt_renders_the_configuration_problem_instead_of_raising(
    monkeypatch, prompt
):
    def unusable():
        raise RuntimeError("configuration is unusable:\n  - no save directory")

    monkeypatch.setattr(server_mod, "_cfg", unusable)

    text = getattr(server_mod, prompt)()

    assert "RuntimeError: configuration is unusable" in text
    assert "no save directory" in text


def test_start_a_session_lists_the_names_launch_takes(cfg):
    empty = server_mod.start_a_session()
    assert "(none — a world has to be created in the game first)" in empty
    assert "(none — `launch` cannot create one)" in empty

    (cfg.save_dir / "Worlds").mkdir()
    (cfg.save_dir / "Worlds" / "Mine.wld").write_bytes(b"")
    (cfg.save_dir / "Players").mkdir()
    (cfg.save_dir / "Players" / "n43n.plr").write_bytes(plr_bytes("n43n_Inside", 0))
    (cfg.save_dir / "Players" / "Same.plr").write_bytes(plr_bytes("Same", 1))
    (cfg.save_dir / "Players" / "broken.plr").write_bytes(b"short")

    text = server_mod.start_a_session()

    assert "  - Mine: NO WINDOWS PATH" in text
    assert "  - n43n_Inside (classic, file n43n.plr)" in text
    assert "  - Same (mediumcore)" in text
    assert "  - UNREADABLE broken.plr: " in text
