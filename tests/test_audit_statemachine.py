"""State-machine audit: every lifecycle this harness keeps, driven through its
transitions - including the illegal ones and the repeated ones.

Four machines live here, and each was read before it was tested:

- The SESSION (`session.launch` / `join` / `stop`): no session -> launched ->
  joined -> stopped, with a stop that leaves a survivor keeping the session
  owned, and a failed launch or join leaving no trace in the state it failed
  to change.
- The SERVER'S HOLD ON IT (`server._session`, read back by `status`):
  launch twice, stop twice, restart with nothing running, restart whose stop,
  build or relaunch fails part way.
- The TRIGGER SLOT (`Session._claim`): free -> claimed by this session ->
  claimed too late -> retried against its own request.
- The RESTORE RECORD (`saves.restore_state`): none -> mixed -> restored,
  the "unchanged" latch, and a record holding a state that is not one.

Every refusal is paired, in the same test, with the legitimate transition
succeeding, so a guard that refused everything would fail here too.

Two tests are strict xfails. Each reproduces a defect found in this audit and
names it in its `reason`; neither is fixed here, because this change is
test-only by constraint.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fake_popen import handing_back
from mcp.server.mcpserver.exceptions import ToolError

from tmodloader_mcp import config as config_mod
from tmodloader_mcp import diag as diag_mod
from tmodloader_mcp import saves
from tmodloader_mcp import server as server_mod
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.build import BuildResult
from tmodloader_mcp.session import Session
from tmodloader_mcp.triggers import TriggerError, artifacts_for

WORLD_WIN = r"C:\fake\World.wld"

#: Short enough that a verified stop costs the suite nothing, and still a real
#: bound the settle loop has to honour.
SETTLE = 0.05


# ---- doubles ---------------------------------------------------------------


class FakeCfg:
    """The Config fields the session paths touch, with the real naming rule."""

    def __init__(self, root: Path, mod_name: str = "Biomancy"):
        self.root = root
        self.dotnet = Path("/fake/dotnet")
        self.tml_dir = Path("/fake/tml")
        self.taskkill = Path("/fake/taskkill")
        self.powershell = Path("/fake/powershell")
        self.world_win = WORLD_WIN
        self.mod_name = mod_name
        self.artifacts = artifacts_for(mod_name)

    def artifact(self, name: str, *, server: bool) -> Path:
        return self.root / (f"server-{name}" if server else name)


class FakeWindows:
    """A process table that a kill really changes, and a spawn really adds to.

    `spawns` is consumed in order: each `Popen` adds the next batch of pids, so
    a test can say exactly which numbers each launch or join produced.
    `on_spawn` runs after the pids appear - it is where a fake mod writes the
    heartbeat a client would write once its world loaded.
    """

    def __init__(self, live: set[int], *, spawns=(), unkillable=frozenset()):
        self.live = set(live)
        self.spawns = [set(batch) for batch in spawns]
        self.unkillable = set(unkillable)
        self.aimed: list[int] = []
        self.commands: list[list[str]] = []
        self.on_spawn = None

    def run(self, cmd, **kwargs):
        if "/PID" in cmd:
            pid = int(cmd[cmd.index("/PID") + 1])
            self.aimed.append(pid)
            if pid not in self.unkillable:
                self.live.discard(pid)

        class Done:
            returncode = 0

        return Done()

    def popen(self, cmd, **kwargs):
        self.commands.append(list(cmd))
        if self.spawns:
            self.live |= self.spawns.pop(0)
        if self.on_spawn is not None:
            self.on_spawn(cmd)

    def install(self, monkeypatch) -> None:
        monkeypatch.setattr(
            session_mod, "_pid_table", lambda cfg: {pid: "" for pid in self.live}
        )
        monkeypatch.setattr(session_mod.subprocess, "run", self.run)
        monkeypatch.setattr(session_mod.subprocess, "Popen", handing_back(self.popen))


def _ready_heartbeat(path: Path) -> None:
    """A client heartbeat as the mod writes it once a world is loaded."""
    path.write_text("dedServ: False\nworld-ready: True\n", encoding="utf-8")


def _heartbeat_of(cfg: FakeCfg, player: str) -> Path:
    return cfg.artifact(artifacts_for(cfg.mod_name, player).heartbeat, server=False)


def _short_sleeps(monkeypatch) -> None:
    """Keep the join wait's 2 s poll from costing the suite seconds, while
    still yielding - the loop ends on `time.monotonic()`, so a no-op sleep
    would spin rather than shorten anything."""
    real_sleep = time.sleep
    monkeypatch.setattr(session_mod.time, "sleep", lambda s: real_sleep(min(s, 0.01)))


def _running_session(cfg: FakeCfg) -> Session:
    return Session(
        cfg=cfg,
        mode="server_client",
        port=7810,
        player="n43n",
        world=WORLD_WIN,
        started={4808, 5150},
    )


# ---- session: launch -------------------------------------------------------


def test_a_failed_launch_leaves_nothing_behind_so_the_next_launch_starts(
    monkeypatch, tmp_path
):
    """failed launch -> launch. The unwind is what makes the retry legal: a
    failed launch that left its processes up would make the next one refuse
    "already running", which is the illegal transition this test also drives
    by leaving a survivor on purpose."""
    cfg = FakeCfg(tmp_path)
    windows = FakeWindows(set(), spawns=[{7001}, {7002}, {7003}, {7004}])
    windows.install(monkeypatch)

    calls = {"n": 0}

    def ready_on_second_launch(cfg_, *, mode, player, timeout, port):
        calls["n"] += 1
        if calls["n"] == 1:
            raise session_mod.SessionError("no live heartbeat within 1s")

    monkeypatch.setattr(session_mod, "_wait_ready", ready_on_second_launch)

    with pytest.raises(session_mod.SessionError, match="no live heartbeat within 1s"):
        session_mod.launch(cfg, "server_client", world=WORLD_WIN, timeout=1.0)

    assert windows.aimed == [7001, 7002], "the failed launch did not kill its spawns"
    assert windows.live == set()

    # POSITIVE CONTROL: the very next launch is legal and owns exactly its own.
    session = session_mod.launch(cfg, "server_client", world=WORLD_WIN, timeout=1.0)
    assert session.started == {7003, 7004}
    assert session.joined == []
    assert (session.mode, session.port, session.player, session.world) == (
        "server_client",
        7810,
        "n43n",
        WORLD_WIN,
    )

    # ILLEGAL: launching over the game just started is refused, by pid, and
    # spawns nothing.
    spawned_before = len(windows.commands)
    with pytest.raises(
        session_mod.SessionError,
        match=r"already running \(pids \[7003, 7004\]\)",
    ):
        session_mod.launch(cfg, "server_client", world=WORLD_WIN, timeout=1.0)
    assert len(windows.commands) == spawned_before
    assert windows.live == {7003, 7004}


# ---- session: stop ---------------------------------------------------------


def test_stop_twice_kills_once_and_the_second_stop_is_an_empty_success(monkeypatch):
    """stopped -> stop. A repeated stop must neither re-aim taskkill nor
    claim to have killed anything a second time."""
    windows = FakeWindows({4808, 5150, 9999})
    windows.install(monkeypatch)
    cfg = FakeCfg(Path("/nonexistent-audit-root"))
    session = _running_session(cfg)

    first = session_mod.stop(cfg, session, settle=SETTLE)

    assert first == [4808, 5150]
    assert session.started == set()
    assert windows.aimed == [4808, 5150]
    assert windows.live == {9999}, "stop reached a game this session never started"

    second = session_mod.stop(cfg, session, settle=SETTLE)

    assert second == []
    assert windows.aimed == [4808, 5150], "the repeated stop aimed taskkill again"
    assert session.started == set()


def test_a_survivor_keeps_the_session_owned_and_the_retry_finishes_it(monkeypatch):
    """running -> stop (survivor) -> stop -> stopped.

    The failed stop must keep EXACTLY the survivor - not the pid that died,
    not nothing - so the retry aims at the one process left and only it."""
    windows = FakeWindows({4808, 5150}, unkillable={5150})
    windows.install(monkeypatch)
    cfg = FakeCfg(Path("/nonexistent-audit-root"))
    session = _running_session(cfg)

    with pytest.raises(session_mod.SessionError, match=r"\[5150\] is still running"):
        session_mod.stop(cfg, session, settle=SETTLE)

    assert session.started == {5150}
    assert windows.aimed == [4808, 5150]

    # POSITIVE CONTROL: once the process can die, the retry kills it and
    # reports only it.
    windows.unkillable.clear()
    assert session_mod.stop(cfg, session, settle=SETTLE) == [5150]
    assert session.started == set()
    assert windows.aimed == [4808, 5150, 5150]


def test_a_game_that_already_exited_stops_as_nothing_killed(monkeypatch):
    """running (processes gone on their own) -> stop. The pids leave the
    session without a kill being aimed at them, and the result does not claim
    a kill that never happened. Positive control: a live one beside them IS
    killed and reported."""
    windows = FakeWindows({5150})
    windows.install(monkeypatch)
    cfg = FakeCfg(Path("/nonexistent-audit-root"))
    session = _running_session(cfg)  # 4808 is no longer in the table

    assert session_mod.stop(cfg, session, settle=SETTLE) == [5150]
    assert windows.aimed == [5150]
    assert session.started == set()


# ---- session: join ---------------------------------------------------------


def _joinable(monkeypatch, tmp_path, *, spawns):
    cfg = FakeCfg(tmp_path)
    windows = FakeWindows({4808, 5150}, spawns=spawns)
    windows.install(monkeypatch)
    _short_sleeps(monkeypatch)
    return cfg, _running_session(cfg), windows


def _client_writes_its_heartbeat(cfg: FakeCfg):
    """`on_spawn` for a client that loads: it writes its OWN tokened
    heartbeat, named after the `-player` it was started with."""

    def write(cmd):
        _ready_heartbeat(_heartbeat_of(cfg, cmd[cmd.index("-player") + 1]))

    return write


def test_a_failed_join_can_be_retried_and_the_retry_is_recorded_once(
    monkeypatch, tmp_path
):
    """running -> join (fails) -> join (succeeds) -> stop.

    A failed join must change nothing it did not finish: `joined` stays empty
    and its pid is killed and not adopted. The retry is then legal - the name
    is not "already in this session" - and the stop that follows reaches the
    joined client along with the rest."""
    cfg, session, windows = _joinable(monkeypatch, tmp_path, spawns=[{6100}, {6200}])

    with pytest.raises(session_mod.SessionError, match="world-ready heartbeat"):
        session_mod.join(cfg, session, "tst2", timeout=0.2)

    assert session.joined == []
    assert session.started == {4808, 5150}
    assert windows.aimed == [6100]

    windows.on_spawn = _client_writes_its_heartbeat(cfg)
    session_mod.join(cfg, session, "tst2", timeout=5.0)

    assert session.joined == ["tst2"]
    assert session.started == {4808, 5150, 6200}

    # ILLEGAL now: the same name a second time, in another casing.
    with pytest.raises(session_mod.SessionError, match="already in this session"):
        session_mod.join(cfg, session, "TST2", timeout=5.0)
    assert session.joined == ["tst2"]

    assert session_mod.stop(cfg, session, settle=SETTLE) == [4808, 5150, 6200]
    assert session.started == set()


def test_a_join_refuses_a_duplicate_only_where_the_mod_sees_one(monkeypatch, tmp_path):
    """`STRASSE` and `Straße` are two clients to the mod, with two tokens, so
    one may join the other's session. Casefold called the second a duplicate."""
    cfg, session, windows = _joinable(monkeypatch, tmp_path, spawns=[{6100}, {6200}])
    windows.on_spawn = _client_writes_its_heartbeat(cfg)
    session.player = "Straße"

    session_mod.join(cfg, session, "STRASSE", timeout=5.0)
    assert session.joined == ["STRASSE"]

    # POSITIVE CONTROL: a difference of case alone is still the same client.
    with pytest.raises(session_mod.SessionError, match="already in this session"):
        session_mod.join(cfg, session, "straße", timeout=5.0)
    assert session.joined == ["STRASSE"]


def test_a_slot_held_for_a_joined_client_is_named_as_this_sessions_own(tmp_path):
    """`stop` releases it, so the message must not say it may be another
    session's, nor name `launch`, which knows no joined clients."""
    cfg = FakeCfg(tmp_path)
    session = _running_session(cfg)
    session.joined.append("tst2")
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)

    trigger.write_text("diag@TST2", encoding="utf-8")
    message = session._busy_message(trigger, 1.0)
    assert "this session's own joined client ('tst2')" in message
    assert "no client of that name is polling" in message
    assert "`stop` clears a pending request addressed to this session" in message

    # POSITIVE CONTROL: a client it never had is still not claimed.
    trigger.write_text("diag@stranger", encoding="utf-8")
    assert "will not delete it" in session._busy_message(trigger, 1.0)


def test_a_join_does_not_return_on_the_heartbeat_an_earlier_join_left(
    monkeypatch, tmp_path
):
    """launch -> join tst2 -> stop -> launch -> join tst2, inside
    HEARTBEAT_MAX_AGE of the stop.

    `launch` clears its own player's stale files (`_clear_stale_artifacts`)
    precisely so a heartbeat left by a dead run cannot pass readiness - the
    `_wait_ready` docstring walks through this very case. `join` clears
    nothing, and `stop` clears no joined player's files, so the second join
    of `tst2` finds the first one's world-ready heartbeat still fresh on disk
    and returns at once, before the client it just spawned has loaded at all.
    """
    cfg, session, windows = _joinable(monkeypatch, tmp_path, spawns=[{6100}, {6200}])

    # POSITIVE CONTROL: a client that loads is waited for and joined.
    windows.on_spawn = _client_writes_its_heartbeat(cfg)
    session_mod.join(cfg, session, "tst3", timeout=5.0)
    assert session.joined == ["tst3"]

    # The earlier session's tst2, killed by its `stop` seconds ago: its last
    # heartbeat is world-ready and well inside HEARTBEAT_MAX_AGE.
    _ready_heartbeat(_heartbeat_of(cfg, "tst2"))
    # This tst2 never loads, so nothing it writes could satisfy the wait.
    windows.on_spawn = None

    with pytest.raises(session_mod.SessionError, match="world-ready heartbeat"):
        session_mod.join(cfg, session, "tst2", timeout=0.3)


def test_a_join_clears_only_the_joining_players_own_files(monkeypatch, tmp_path):
    """running -> join tst2. The join clears tst2's leftovers, and nothing
    else: `<mod>-commands.txt` carries no token, so it is the list every
    client already in the session was dispatched against. Deleting it made
    `ask` refuse the running client as "no responder" until the new client
    rewrote it - an absence manufactured by an unrelated call."""
    cfg, session, windows = _joinable(monkeypatch, tmp_path, spawns=[{6100}, {6200}])
    commands = cfg.artifact(cfg.artifacts.commands, server=False)
    commands.write_text("diag\tnoarg\tstate\n", encoding="utf-8")
    session_heartbeat = _heartbeat_of(cfg, session.player)
    _ready_heartbeat(session_heartbeat)
    leftover = _heartbeat_of(cfg, "tst2")
    _ready_heartbeat(leftover)

    with pytest.raises(session_mod.SessionError, match="world-ready heartbeat"):
        session_mod.join(cfg, session, "tst2", timeout=0.3)

    # POSITIVE CONTROL: the joining player's own leftover IS cleared.
    assert not leftover.exists()
    # ...and nothing the running session is using is.
    assert commands.read_text(encoding="utf-8") == "diag\tnoarg\tstate\n"
    assert session_heartbeat.exists()

    windows.on_spawn = _client_writes_its_heartbeat(cfg)
    session_mod.join(cfg, session, "tst2", timeout=5.0)
    assert session.joined == ["tst2"]
    assert commands.exists()


def test_stop_releases_a_pending_request_addressed_to_a_joined_client(
    monkeypatch, tmp_path
):
    """joined -> ask tst2 (times out, request left on the trigger) -> stop.

    `stop` kills tst2, so nothing will ever collect `diag@tst2` - and it
    releases the trigger only for `session.player`. The request then wedges
    the one shared slot: the next `launch` (same player) does not release it
    either, and every later request from any session waits out its timeout
    on SlotBusy, with `_busy_message` telling it the request "may belong to
    another session". The failed-join unwind in `join` DOES release such a
    request, because it calls `stop` with `player=` the joined name, so the
    two paths disagree about the same client.
    """
    cfg = FakeCfg(tmp_path)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)

    def joined_session():
        windows = FakeWindows({4808, 5150, 6100})
        windows.install(monkeypatch)
        session = _running_session(cfg)
        session.started.add(6100)
        session.joined.append("tst2")
        return session

    # POSITIVE CONTROL 1: a request to the session's own player is released.
    trigger.write_text("diag@n43n#r-0123456789ab", encoding="utf-8")
    session_mod.stop(cfg, joined_session(), settle=SETTLE)
    assert not trigger.exists()

    # POSITIVE CONTROL 2: one to a client this session never had is left.
    trigger.write_text("diag@stranger#r-0123456789ab", encoding="utf-8")
    session_mod.stop(cfg, joined_session(), settle=SETTLE)
    assert trigger.read_text(encoding="utf-8") == "diag@stranger#r-0123456789ab"
    trigger.unlink()

    # THE DEFECT: one to the client this session joined, and has just killed.
    trigger.write_text("diag@tst2#r-0123456789ab", encoding="utf-8")
    killed = session_mod.stop(cfg, joined_session(), settle=SETTLE)
    assert killed == [4808, 5150, 6100]
    assert not trigger.exists(), (
        "a request to the joined client tst2 outlived the stop that killed "
        f"tst2: the trigger still holds {trigger.read_text(encoding='utf-8')!r}"
    )


# ---- session: the trigger slot ---------------------------------------------


def test_a_late_claim_leaves_its_own_request_and_the_retry_says_so(tmp_path):
    """free -> claimed with no time left -> retry while still claimed -> free
    -> claimed.

    A claim that wins with no budget left is still this session's request on
    the trigger, and the game may still serve it, so it is left there. The
    retry then meets its own request; the message must say it is this
    session's own rather than blame another session."""
    cfg = FakeCfg(tmp_path)
    session = _running_session(cfg)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)

    with pytest.raises(TriggerError, match="this session's own claim"):
        session._claim(trigger, "diag@n43n", timeout=0.0)
    assert trigger.read_text(encoding="utf-8") == "diag@n43n"

    with pytest.raises(TriggerError) as busy:
        session._claim(trigger, "diag@n43n", timeout=0.15)
    assert "addressed to this session's own player ('n43n')" in str(busy.value)
    assert trigger.read_text(encoding="utf-8") == "diag@n43n"

    # POSITIVE CONTROL: once the game consumes it, the slot is free again and
    # the claim returns the rest of its budget with the payload in place.
    trigger.unlink()
    left = session._claim(trigger, "shot:full@n43n", timeout=5.0)
    assert session_mod.CLAIM_POLL <= left <= 5.0
    assert trigger.read_text(encoding="utf-8") == "shot:full@n43n"
    leftovers = sorted(p.name for p in tmp_path.iterdir())
    assert leftovers == [trigger.name], f"a staging file was left: {leftovers}"


# ---- session: wait_until's `changed` baseline -------------------------------


def test_changed_baselines_on_the_first_poll_and_fires_on_the_first_difference(
    monkeypatch, tmp_path
):
    """A repeated equal reading is not a change; the first different one is.
    The negative half (never changes) carries the baseline as `last`."""
    cfg = FakeCfg(tmp_path)
    session = _running_session(cfg)
    readings = iter([3, 3, 3, 4, 5])
    served = {"n": 0}

    def scripted_diag(self, *, server=False, target=None, timeout=60.0):
        served["n"] += 1
        return diag_mod.Diag(fields={"count": next(readings)}, records={})

    monkeypatch.setattr(Session, "diag", scripted_diag)

    got = session.wait_until("count", "changed", timeout=10.0, poll=0.0)

    assert (got.matched, got.polls, got.last, got.note) == (True, 4, 4, None)
    assert served["n"] == 4, "a poll was taken after the change was seen"

    # NEGATIVE: a field that never moves does not match, and the reading that
    # explains the timeout is the baseline itself. On a clock only `sleep`
    # advances, so the poll count is exact rather than whatever a host's
    # speed allowed inside a wall-clock budget.
    class StepClock:
        now = 0.0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    monkeypatch.setattr(session_mod, "time", StepClock())

    def steady_diag(self, *, server=False, target=None, timeout=60.0):
        served["n"] += 1
        return diag_mod.Diag(fields={"count": 3}, records={})

    monkeypatch.setattr(Session, "diag", steady_diag)
    served["n"] = 0
    still = session.wait_until("count", "changed", timeout=1.0, poll=0.25)

    assert (still.matched, still.polls, still.last, still.note, still.elapsed) == (
        False,
        4,
        3,
        None,
        1.0,
    )
    assert served["n"] == 4


# ---- server: the one session it holds --------------------------------------


class FakeSession:
    def __init__(self, *, player="n43n", world=WORLD_WIN, started=(4808, 5150)):
        self.mode = "server_client"
        self.port = 7810
        self.player = player
        self.world = world
        self.started = set(started)
        self.joined: list[str] = []


@pytest.fixture
def server(monkeypatch):
    """The server module with no session, no remembered world and a config
    nothing reads, and records of what reached the session layer."""
    monkeypatch.setattr(server_mod, "_session", None)
    monkeypatch.setattr(server_mod, "_last_world", None)
    monkeypatch.setattr(server_mod, "_cfg", lambda: "CFG")

    seen: dict[str, list] = {"launch": [], "stop": [], "join": [], "build": []}
    launched = iter([FakeSession(started=(4808, 5150)), FakeSession(started=(7001,))])

    def fake_launch(cfg, mode, *, port, player, world, timeout):
        seen["launch"].append((cfg, mode, port, player, world, timeout))
        return next(launched)

    def fake_stop(cfg, session, *, settle=session_mod.KILL_SETTLE):
        seen["stop"].append((cfg, session))
        killed = sorted(session.started)
        session.started = set()
        return killed

    monkeypatch.setattr(server_mod.session_mod, "launch", fake_launch)
    monkeypatch.setattr(server_mod.session_mod, "stop", fake_stop)
    return seen


def test_launch_twice_is_refused_and_stop_twice_is_an_empty_success(server):
    """none -> launch -> launch (refused) -> stop -> stop -> launch."""
    assert server_mod.status()["running"] is False

    first = server_mod.launch()
    held = server_mod._session

    assert first["started_pids"] == [4808, 5150]
    with pytest.raises(ToolError, match="a session is already running"):
        server_mod.launch()
    assert server_mod._session is held
    assert len(server["launch"]) == 1, "the refused launch reached the game"

    assert server_mod.stop() == {"killed_pids": [4808, 5150], "note": None}
    assert server_mod._session is None
    assert server_mod.status()["running"] is False

    assert server_mod.stop() == {"killed_pids": [], "note": "no session was running"}
    assert len(server["stop"]) == 1, "the repeated stop reached the session layer"

    # POSITIVE CONTROL: after the stop, launching again is legal.
    again = server_mod.launch()
    assert again["started_pids"] == [7001]
    assert server_mod.status()["started_pids"] == [7001]


def test_a_stop_that_leaves_a_survivor_keeps_the_session_in_status(server, monkeypatch):
    """running -> stop (survivor) -> status still running -> stop -> none."""
    server_mod.launch()
    held = server_mod._session

    def survivor_stop(cfg, session, *, settle=session_mod.KILL_SETTLE):
        session.started = {5150}
        raise session_mod.SessionError("[5150] is still running 0s later")

    monkeypatch.setattr(server_mod.session_mod, "stop", survivor_stop)
    with pytest.raises(ToolError, match=r"\[5150\] is still running"):
        server_mod.stop()

    assert server_mod._session is held
    status = server_mod.status()
    assert (status["running"], status["started_pids"]) == (True, [5150])
    with pytest.raises(ToolError, match="a session is already running"):
        server_mod.launch()

    # POSITIVE CONTROL: the retry, once the process dies, releases it.
    def clean_stop(cfg, session, *, settle=session_mod.KILL_SETTLE):
        killed = sorted(session.started)
        session.started = set()
        return killed

    monkeypatch.setattr(server_mod.session_mod, "stop", clean_stop)
    assert server_mod.stop() == {"killed_pids": [5150], "note": None}
    assert server_mod.status()["running"] is False


def test_join_needs_a_session_and_a_failed_join_changes_nothing(server, monkeypatch):
    """none -> join (refused) -> launch -> join (fails) -> join -> status."""
    with pytest.raises(ToolError, match="no session"):
        server_mod.join("tst2")
    assert server_mod._session is None

    server_mod.launch()
    held = server_mod._session

    def failing_join(cfg, session, player, *, timeout):
        raise session_mod.SessionError(f"{player!r} did not report a heartbeat")

    monkeypatch.setattr(server_mod.session_mod, "join", failing_join)
    with pytest.raises(ToolError, match="'tst2' did not report a heartbeat"):
        server_mod.join("tst2", timeout=1.0)
    assert server_mod._session is held
    assert server_mod.status()["joined"] == []

    # POSITIVE CONTROL: a join that succeeds is what status then reports.
    def good_join(cfg, session, player, *, timeout):
        session.started.add(6100)
        session.joined.append(player)
        return session

    monkeypatch.setattr(server_mod.session_mod, "join", good_join)
    out = server_mod.join("tst2", timeout=1.0)
    assert out == {
        "player": "tst2",
        "joined": ["tst2"],
        "started_pids": [4808, 5150, 6100],
    }
    status = server_mod.status()
    assert (status["joined"], status["started_pids"]) == (
        ["tst2"],
        [4808, 5150, 6100],
    )


def _built(ok: bool) -> BuildResult:
    return BuildResult(
        ok=ok,
        errors=0 if ok else 2,
        warnings=0,
        game_was_open=False,
        output="",
    )


def test_restart_with_nothing_running_is_refused_and_touches_nothing(
    server, monkeypatch
):
    monkeypatch.setattr(
        server_mod.build_mod_impl,
        "build",
        lambda cfg, *, timeout: server["build"].append(timeout) or _built(True),
    )

    with pytest.raises(ToolError, match="no session to restart"):
        server_mod.restart()
    assert server_mod._session is None
    assert (server["stop"], server["build"], server["launch"]) == ([], [], [])

    # POSITIVE CONTROL: with a session up, restart runs stop -> build ->
    # launch, reusing the session's own settings and not its joined clients.
    server_mod.launch()
    old = server_mod._session
    # Settings that differ from every default, so the relaunch can only have
    # got them from the running session.
    old.player, old.port, old.world = "tst9", 7811, r"C:\W\Other.wld"
    old.joined.append("tst2")

    out = server_mod.restart(timeout=12.0, build_timeout=34.0)

    assert server["stop"] == [("CFG", old)]
    assert server["build"] == [34.0]
    assert server["launch"][-1] == (
        "CFG",
        "server_client",
        7811,
        "tst9",
        r"C:\W\Other.wld",
        12.0,
    )
    assert out["killed_pids"] == [4808, 5150]
    assert (out["built"], out["started_pids"]) == (True, [7001])
    assert server_mod.status()["joined"] == []


def test_a_restart_whose_stop_leaves_a_survivor_keeps_the_session(server, monkeypatch):
    """running -> restart (stop fails) -> still running, nothing built or
    launched. Building over a live game is the failure restart exists to
    sequence away."""
    builds = []
    monkeypatch.setattr(
        server_mod.build_mod_impl,
        "build",
        lambda cfg, *, timeout: builds.append(timeout) or _built(True),
    )
    server_mod.launch()
    held = server_mod._session

    def survivor_stop(cfg, session, *, settle=session_mod.KILL_SETTLE):
        session.started = {5150}
        raise session_mod.SessionError("[5150] is still running")

    monkeypatch.setattr(server_mod.session_mod, "stop", survivor_stop)
    with pytest.raises(ToolError, match=r"\[5150\] is still running"):
        server_mod.restart()

    assert server_mod._session is held
    assert server_mod.status()["started_pids"] == [5150]
    assert builds == []
    assert len(server["launch"]) == 1


def test_a_restart_whose_build_fails_ends_stopped_not_half_running(server, monkeypatch):
    """running -> restart (build fails) -> none. The game is down (it had to
    be, to build) and nothing is relaunched on the stale .tmod, so status
    must say not running and a plain launch must be legal again."""
    monkeypatch.setattr(
        server_mod.build_mod_impl, "build", lambda cfg, *, timeout: _built(False)
    )
    server_mod.launch()

    with pytest.raises(ToolError, match="build failed, so nothing was relaunched"):
        server_mod.restart()

    assert server_mod._session is None
    assert server_mod.status()["running"] is False
    assert len(server["launch"]) == 1, "a failed build was relaunched anyway"

    # POSITIVE CONTROL: the next launch is legal.
    assert server_mod.launch()["started_pids"] == [7001]


# ---- saves: the restore record ----------------------------------------------

WORLD = "TestWorld"


def _no_pids(_cfg) -> set[int]:
    return set()


def _saves_cfg(root: Path) -> config_mod.Config:
    save = root / "tModLoader"
    (save / "Worlds").mkdir(parents=True, exist_ok=True)
    (save / "Players").mkdir(parents=True, exist_ok=True)
    return config_mod.Config(
        tml_dir=root / "game",
        save_dir=save,
        mod_source=root / "src",
        mod_source_win=r"C:\src",
        mod_name="Yours",
        world_win=rf"C:\Worlds\{WORLD}.wld",
        taskkill=Path("/taskkill"),
        tasklist=Path("/tasklist"),
        powershell=Path("/powershell"),
    )


def _world(cfg) -> Path:
    return cfg.save_dir / "Worlds" / f"{WORLD}.wld"


def _undo_bytes(cfg) -> bytes:
    return (
        saves.snapshot_root(cfg) / saves.BEFORE_RESTORE / "Worlds" / f"{WORLD}.wld"
    ).read_bytes()


def test_an_unchanged_save_keeps_the_last_restores_snapshot_as_its_undo(tmp_path):
    """restored(A) -> restore B with the save untouched -> restored(B), undo A.

    The save is byte for byte A, so A IS its copy and the undo slot (holding
    the original from before A) must not be retaken. Then, once the save has
    been played on, a restore takes a fresh undo."""
    cfg = _saves_cfg(tmp_path)
    _world(cfg).write_bytes(b"world-A")
    saves.take(cfg, "A", pids=_no_pids)
    _world(cfg).write_bytes(b"world-B")
    saves.take(cfg, "B", pids=_no_pids)
    _world(cfg).write_bytes(b"world-ORIGINAL")

    first = saves.restore(cfg, "A", pids=_no_pids)
    assert (first.undo, first.undo_kept) == (saves.BEFORE_RESTORE, None)
    assert saves.restore_state(cfg) == {
        "state": "restored",
        "from": "A",
        "undo": saves.BEFORE_RESTORE,
    }

    second = saves.restore(cfg, "B", pids=_no_pids)
    assert (second.undo, second.undo_kept) == ("A", "unchanged")
    assert saves.restore_state(cfg) == {"state": "restored", "from": "B", "undo": "A"}
    assert _undo_bytes(cfg) == b"world-ORIGINAL", "the undo slot was retaken"
    assert _world(cfg).read_bytes() == b"world-B"

    # POSITIVE CONTROL: play on B, and the next restore takes a fresh undo.
    _world(cfg).write_bytes(b"world-PLAYED")
    third = saves.restore(cfg, "A", pids=_no_pids)
    assert (third.undo, third.undo_kept) == (saves.BEFORE_RESTORE, None)
    assert _undo_bytes(cfg) == b"world-PLAYED"
    assert saves.restore_state(cfg) == {
        "state": "restored",
        "from": "A",
        "undo": saves.BEFORE_RESTORE,
    }


def test_a_restore_that_cannot_remove_a_file_stays_mixed_until_retried(
    tmp_path, monkeypatch
):
    """restore -> (copies done, removal fails) -> mixed -> retry -> restored.

    The removal is the last step before the record says "restored"; a
    failure there must leave the record "mixed", and the retry must keep the
    undo that holds the file it could not remove."""
    cfg = _saves_cfg(tmp_path)
    _world(cfg).write_bytes(b"world-snap")
    saves.take(cfg, "snap", pids=_no_pids)  # no .twld yet
    twld = cfg.save_dir / "Worlds" / f"{WORLD}.twld"
    _world(cfg).write_bytes(b"world-ORIGINAL")
    twld.write_bytes(b"tmod-NEWER")

    real_unlink = Path.unlink

    def locked_unlink(self, *args, **kwargs):
        if self == twld:
            raise OSError("resource busy (simulated /mnt/c lock)")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked_unlink)
    with pytest.raises(saves.SaveError, match=f"could not remove Worlds/{WORLD}.twld"):
        saves.restore(cfg, "snap", pids=_no_pids)
    monkeypatch.undo()

    assert saves.restore_state(cfg) == {
        "state": "mixed",
        "from": "snap",
        "undo": saves.BEFORE_RESTORE,
    }
    assert _world(cfg).read_bytes() == b"world-snap"
    assert twld.read_bytes() == b"tmod-NEWER"

    # POSITIVE CONTROL: the retry completes and keeps the original as undo.
    put = saves.restore(cfg, "snap", pids=_no_pids)
    assert (put.undo, put.undo_kept, put.removed) == (
        saves.BEFORE_RESTORE,
        "mixed",
        (f"Worlds/{WORLD}.twld",),
    )
    assert not twld.exists()
    assert _undo_bytes(cfg) == b"world-ORIGINAL"
    assert saves.restore_state(cfg)["state"] == "restored"


@pytest.mark.parametrize(
    "record",
    [
        {"state": "pending", "from": "snap", "undo": None},
        {"state": "RESTORED", "from": "snap", "undo": None},
        {"from": "snap", "undo": None},
        "not json at all",
    ],
    ids=["unknown-state", "wrong-case-state", "no-state", "unparseable"],
)
def test_a_record_holding_no_known_state_refuses_the_restore(tmp_path, record):
    """The record decides whether the next restore may overwrite the undo, so
    a state that is not "mixed" or "restored" is refused, not guessed at -
    and the refusal moves no byte."""
    cfg = _saves_cfg(tmp_path)
    _world(cfg).write_bytes(b"world-snap")
    saves.take(cfg, "snap", pids=_no_pids)
    _world(cfg).write_bytes(b"world-ORIGINAL")

    path = saves.snapshot_root(cfg) / saves.RESTORE_STATE
    path.write_text(
        record if isinstance(record, str) else json.dumps(record), encoding="utf-8"
    )

    with pytest.raises(saves.SaveError, match="restore record"):
        saves.restore_state(cfg)
    with pytest.raises(saves.SaveError, match="restore record"):
        saves.restore(cfg, "snap", pids=_no_pids)
    assert _world(cfg).read_bytes() == b"world-ORIGINAL"
    assert not (saves.snapshot_root(cfg) / saves.BEFORE_RESTORE).exists()

    # POSITIVE CONTROL: the same restore, with a record in a known state.
    path.write_text(
        json.dumps({"state": "restored", "from": "snap", "undo": None}),
        encoding="utf-8",
    )
    put = saves.restore(cfg, "snap", pids=_no_pids)
    assert (put.undo, put.undo_kept) == (saves.BEFORE_RESTORE, None)
    assert _world(cfg).read_bytes() == b"world-snap"
