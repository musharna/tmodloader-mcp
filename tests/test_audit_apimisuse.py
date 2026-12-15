"""API misuse: calls in the wrong order, twice, with the wrong values, or after
the thing they act on has been stopped - and whether the answer is a clear
refusal rather than a silent wrong result.

Two kinds of test live here.

PINNED BEHAVIOUR (plain tests): the lifecycle guards at the tool boundary
(nothing before `launch`, nothing after `stop`, no second `launch`, a `stop`
that can be repeated) and `session.stop` being safe to call twice. None of
these had a test that drove the ordering itself - each refusal string existed
and nothing called the tool in the wrong order to see it.

KNOWN DEFECTS (strict xfail): each reproduces a misuse that is accepted when
it should be refused, and asserts the refusal a fix would give. `raises=`
pins the failure to the stated reason, so an unrelated crash in one of them
reads as a failure rather than as the expected bug. Every test, both kinds,
carries a positive control: the legitimate call on the same fixture works,
so a refusal cannot pass by refusing everything.

Unit tests only: no game, no server process, no `live_*` check. The one
system boundary crossed for real is the MCP server's own argument validation
(`mcp.call_tool`), in-process.
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from tmodloader_mcp import api as api_mod
from tmodloader_mcp import diag as diag_mod
from tmodloader_mcp import logs as logs_mod
from tmodloader_mcp import server as server_mod
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.commands import parse_published
from tmodloader_mcp.session import Session, SessionError, Watch
from tmodloader_mcp.triggers import Reply, TriggerError, artifacts_for

# ---- doubles ----------------------------------------------------------------


class FakeCfg:
    """The Config fields `Session`, `launch` and `stop` touch, rooted in tmp."""

    def __init__(self, root: Path, mod_name: str = "Biomancy"):
        self.root = root
        self.save_dir = root
        self.dotnet = Path("/fake/dotnet")
        self.tml_dir = Path("/fake/tml")
        self.taskkill = Path("/fake/taskkill")
        self.powershell = Path("/fake/powershell")
        self.world_win = r"C:\fake\World.wld"
        self.mod_name = mod_name
        self.artifacts = artifacts_for(mod_name)

    def artifact(self, name: str, *, server: bool) -> Path:
        return self.root / (f"server-{name}" if server else name)


#: What the published command list says, as the mod writes it.
_PUBLISHED = "diag\tnoarg\tdump state\ngive\targ\tgive an item\n"


class FakeSession:
    """What the tool layer holds as `_session`: answers every verb plausibly."""

    def __init__(self, player: str = "n43n"):
        self.mode = "server_client"
        self.port = 7810
        self.player = player
        self.world = r"C:\Worlds\Fake.wld"
        self.started = {4808}
        self.joined: list[str] = []

    def ask(self, command, *, target=None, argument=None, server=False, timeout=60.0):
        return Reply(command=command, text="ok")

    def diag(self, *, server=False, target=None, timeout=60.0):
        return diag_mod.Diag(fields={"side": "client netmode=1"}, records={})

    def shot(self, region, *, target=None, timeout=60.0):
        return Path(f"/save/biomancy-shot-n43n-003f-001-{region}.png")

    def wait_until(self, field, op, value=None, **kwargs):
        return Watch(matched=True, elapsed=0.0, polls=1, last=3)

    def commands(self, *, server=False):
        return parse_published(_PUBLISHED)


class Lifecycle:
    """`session_mod.launch/stop/join` replaced by doubles that count calls.

    The tool functions themselves - and the module-global `_session` they
    guard - are the real ones. Only the parts that would spawn or kill a
    process are stood in for.
    """

    def __init__(self, monkeypatch):
        self.launched: list[FakeSession] = []
        self.stopped: list[FakeSession] = []
        #: Set to an exception to make the next `stop` raise it once.
        self.stop_failure: BaseException | None = None
        monkeypatch.setattr(server_mod, "_session", None)
        monkeypatch.setattr(server_mod, "_last_world", None)
        monkeypatch.setattr(server_mod, "_cfg", lambda: object())
        monkeypatch.setattr(server_mod.session_mod, "launch", self._launch)
        monkeypatch.setattr(server_mod.session_mod, "stop", self._stop)
        monkeypatch.setattr(server_mod.session_mod, "join", self._join)

    def _launch(self, cfg, mode, *, port, player, world, timeout):
        sess = FakeSession(player)
        self.launched.append(sess)
        return sess

    def _stop(self, cfg, sess, *, settle=session_mod.KILL_SETTLE):
        if self.stop_failure is not None:
            failure, self.stop_failure = self.stop_failure, None
            raise failure
        self.stopped.append(sess)
        return sorted(sess.started)

    def _join(self, cfg, sess, player, *, timeout):
        sess.joined.append(player)
        return sess


@pytest.fixture
def lifecycle(monkeypatch):
    return Lifecycle(monkeypatch)


_NO_SESSION = "no session — call `launch` first"


# ---- the tool boundary: order ------------------------------------------------

#: Every tool that needs a running session, the call, and what it returns when
#: one is running. A list rather than one test per tool so a tool added later
#: without the guard is one line here rather than a test nobody wrote.
_SESSION_TOOLS = [
    ("trigger", lambda: server_mod.trigger("diag"), lambda out: out["text"] == "ok"),
    ("diag", lambda: server_mod.diag(), lambda out: out["side"] == "client"),
    (
        "shot",
        lambda: server_mod.shot("full"),
        lambda out: out["path"].endswith("-001-full.png"),
    ),
    (
        "wait_until",
        lambda: server_mod.wait_until("vats", ">=", "3"),
        lambda out: out["matched"] is True and out["last"] == 3,
    ),
    (
        "commands",
        lambda: server_mod.commands(),
        lambda out: [c["name"] for c in out["commands"]] == ["diag", "give"],
    ),
    (
        "join",
        lambda: server_mod.join("tst2"),
        lambda out: out["joined"] == ["tst2"],
    ),
]


@pytest.mark.parametrize(
    ("tool", "call", "answered"), _SESSION_TOOLS, ids=[t[0] for t in _SESSION_TOOLS]
)
def test_a_session_tool_refuses_before_launch_works_during_and_refuses_after_stop(
    lifecycle, tool, call, answered
):
    """The whole lifecycle in order, for each tool that needs a game.

    Before `launch` and after `stop` the refusal must be the instruction a
    caller can act on, surfaced as a ToolError so the text reaches the model
    (a bare RuntimeError is masked by mcp 2.1). In between, the same call
    must answer - the positive control that keeps "refuses everything" from
    passing.
    """
    with pytest.raises(ToolError) as before:
        call()
    assert str(before.value) == _NO_SESSION

    server_mod.launch()
    assert answered(call()), f"{tool} did not answer with a session running"

    stopped = server_mod.stop()
    assert stopped == {"killed_pids": [4808], "note": None}

    with pytest.raises(ToolError) as after:
        call()
    assert str(after.value) == _NO_SESSION, (
        f"{tool} after `stop` must refuse the way it does before `launch` - "
        "the stopped session is gone, not merely idle"
    )


def test_a_second_launch_is_refused_and_the_first_session_survives(lifecycle):
    """Two games would share one save directory and eat each other's triggers.

    The refusal must leave the FIRST session in place: a guard that cleared
    `_session` on its way out would orphan the game that is running.
    """
    first = server_mod.launch(player="n43n")
    assert first["player"] == "n43n"

    with pytest.raises(ToolError) as refused:
        server_mod.launch(player="other")
    assert str(refused.value) == (
        "a session is already running. Call `stop` first — two instances "
        "share one save directory and consume each other's trigger files."
    )

    assert len(lifecycle.launched) == 1, "the refused launch still spawned"
    assert server_mod.status()["player"] == "n43n"

    # Positive control: after `stop`, a launch is no longer refused.
    server_mod.stop()
    again = server_mod.launch(player="other")
    assert again["player"] == "other"
    assert len(lifecycle.launched) == 2


def test_stop_twice_is_a_no_op_the_second_time(lifecycle):
    """`stop` is the thing a caller reaches for when unsure, so twice is normal."""
    server_mod.launch()

    first = server_mod.stop()
    second = server_mod.stop()

    assert first == {"killed_pids": [4808], "note": None}
    assert second == {"killed_pids": [], "note": "no session was running"}
    assert len(lifecycle.stopped) == 1, "the second stop killed something again"


def test_a_stop_that_fails_keeps_the_session_so_stop_can_be_retried(lifecycle):
    """A survivor must stay owned. Releasing `_session` on a failed stop would
    leave a running game nobody can stop, and the next launch refusing over it.
    """
    server_mod.launch()
    lifecycle.stop_failure = SessionError("4808 is still running")

    with pytest.raises(ToolError, match=r"\A4808 is still running\Z"):
        server_mod.stop()

    # Still a session: tools work, and a retry stops it.
    assert server_mod.trigger("diag")["ok"] is True
    assert server_mod.stop() == {"killed_pids": [4808], "note": None}
    with pytest.raises(ToolError) as after:
        server_mod.trigger("diag")
    assert str(after.value) == _NO_SESSION


def test_restart_with_nothing_running_is_refused_and_works_once_launched(
    lifecycle, monkeypatch
):
    """`restart` reuses the running session's settings, so with none there is
    nothing to reuse - and it must say so rather than launch with defaults."""
    with pytest.raises(ToolError) as refused:
        server_mod.restart(build=False)
    assert str(refused.value) == (
        "no session to restart — `restart` reuses the running session's "
        "mode, port, player and world, and there is none. Call `launch`."
    )
    assert lifecycle.launched == []

    server_mod.launch(player="n43n")
    out = server_mod.restart(build=False)

    assert out["killed_pids"] == [4808]
    assert out["player"] == "n43n"
    assert len(lifecycle.launched) == 2
    assert lifecycle.stopped == [lifecycle.launched[0]]


def test_a_restart_whose_stop_fails_keeps_the_running_session(lifecycle):
    """The stop half of `restart` failing must not drop the session either."""
    server_mod.launch()
    lifecycle.stop_failure = SessionError("4808 is still running")

    with pytest.raises(ToolError, match=r"\A4808 is still running\Z"):
        server_mod.restart(build=False)

    assert len(lifecycle.launched) == 1, "relaunched over a game that survived"
    assert server_mod.status()["running"] is True
    # Positive control: the same restart goes through once stop does.
    assert server_mod.restart(build=False)["killed_pids"] == [4808]


def test_a_failed_launch_leaves_no_session_behind(lifecycle, monkeypatch):
    """A launch that raised must not leave a half-session the next call trusts."""

    def failing(cfg, mode, **kwargs):
        raise SessionError("no live heartbeat within 1s")

    monkeypatch.setattr(server_mod.session_mod, "launch", failing)
    with pytest.raises(ToolError, match=r"\Ano live heartbeat within 1s\Z"):
        server_mod.launch()

    with pytest.raises(ToolError) as after:
        server_mod.diag()
    assert str(after.value) == _NO_SESSION

    # Positive control: the next launch is not refused as "already running".
    monkeypatch.setattr(server_mod.session_mod, "launch", lifecycle._launch)
    assert server_mod.launch()["player"] == "n43n"


# ---- session.stop: twice, and on nothing ---------------------------------------


def test_session_stop_twice_kills_once_and_returns_nothing_the_second_time(
    tmp_path, monkeypatch
):
    """The library `stop` is also called twice in practice (launch's unwind,
    then the caller's own). The second call must not re-issue taskkill against
    a pid that may by now belong to somebody else's game."""
    live = {4808, 9999}
    killed: list[int] = []

    def run(cmd, **kwargs):
        pid = int(cmd[cmd.index("/PID") + 1])
        killed.append(pid)
        live.discard(pid)

        class Done:
            returncode = 0

        return Done()

    monkeypatch.setattr(
        session_mod, "_pid_table", lambda cfg: {pid: "" for pid in live}
    )
    monkeypatch.setattr(session_mod.subprocess, "run", run)

    cfg = FakeCfg(tmp_path)
    sess = Session(cfg=cfg, mode="server_client", port=7810, player="n43n")
    sess.started = {4808}

    assert session_mod.stop(cfg, sess, settle=0.5) == [4808]
    assert session_mod.stop(cfg, sess, settle=0.5) == []
    assert session_mod.stop(cfg, None) == []

    assert killed == [4808], "the second stop aimed a kill again"
    assert live == {9999}, "a pid this session never started was touched"
    assert sess.started == set()


# ---- known defects (strict xfail) ---------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="api.search(limit=-1) silently drops the last match instead of refusing",
)
def test_a_negative_search_limit_is_refused_rather_than_dropping_the_last_match():
    """`scored[:limit]` with a negative limit is a slice from the END.

    `api.search(members, "rain", limit=-1)` returns every match but the worst
    one, and the `api_search` tool reports `truncated: false` beside it - a
    complete-looking answer with a member silently missing. `logs.tail`
    refuses `lines=-1` for exactly this reason (`kept[-lines:]`).
    """
    members = [
        api_mod.Member(f"Terraria.Main.rain{i}", "field", "int") for i in range(3)
    ]

    # Positive control: a real limit returns the best `limit` matches.
    assert [m.path for m in api_mod.search(members, "rain", limit=2)] == [
        "Terraria.Main.rain0",
        "Terraria.Main.rain1",
    ]

    try:
        got = api_mod.search(members, "rain", limit=-1)
    except ValueError as refused:
        assert "limit" in str(refused)
    else:
        raise AssertionError(
            f"limit=-1 was accepted and returned {[m.path for m in got]}: every "
            "match but the last, with nothing saying one was dropped"
        )


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="logs.watch_for(poll<0) leaks time.sleep's ValueError, not naming poll",
)
def test_a_negative_log_watch_poll_is_refused_by_name(tmp_path):
    """`watch_for(poll=-1)` reads once, then `time.sleep(min(-1, left))` raises
    "sleep length must be non-negative" - a message about a call the caller
    never made, naming no argument. And only when the line is NOT already
    there: with a match on the first read the same bad argument is accepted.
    """
    log = tmp_path / logs_mod.LOG_DIR / "client.log"
    log.parent.mkdir()
    log.write_text("mod loaded\n")

    # Positive control: the same watch with a real poll finds the line.
    found = logs_mod.watch_for(
        tmp_path, "client.log", contains="mod loaded", timeout=5.0, poll=0.01
    )
    assert found.matched is True
    assert found.lines == ["mod loaded"]

    with pytest.raises(ValueError, match=r"\bpoll\b"):
        logs_mod.watch_for(
            tmp_path, "client.log", contains="never written", timeout=5.0, poll=-1
        )


def _diag_reading(calls: list, vats: int):
    def diag(self, *, server=False, target=None, timeout=60.0):
        calls.append(timeout)
        return diag_mod.Diag(fields={"vats": vats}, records={})

    return diag


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Session.wait_until(poll<0) runs one diag, then leaks sleep's ValueError",
)
def test_a_negative_wait_until_poll_is_refused_before_the_game_is_asked(
    tmp_path, monkeypatch
):
    """`wait_until` refuses a bad operator or a missing value before the first
    poll (`_check_comparison`), so a comparison no state can satisfy costs no
    round trip. A negative `poll` gets no such check: one full diag round trip
    is spent, then `time.sleep(-1)` raises a ValueError naming nothing the
    caller passed - surfaced by the tool as "sleep length must be
    non-negative".
    """
    calls: list = []
    sess = Session(cfg=FakeCfg(tmp_path), mode="server_client", port=1, player="n43n")
    monkeypatch.setattr(Session, "diag", _diag_reading(calls, vats=6))

    # Positive control: a satisfiable wait with a real poll matches at once.
    got = sess.wait_until("vats", ">=", "6", timeout=5.0, poll=0.01)
    assert (got.matched, got.polls, got.last) == (True, 1, 6)

    calls.clear()
    with pytest.raises((TriggerError, ValueError), match=r"\bpoll\b"):
        sess.wait_until("vats", ">", "99", timeout=5.0, poll=-1)
    assert calls == [], "the game was asked before a bad poll was refused"


class _Spun(BaseException):
    """Raised by the stand-in sleep once a wait has gone round too often.

    BaseException so nothing on the path - the tool's refusal wrapper, the
    MCP dispatcher - can catch it and turn a hang into an ordinary result.
    """


@pytest.mark.xfail(
    strict=True,
    raises=_Spun,
    reason="log_watch(timeout='NaN') passes MCP validation and never returns",
)
def test_a_nan_log_watch_timeout_is_refused_at_the_tool_boundary(tmp_path, monkeypatch):
    """`deadline - now` is NaN, `NaN <= 0` is False, so `watch_for` never
    breaks out. pydantic's float accepts the string "NaN" (and JSON's
    non-standard `NaN`), so a client can send it. The tool then holds the
    server-wide `_ONE_AT_A_TIME` lock for good: every later call, `stop`
    included, waits behind it.

    Driven through `mcp.call_tool`, the server's real argument validation,
    with only `time.sleep` stood in for - it counts, and aborts the run once
    the loop has clearly not ended on its own.
    """
    log = tmp_path / logs_mod.LOG_DIR / "client.log"
    log.parent.mkdir()
    log.write_text("mod loaded\n")

    class Cfg:
        tml_dir = tmp_path

    monkeypatch.setattr(server_mod, "_cfg", lambda: Cfg())

    slept: list[float] = []

    def sleep(seconds):
        slept.append(seconds)
        if len(slept) > 200:
            raise _Spun(f"{len(slept)} polls and still waiting")

    monkeypatch.setattr(logs_mod.time, "sleep", sleep)

    def watch(**args):
        return asyncio.run(
            server_mod.mcp.call_tool(
                "log_watch",
                {"name": "client.log", "contains": "never written", **args},
            )
        )

    # Positive control: a finite budget that is spent returns matched=false.
    done = watch(timeout=0.0, poll=0.01)
    assert done.structured_content["matched"] is False
    assert done.structured_content["polls"] == 1

    assert slept == [], "a zero budget slept anyway"

    with pytest.raises(ToolError, match=r"\btimeout\b"):
        watch(timeout="NaN", poll=0.01)
    assert len(slept) <= 1, f"a refused NaN still polled {len(slept)} times"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="session.launch accepts port -1/70000 and spawns the game with it",
)
@pytest.mark.parametrize("port", [-1, 70000])
def test_an_impossible_port_is_refused_before_anything_is_spawned(
    tmp_path, monkeypatch, port
):
    """`launch` checks the world path and the character name BEFORE spawning,
    because each otherwise fails as a five-minute readiness timeout that
    blames the heartbeat. The port gets no check: `-port -1` and
    `-port 70000` go to the server's command line as given, and the session
    addresses its server as `port-1` / `port70000`.
    """
    spawned: list[list[str]] = []
    monkeypatch.setattr(session_mod, "_pid_table", lambda cfg: {})
    monkeypatch.setattr(
        session_mod.subprocess, "Popen", lambda cmd, **kw: spawned.append(cmd)
    )
    monkeypatch.setattr(session_mod, "_wait_ready", lambda *a, **k: None)
    cfg = FakeCfg(tmp_path)

    # Positive control: a real port launches and reaches the server's argv.
    sess = session_mod.launch(cfg, "server_client", port=7810, player="n43n")
    assert sess.port == 7810
    server_cmd = spawned[0]
    assert server_cmd[server_cmd.index("-port") + 1] == "7810"

    spawned.clear()
    try:
        session_mod.launch(cfg, "server_client", port=port, player="n43n")
    except SessionError as refused:
        assert "port" in str(refused)
    else:
        raise AssertionError(
            f"port={port} was accepted and {len(spawned)} process(es) spawned "
            f"with -port {port}"
        )
    assert spawned == [], "a process was spawned for a port that cannot exist"


def _answer_like_the_game(cfg: FakeCfg, reply: str, timeout: float) -> threading.Thread:
    """A stand-in game: wait for the trigger, consume it, write the reply.

    Waits on the FILE rather than on a timer, so it answers as soon as the
    request lands however slow the host is.
    """
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)
    result = cfg.artifact(artifacts_for(cfg.mod_name, "n43n").result, server=False)

    def serve():
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if trigger.is_file():
                trigger.unlink()
                result.write_text(reply)
                return
            time.sleep(0.01)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return thread


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="ask(timeout<0) writes the request to the trigger, then reports failure",
)
def test_a_negative_ask_timeout_is_refused_before_the_request_is_written(tmp_path):
    """`ask("give", argument="dirt", timeout=-1)` claims the trigger - the
    request is now on disk where the game will serve it - and only then
    notices there is no time left, raising "the game may still answer it".
    A `give` the caller's own impossible argument doomed is still carried out,
    and the advised retry would carry it out twice.

    The capture path already gets this right: there the budget is checked
    before the trigger is written and "NOTHING OF THIS REQUEST IS ON DISK".
    """
    cfg = FakeCfg(tmp_path)
    cfg.artifact(cfg.artifacts.commands, server=False).write_text(_PUBLISHED)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)
    sess = Session(cfg=cfg, mode="server_client", port=7810, player="n43n")

    # Positive control: a real timeout gets the game's answer, and the
    # trigger has been consumed.
    game = _answer_like_the_game(cfg, "gave dirt\n", timeout=10.0)
    reply = sess.ask("give", argument="dirt", timeout=10.0)
    game.join(timeout=10.0)
    assert reply == Reply(command="give", text="gave dirt", note=None)
    assert not trigger.exists()

    with pytest.raises((TriggerError, ValueError), match=r"\btimeout\b"):
        sess.ask("give", argument="dirt", timeout=-1)
    assert not trigger.exists(), (
        f"the refused request is on the trigger for the game to serve: "
        f"{trigger.read_text()!r}"
    )
