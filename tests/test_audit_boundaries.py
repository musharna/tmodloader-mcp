"""Boundary values at the public entry points: zero, one, the maximum, one past
it, empty, very long, NaN and negative.

Every test here holds the boundary AND a value just inside it, so a test that
expects a refusal also shows the legitimate value going through in the same
run. A test marked `xfail(strict=True)` reproduces a bug that is still in the
code: it fails today for the reason in its `reason`, and the strict mark makes
the suite go red the day the bug is fixed, so the mark is removed with the fix
rather than left behind.

Nothing here starts the game, the server or a subprocess. The two fakes below
stand in for the Windows process table and the game's reply; every filesystem
path is a real file under `tmp_path`.
"""

from __future__ import annotations

import math
import os
import struct
import sys
import zlib
from pathlib import Path

import pytest
from mcp import types as mcp_types
from plr_fixture import plr_bytes

from tmodloader_mcp import api as api_mod
from tmodloader_mcp import build as build_mod
from tmodloader_mcp import captures as captures_mod
from tmodloader_mcp import diag as diag_mod
from tmodloader_mcp import inventory as inventory_mod
from tmodloader_mcp import logs as logs_mod
from tmodloader_mcp import saves as saves_mod
from tmodloader_mcp import server as server_mod
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.commands import Command, CommandSet
from tmodloader_mcp.diag import Diag
from tmodloader_mcp.session import Session
from tmodloader_mcp.triggers import (
    Reply,
    TriggerError,
    artifacts_for,
    compose,
    player_token,
)

#: The longest name one path component can have on ext4, NTFS and DrvFs.
_NAME_MAX = 255

#: Python 3.14's `Path.is_file` swallows every OSError (it calls
#: `os.path.isfile`); 3.12 and 3.13 re-raise ENAMETOOLONG. Measured on 3.12.3,
#: 3.13.18 and 3.14.6. The too-long-name bugs below exist only where it
#: re-raises, so their xfail is conditional on that and not on a guess.
_IS_FILE_RAISES_ON_LONG_NAMES = sys.version_info < (3, 14)


# ---- shared fakes ------------------------------------------------------------


class _Cfg:
    """The Config fields a Session touches, rooted in a real directory."""

    def __init__(self, root: Path, mod_name: str = "Biomancy") -> None:
        self.root = root
        self.save_dir = root
        self.mod_name = mod_name
        self.artifacts = artifacts_for(mod_name)
        self.taskkill = Path("/fake/taskkill.exe")

    def artifact(self, name: str, *, server: bool) -> Path:
        return self.root / (f"server-{name}" if server else name)


class _Clock:
    """A monotonic clock that moves only when something sleeps.

    `budget` sleeps are allowed; one more raises. A wait whose loop cannot end
    would otherwise hang the suite instead of failing it, which says nothing a
    reader can use.
    """

    def __init__(self, *, budget: int = 200) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []
        self.budget = budget

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        if seconds < 0:
            # What the real time.sleep says, so the fake cannot hide it.
            raise ValueError("sleep length must be non-negative")
        self.sleeps.append(seconds)
        if len(self.sleeps) > self.budget:
            raise _Spun(f"{len(self.sleeps)} sleeps and the wait has not ended")
        self.now += seconds


class _Spun(AssertionError):
    """A wait that kept sleeping past any bound it was given."""


def _png() -> bytes:
    """A whole 1x1 PNG with valid CRCs, so `_await_png` accepts it."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data))
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\x00\x00"))
        + chunk(b"IEND", b"")
    )


def _log(tmp_path: Path, name: str, text: bytes) -> Path:
    folder = tmp_path / logs_mod.LOG_DIR
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_bytes(text)
    return path


# ---- logs.tail ---------------------------------------------------------------


def test_tail_at_zero_one_and_past_the_end():
    text = "a\nb\nc"

    assert logs_mod.tail(text, lines=0) == []
    assert logs_mod.tail(text, lines=1) == ["c"]
    assert logs_mod.tail(text, lines=3) == ["a", "b", "c"]
    assert logs_mod.tail(text, lines=4) == ["a", "b", "c"]
    assert logs_mod.tail("", lines=5) == []
    with pytest.raises(ValueError, match=r"lines=-1 is not a number"):
        logs_mod.tail(text, lines=-1)


def test_tail_filters_before_it_counts():
    text = "hit 1\nmiss\nhit 2\nmiss\nmiss"

    assert logs_mod.tail(text, contains="HIT", lines=1) == ["hit 2"]
    assert logs_mod.tail(text, contains="HIT", lines=0) == []
    # An empty filter is no filter, not a filter that matches nothing.
    assert logs_mod.tail(text, contains="", lines=2) == ["miss", "miss"]


# ---- logs.read_since -----------------------------------------------------------


def test_read_since_offset_at_the_end_and_one_past_it(tmp_path):
    _log(tmp_path, "client.log", b"one\ntwo\n")

    at_end = logs_mod.read_since(tmp_path, "client.log", offset=8)
    assert (at_end.text, at_end.next_offset, at_end.restarted) == ("", 8, False)

    past = logs_mod.read_since(tmp_path, "client.log", offset=9)
    assert (past.text, past.next_offset, past.restarted) == ("one\ntwo\n", 8, True)

    with pytest.raises(ValueError, match=r"offset=-1 is not a position"):
        logs_mod.read_since(tmp_path, "client.log", offset=-1)


def test_read_since_limit_of_exactly_one_line_and_of_zero(tmp_path):
    _log(tmp_path, "client.log", b"ab\ncd\n")

    first = logs_mod.read_since(tmp_path, "client.log", offset=0, limit=3)
    assert (first.text, first.next_offset, first.truncated) == ("ab\n", 3, True)

    rest = logs_mod.read_since(tmp_path, "client.log", offset=3, limit=3)
    assert (rest.text, rest.next_offset, rest.truncated) == ("cd\n", 6, False)

    for limit in (0, -1):
        with pytest.raises(ValueError, match=rf"limit={limit} reads nothing"):
            logs_mod.read_since(tmp_path, "client.log", offset=0, limit=limit)


def test_read_since_a_line_longer_than_the_limit_still_progresses(tmp_path):
    _log(tmp_path, "client.log", b"abcdef\n")

    head = logs_mod.read_since(tmp_path, "client.log", offset=0, limit=1)
    assert (head.text, head.next_offset, head.truncated) == ("a", 1, True)

    whole = logs_mod.read_since(tmp_path, "client.log", offset=0, limit=7)
    assert (whole.text, whole.next_offset, whole.truncated) == ("abcdef\n", 7, False)


def test_read_since_an_unterminated_tail_waits_for_its_newline(tmp_path):
    path = _log(tmp_path, "client.log", b"done\npart")

    got = logs_mod.read_since(tmp_path, "client.log", offset=0)
    assert (got.text, got.next_offset) == ("done\n", 5)

    path.write_bytes(b"done\npartial\n")
    later = logs_mod.read_since(tmp_path, "client.log", offset=got.next_offset)
    assert (later.text, later.next_offset) == ("partial\n", 13)


def test_an_empty_log_name_and_a_bare_extension(tmp_path):
    _log(tmp_path, "client.log", b"x\n")

    with pytest.raises(logs_mod.LogError, match=r"'' is not a log filename"):
        logs_mod.read(tmp_path, "")
    # `.log` is a legal file name that is simply absent: missing, not malformed.
    with pytest.raises(logs_mod.LogMissing, match=r"there is no '\.log'"):
        logs_mod.read(tmp_path, ".log")
    assert logs_mod.read(tmp_path, "client.log") == "x\n"


@pytest.mark.xfail(
    _IS_FILE_RAISES_ON_LONG_NAMES,
    strict=True,
    raises=OSError,
    reason=(
        "logs.read/read_since: a .log name longer than NAME_MAX raises a raw "
        "OSError(ENAMETOOLONG) from Path.is_file instead of LogMissing/LogError"
    ),
)
def test_a_log_name_longer_than_the_filesystem_allows_is_a_refusal(tmp_path):
    _log(tmp_path, "client.log", b"x\n")
    long_name = "a" * _NAME_MAX + ".log"

    assert logs_mod.read(tmp_path, "client.log") == "x\n"
    assert logs_mod.read_since(tmp_path, "client.log", offset=0).text == "x\n"

    # OSError is not in server._REFUSALS, so at the MCP surface this arrives as
    # "Error executing tool logs" with the reason only in the server log.
    with pytest.raises(logs_mod.LogError):
        logs_mod.read(tmp_path, long_name)
    with pytest.raises(logs_mod.LogError):
        logs_mod.read_since(tmp_path, long_name, offset=0)


# ---- logs.watch_for (the log_watch tool) ------------------------------------------


def _install_clock(monkeypatch, module, clock: _Clock) -> None:
    monkeypatch.setattr(module.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(module.time, "sleep", clock.sleep)


def test_watch_for_zero_and_negative_timeouts_take_exactly_one_look(
    tmp_path, monkeypatch
):
    _log(tmp_path, "client.log", b"loading\nmod loaded\n")
    clock = _Clock()
    _install_clock(monkeypatch, logs_mod, clock)

    for timeout in (0.0, -5.0):
        missed = logs_mod.watch_for(
            tmp_path, "client.log", contains="crash", timeout=timeout
        )
        assert (missed.matched, missed.polls, missed.next_offset) == (False, 1, 19)

    found = logs_mod.watch_for(tmp_path, "client.log", contains="LOADED", timeout=0)
    assert (found.matched, found.lines, found.polls) == (True, ["mod loaded"], 1)
    assert clock.sleeps == []


def test_watch_for_spends_one_budget_across_its_polls(tmp_path, monkeypatch):
    _log(tmp_path, "client.log", b"quiet\n")
    clock = _Clock()
    _install_clock(monkeypatch, logs_mod, clock)

    got = logs_mod.watch_for(
        tmp_path, "client.log", contains="never", timeout=2.5, poll=1.0
    )
    assert (got.matched, got.polls, got.elapsed) == (False, 4, 2.5)
    assert clock.sleeps == [1.0, 1.0, 0.5]


def test_nan_and_infinity_arrive_intact_through_the_mcp_wire_parser():
    """The SDK's own JSON-RPC parser, not a fixture: a client that writes the
    JSON5 literals NaN or Infinity reaches the tool with a real float NaN/inf,
    so the NaN tests below are about values the server can actually receive."""
    wire = (
        '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":'
        '"log_watch","arguments":{"timeout":%s}}}'
    )
    for literal, check in (("NaN", math.isnan), ("Infinity", math.isinf)):
        message = mcp_types.jsonrpc_message_adapter.validate_json(
            wire % literal, by_name=False
        )
        assert check(message.params["arguments"]["timeout"])

    finite = mcp_types.jsonrpc_message_adapter.validate_json(wire % "60", by_name=False)
    assert finite.params["arguments"]["timeout"] == 60


@pytest.mark.xfail(
    strict=True,
    raises=_Spun,
    reason=(
        "logs.watch_for: timeout=NaN never ends - `left <= 0` is False for NaN "
        "and min(poll, NaN) is poll, so log_watch loops holding the tool lock"
    ),
)
def test_log_watch_with_a_nan_timeout_ends_or_is_refused(tmp_path, monkeypatch):
    _log(tmp_path, "client.log", b"quiet\n")
    clock = _Clock(budget=50)
    _install_clock(monkeypatch, logs_mod, clock)

    control = logs_mod.watch_for(
        tmp_path, "client.log", contains="never", timeout=3.0, poll=1.0
    )
    assert (control.matched, control.polls) == (False, 4)

    clock.sleeps.clear()
    try:
        got = logs_mod.watch_for(
            tmp_path, "client.log", contains="never", timeout=math.nan, poll=1.0
        )
    except ValueError:
        return  # refused up front: fixed
    assert got.polls == 1, f"NaN timeout polled {got.polls} times"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "logs.watch_for: poll<0 is not refused; after one full read it reaches "
        "time.sleep and fails with 'sleep length must be non-negative'"
    ),
)
def test_log_watch_refuses_a_negative_poll_by_name(tmp_path, monkeypatch):
    _log(tmp_path, "client.log", b"quiet\nhit\n")
    clock = _Clock()
    _install_clock(monkeypatch, logs_mod, clock)

    # Control: the same negative poll is harmless when the first look matches,
    # which is why the bug only shows on a wait that has to wait.
    hit = logs_mod.watch_for(tmp_path, "client.log", contains="hit", poll=-1.0)
    assert (hit.matched, hit.lines) == (True, ["hit"])

    with pytest.raises(ValueError, match=r"poll"):
        logs_mod.watch_for(
            tmp_path, "client.log", contains="never", timeout=5.0, poll=-1.0
        )


# ---- Session.wait_until ---------------------------------------------------------


def _waiting_session(tmp_path, monkeypatch, fields: dict) -> list[float]:
    """A Session whose diag always answers `fields`. Returns the timeouts seen."""
    seen: list[float] = []

    def fake_diag(self, *, server=False, target=None, timeout=60.0):
        seen.append(timeout)
        return Diag(fields=dict(fields), records={})

    monkeypatch.setattr(Session, "diag", fake_diag)
    return seen


def _session(tmp_path) -> Session:
    return Session(cfg=_Cfg(tmp_path), mode="server_client", port=7810, player="n43n")


def test_wait_until_zero_timeout_asks_nothing_and_says_so(tmp_path, monkeypatch):
    clock = _Clock()
    _install_clock(monkeypatch, session_mod, clock)
    seen = _waiting_session(tmp_path, monkeypatch, {"items": 0})

    none = _session(tmp_path).wait_until("items", ">=", "1", timeout=0.0, poll=1.0)
    assert (none.matched, none.polls, none.last, none.elapsed) == (False, 0, None, 0.0)
    assert seen == []

    one = _session(tmp_path).wait_until("items", ">=", "0", timeout=4.0, poll=2.0)
    assert (one.matched, one.polls, one.last) == (True, 1, 0)
    assert seen == [4.0]


def test_wait_until_ordering_at_the_boundary_value(tmp_path, monkeypatch):
    clock = _Clock()
    _install_clock(monkeypatch, session_mod, clock)
    _waiting_session(tmp_path, monkeypatch, {"items": 10})
    s = _session(tmp_path)

    assert s.wait_until("items", ">=", "10", timeout=1.0, poll=1.0).matched
    assert s.wait_until("items", "<=", "10", timeout=1.0, poll=1.0).matched
    assert not s.wait_until("items", ">", "10", timeout=1.0, poll=1.0).matched
    assert not s.wait_until("items", "<", "10", timeout=1.0, poll=1.0).matched
    assert s.wait_until("items", "==", "-0", timeout=1.0, poll=1.0).matched is False
    with pytest.raises(TriggerError, match=r"'' is not a number"):
        s.wait_until("items", ">", "", timeout=1.0, poll=1.0)


@pytest.mark.xfail(
    strict=True,
    raises=_Spun,
    reason=(
        "Session.wait_until: timeout=NaN is never spent - `remaining <= 0` and "
        "`left <= 0` are False for NaN, so the poll loop does not end"
    ),
)
def test_wait_until_with_a_nan_timeout_ends_or_is_refused(tmp_path, monkeypatch):
    clock = _Clock(budget=50)
    _install_clock(monkeypatch, session_mod, clock)
    seen = _waiting_session(tmp_path, monkeypatch, {"items": 0})

    control = _session(tmp_path).wait_until("items", ">", "0", timeout=4.0, poll=2.0)
    assert (control.matched, control.polls, control.elapsed) == (False, 2, 4.0)

    seen.clear()
    try:
        got = _session(tmp_path).wait_until(
            "items", ">", "0", timeout=math.nan, poll=2.0
        )
    except ValueError:
        assert seen == [], "refused only after asking the game"
        return
    assert got.polls <= 1, f"NaN timeout polled the game {got.polls} times"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "Session.wait_until: poll<0 is not refused; after one diag round trip "
        "it fails in time.sleep with 'sleep length must be non-negative'"
    ),
)
def test_wait_until_refuses_a_negative_poll_by_name(tmp_path, monkeypatch):
    clock = _Clock()
    _install_clock(monkeypatch, session_mod, clock)
    seen = _waiting_session(tmp_path, monkeypatch, {"items": 0})

    hit = _session(tmp_path).wait_until("items", "==", "0", timeout=5.0, poll=-1.0)
    assert (hit.matched, hit.polls) == (True, 1)

    seen.clear()
    with pytest.raises(ValueError, match=r"poll"):
        _session(tmp_path).wait_until("items", ">", "0", timeout=5.0, poll=-1.0)
    assert seen == [], "the game was asked before the argument was checked"


# ---- session.stop's settle ------------------------------------------------------


class _Windows:
    """A process table a kill can change, and pids it cannot kill."""

    def __init__(self, live: set[int], unkillable: set[int]) -> None:
        self.live = set(live)
        self.unkillable = set(unkillable)

    def run(self, cmd, **kwargs):
        if "/PID" in cmd:
            pid = int(cmd[cmd.index("/PID") + 1])
            if pid not in self.unkillable:
                self.live.discard(pid)

        class Done:
            returncode = 0

        return Done()

    def install(self, monkeypatch) -> None:
        monkeypatch.setattr(
            session_mod, "_pid_table", lambda cfg: {pid: "" for pid in self.live}
        )
        monkeypatch.setattr(session_mod.subprocess, "run", self.run)


def _stopping(tmp_path, monkeypatch, *, unkillable: set[int]) -> Session:
    _Windows({4808}, unkillable).install(monkeypatch)
    sess = _session(tmp_path)
    sess.started = {4808}
    return sess


def test_stop_with_a_zero_settle_checks_once_and_reports_the_survivor(
    tmp_path, monkeypatch
):
    clock = _Clock()
    _install_clock(monkeypatch, session_mod, clock)

    killed = _stopping(tmp_path, monkeypatch, unkillable=set())
    assert session_mod.stop(killed.cfg, killed, settle=0.0) == [4808]

    stuck = _stopping(tmp_path, monkeypatch, unkillable={4808})
    with pytest.raises(session_mod.SessionError, match=r"\[4808\] is still running"):
        session_mod.stop(stuck.cfg, stuck, settle=0.0)
    assert stuck.started == {4808}
    assert clock.sleeps == []


@pytest.mark.xfail(
    strict=True,
    raises=_Spun,
    reason=(
        "session.stop: settle=NaN with a pid that survives taskkill loops "
        "forever - `remaining <= 0` is False for NaN"
    ),
)
def test_stop_with_a_nan_settle_ends_when_a_pid_survives(tmp_path, monkeypatch):
    clock = _Clock(budget=100)
    _install_clock(monkeypatch, session_mod, clock)

    control = _stopping(tmp_path, monkeypatch, unkillable={4808})
    with pytest.raises(session_mod.SessionError, match=r"still running"):
        session_mod.stop(control.cfg, control, settle=1.0)
    assert clock.sleeps == [0.5, 0.5]

    clock.sleeps.clear()
    stuck = _stopping(tmp_path, monkeypatch, unkillable={4808})
    with pytest.raises((session_mod.SessionError, ValueError)):
        session_mod.stop(stuck.cfg, stuck, settle=math.nan)


# ---- api.search / the api_search tool ----------------------------------------------


_MEMBERS = [
    api_mod.Member("Terraria.Main.rain", "field", "bool"),
    api_mod.Member("Terraria.Main.raining", "field", "bool"),
    api_mod.Member("Terraria.Main.maxRaining", "field", "float"),
]


def test_search_limit_of_zero_one_and_past_the_matches():
    assert api_mod.search(_MEMBERS, "rain", limit=0) == []
    assert api_mod.search(_MEMBERS, "rain", limit=1) == [_MEMBERS[0]]
    assert api_mod.search(_MEMBERS, "rain", limit=3) == _MEMBERS
    assert api_mod.search(_MEMBERS, "rain", limit=99) == _MEMBERS
    for blank in ("", "   "):
        with pytest.raises(ValueError, match=r"search needs something"):
            api_mod.search(_MEMBERS, blank)


@pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,
    reason=(
        "api.search: limit<0 is not refused; scored[:-1] silently drops the "
        "worst match and api_search reports truncated=False"
    ),
)
def test_search_refuses_a_negative_limit():
    assert api_mod.search(_MEMBERS, "rain", limit=2) == _MEMBERS[:2]

    with pytest.raises(ValueError, match=r"limit"):
        api_mod.search(_MEMBERS, "rain", limit=-1)


def _api_search(tmp_path, monkeypatch, members, **kwargs):
    index = tmp_path / "api.txt"
    index.write_text("".join(f"{m.path}\t{m.kind}\t{m.type}\n" for m in members))
    monkeypatch.setattr(server_mod, "_cfg", lambda: object())
    monkeypatch.setattr(server_mod.api_mod, "ensure_index", lambda cfg: index)
    return server_mod.api_search(**kwargs)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "server.api_search: truncated is `len(found) == limit`, so exactly "
        "`limit` matches (or limit=0) reports truncated=True with nothing cut"
    ),
)
def test_api_search_reports_truncated_only_when_a_match_was_cut(tmp_path, monkeypatch):
    cut = _api_search(tmp_path, monkeypatch, _MEMBERS, query="rain", limit=2)
    assert (len(cut["matches"]), cut["indexed"], cut["truncated"]) == (2, 3, True)

    room = _api_search(tmp_path, monkeypatch, _MEMBERS, query="rain", limit=4)
    assert (len(room["matches"]), room["truncated"]) == (3, False)

    exact = _api_search(tmp_path, monkeypatch, _MEMBERS, query="rain", limit=3)
    assert (len(exact["matches"]), exact["truncated"]) == (3, False)

    nothing = _api_search(tmp_path, monkeypatch, _MEMBERS, query="zzz", limit=0)
    assert (nothing["matches"], nothing["truncated"]) == ([], False)


# ---- captures ----------------------------------------------------------------------


def _capture_name(index: str, region: str = "full") -> str:
    return f"biomancy-shot-{player_token('n43n')}-{index}-{region}.png"


def _captures(tmp_path: Path, count: int) -> list[str]:
    names = [_capture_name(f"{i:03d}") for i in range(1, count + 1)]
    for age, name in enumerate(names):
        path = tmp_path / name
        path.write_bytes(_png())
        # Strictly increasing mtimes, so "newest" is not decided by a tie.
        stamp = 1_700_000_000 + age
        os.utime(path, (stamp, stamp))
    return names


@pytest.mark.parametrize(
    ("keep", "removed"),
    [(0, 3), (1, 2), (2, 1), (3, 0), (4, 0), (10**9, 0)],
)
def test_prune_keep_from_zero_to_past_the_count(tmp_path, keep, removed):
    names = _captures(tmp_path, 3)

    gone = captures_mod.prune(tmp_path, "Biomancy", keep=keep)

    assert gone == names[:removed]
    assert captures_mod.available(tmp_path, "Biomancy") == names[removed:]


def test_prune_refuses_a_negative_keep_and_deletes_nothing(tmp_path):
    names = _captures(tmp_path, 2)

    with pytest.raises(captures_mod.CaptureError, match=r"keep must be 0 or more"):
        captures_mod.prune(tmp_path, "Biomancy", keep=-1)
    assert captures_mod.available(tmp_path, "Biomancy") == names
    assert captures_mod.prune(tmp_path, "Biomancy", keep=1) == names[:1]


def test_capture_index_must_be_exactly_three_digits(tmp_path):
    pattern = captures_mod.capture_pattern("Biomancy")

    assert pattern.match(_capture_name("000"))
    assert pattern.match(_capture_name("999"))
    assert not pattern.match(_capture_name("99"))
    assert not pattern.match(_capture_name("1000"))
    assert not pattern.match(_capture_name("001", region=""))
    assert not pattern.match(_capture_name("001") + "\n")


def _shooting_session(tmp_path, monkeypatch) -> Session:
    sess = _session(tmp_path)

    def fake_ask(self, command, *, argument=None, target=None, timeout=60.0):
        # Where the game writes: the per-player drop box in the save directory.
        self.cfg.artifact(self.artifacts.shot, server=False).write_bytes(_png())
        return Reply(command=command, text="ok")

    monkeypatch.setattr(Session, "ask", fake_ask)
    return sess


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "Session.shot names capture 1000+ with `{index:03d}` (4 digits) but "
        "capture_pattern needs exactly 3, so captures/read_capture/prune "
        "never see it"
    ),
)
def test_the_thousandth_capture_is_still_a_capture(tmp_path, monkeypatch):
    sess = _shooting_session(tmp_path, monkeypatch)
    drop = sess.cfg.artifact(sess.artifacts.shot, server=False)

    (tmp_path / f"{drop.stem}-998-full.png").write_bytes(_png())
    nine_nine_nine = sess.shot("full", timeout=5.0)
    assert nine_nine_nine.name == f"{drop.stem}-999-full.png"
    assert nine_nine_nine.name in captures_mod.available(tmp_path, "Biomancy")

    # `prune(keep=1)` keeps 999, so the next index still climbs past it: the
    # 1000th capture arrives in ordinary use, not only after 1000 un-pruned.
    assert captures_mod.prune(tmp_path, "Biomancy", keep=1) == [
        f"{drop.stem}-998-full.png"
    ]
    thousandth = sess.shot("full", timeout=5.0)
    assert thousandth.is_file()
    assert thousandth.name in captures_mod.available(tmp_path, "Biomancy")
    assert captures_mod.read(tmp_path, "Biomancy", thousandth.name) == _png()


def test_capture_names_that_are_empty_or_paths_are_refused(tmp_path):
    (name,) = _captures(tmp_path, 1)

    assert captures_mod.read(tmp_path, "Biomancy", name) == _png()
    for bad in ("", "/", "..", f"../{name}", f"/{name}", f"{name}/"):
        with pytest.raises(captures_mod.CaptureError, match=r"is not a capture name"):
            captures_mod.read(tmp_path, "Biomancy", bad)


@pytest.mark.xfail(
    _IS_FILE_RAISES_ON_LONG_NAMES,
    strict=True,
    raises=OSError,
    reason=(
        "captures.contained: a capture-shaped name longer than NAME_MAX raises "
        "a raw OSError(ENAMETOOLONG) from is_file instead of CaptureError"
    ),
)
def test_a_capture_name_longer_than_the_filesystem_allows_is_a_refusal(tmp_path):
    (name,) = _captures(tmp_path, 1)
    long_name = _capture_name("001", region="a" * _NAME_MAX)
    # The pattern accepts it ([a-z]+ is unbounded), so it reaches the disk.
    assert captures_mod.capture_pattern("Biomancy").match(long_name)

    assert captures_mod.read(tmp_path, "Biomancy", name) == _png()
    with pytest.raises(captures_mod.CaptureError, match=r"there is no capture"):
        captures_mod.read(tmp_path, "Biomancy", long_name)


# ---- saves -------------------------------------------------------------------------


def test_snapshot_label_length_one_sixty_four_and_sixty_five():
    check = saves_mod._check_label

    assert check("a") == "a"
    assert check("a" * 64) == "a" * 64
    for bad in ("", "a" * 65, ".a", "-a", "a/b", "a\n"):
        with pytest.raises(saves_mod.SaveError, match=r"is not a usable label"):
            check(bad)


def test_world_stem_at_its_edges():
    assert saves_mod.world_stem(r"C:\Worlds\Alpha.WLD") == "Alpha"
    assert saves_mod.world_stem("a.wld.wld") == "a.wld"
    assert saves_mod.world_stem("Bare") == "Bare"
    for empty in ("", ".wld", "C:\\Worlds\\", "C:/Worlds/.WLD"):
        with pytest.raises(saves_mod.SaveError, match=r"does not name a world"):
            saves_mod.world_stem(empty)


# ---- parsers with a stated maximum ---------------------------------------------------


def test_diag_counters_up_to_twenty_digits_and_not_one_more():
    twenty = "1" + "0" * 19
    parsed = diag_mod.parse(
        f"a: {twenty}\nb: {twenty}0\nc: -0\nd: 007\ne: 0\nf: -1\ng:\nh: "
    )

    assert parsed == {
        "a": 10**19,
        "b": twenty + "0",
        "c": 0,
        "d": "007",
        "e": 0,
        "f": -1,
        "g": "",
        "h": "",
    }
    assert diag_mod.parse("") == {}
    assert diag_mod.side_of({"side": ""}) == "unknown"
    assert diag_mod.side_of({"side": "client netmode=1"}) == "client"


def test_build_counts_up_to_ten_digits():
    ok = build_mod.interpret("Compilation finished with 0 errors and 0 warnings")
    assert (ok.ok, ok.errors, ok.warnings) == (True, 0, 0)

    big = build_mod.interpret(
        "Compilation finished with 2147483647 errors and 1 warning"
    )
    assert (big.ok, big.errors, big.warnings) == (False, 2147483647, 1)

    empty = build_mod.interpret("")
    assert (empty.ok, empty.errors, empty.game_was_open) == (False, 0, False)


def test_pid_parsing_takes_ten_digits_and_drops_eleven():
    parsed = session_mod.parse_pid_stamps(
        "0 a\r\n4294967295 b\n12345678901 c\n\n  \n42\n"
    )

    assert parsed == {0: "a", 4294967295: "b", 42: ""}
    assert session_mod.parse_pids("") == set()


def test_request_id_hex_from_four_to_thirty_two():
    published = CommandSet(commands=(Command("diag", False),), tagged_replies=True)

    for good in ("r-" + "a" * 4, "r-" + "0" * 32):
        assert compose("diag", commands=published, request_id=good) == f"diag#{good}"
    for bad in ("r-" + "a" * 3, "r-" + "a" * 33, "r-", "r-ABCD"):
        with pytest.raises(TriggerError, match=r"is not a request id"):
            compose("diag", commands=published, request_id=bad)


def test_player_token_for_empty_blank_one_char_and_punctuation():
    assert player_token(None) is None
    assert player_token("") is None
    assert player_token("   ") is None
    assert player_token("a").startswith("a-")
    assert player_token("!!!").startswith("player-")
    assert len(player_token("a")) == len("a-") + 4


def test_player_header_name_that_exactly_fills_the_bytes_read():
    """Header is 24 bytes, then a one-byte length, the name, and a difficulty
    byte: a 6-byte name ends exactly at byte 32, the end of two AES blocks."""
    six = plr_bytes("abcdef", difficulty=3)
    assert inventory_mod.parse_player_header(six[:32]) == ("abcdef", "journey")

    seven = plr_bytes("abcdefg", difficulty=1)
    with pytest.raises(inventory_mod.PlayerFileError, match=r"7 bytes does not fit"):
        inventory_mod.parse_player_header(seven[:32])
    assert inventory_mod.parse_player_header(seven[:48]) == ("abcdefg", "mediumcore")

    for short in (b"", b"x" * 15):
        with pytest.raises(inventory_mod.PlayerFileError, match=r"too short"):
            inventory_mod.parse_player_header(short)
    with pytest.raises(inventory_mod.PlayerFileError, match=r"no relogic"):
        inventory_mod.parse_player_header(six[:16])
