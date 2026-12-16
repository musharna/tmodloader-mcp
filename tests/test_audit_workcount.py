"""Work-count guards for the hot paths: how much work a call does, never how long.

Every bound here is a COUNT - subprocess launches, process-table queries, file
reads, bytes read, poll iterations - asserted as an exact value. None of them
reads a wall clock: the waiting loops run against `FakeClock`, which advances
only when the code under test sleeps (or, where a test says so, by a fixed
`tick` per clock read, standing in for the time real work takes). So a slow CI
host cannot fail these, and a loop that does more work than it should cannot
pass them.

Each test carries its own positive control: the legitimate path, in the same
test, doing exactly the work it should.

The tests marked `xfail(strict=True)` reproduce defects found while writing
this file. Each reason is the defect; each test fails today for that reason
(the `raises=` pins which exception counts as "that reason"), and `strict`
turns a fix into a loud XPASS so the marker is removed with it.
"""

from __future__ import annotations

import math
import os
import time
from pathlib import Path

import pytest
from plr_fixture import plr_bytes

from tmodloader_mcp import api as api_mod
from tmodloader_mcp import captures as captures_mod
from tmodloader_mcp import inventory as inventory_mod
from tmodloader_mcp import logs as logs_mod
from tmodloader_mcp import server as server_mod
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.diag import Diag
from tmodloader_mcp.session import Session, SessionError
from tmodloader_mcp.triggers import TriggerError, artifacts_for, player_token

# ---- doubles ---------------------------------------------------------------


class Runaway(AssertionError):
    """A loop did more iterations than any finite budget allows.

    An AssertionError so a runaway reads as the test's own failure, and its own
    class so `xfail(raises=Runaway)` accepts ONLY this failure - a NaN test
    that broke some other way is reported as broken, not as the known bug.
    """


class FakeClock:
    """Stands in for the `time` module inside ONE module under test.

    Installed with `monkeypatch.setattr(module, "time", clock)`, which replaces
    that module's name for `time` and nothing else - pytest's own timing and
    every other module keep the real clock.

    `sleep` advances the clock by exactly what was asked, and is recorded, so a
    test can assert the sleeps a loop took. `tick` advances it on every
    `monotonic()` read as well: the cost of real work, for the one test that
    asks how a loop behaves on a faster or slower host.

    `max_steps` is the runaway guard. A loop whose budget never runs out would
    otherwise hang the suite; past this many sleeps or clock reads it raises
    `Runaway` instead, which is the test's evidence that the loop is unbounded.
    """

    def __init__(self, *, tick: float = 0.0, max_steps: int = 5_000):
        self.now = 0.0
        self.tick = tick
        self.max_steps = max_steps
        self.sleeps: list[float] = []
        self.reads = 0
        # Wall clock starts at the real one, so file mtimes written during the
        # test (a capture lock's) are judged against a sensible "now".
        self._wall_origin = time.time()

    def _step(self) -> None:
        if len(self.sleeps) + self.reads > self.max_steps:
            raise Runaway(
                f"no end after {len(self.sleeps)} sleeps and {self.reads} clock "
                f"reads ({self.now:g}s of fake time): the loop's budget never "
                "ran out"
            )

    def monotonic(self) -> float:
        self.reads += 1
        self._step()
        self.now += self.tick
        return self.now

    def time(self) -> float:
        return self._wall_origin + self.now

    def sleep(self, seconds: float) -> None:
        self._step()
        if seconds < 0:
            raise ValueError("sleep length must be non-negative")
        self.sleeps.append(seconds)
        self.now += seconds


class CountingHandle:
    """A real file handle that records the size of every `read`."""

    def __init__(self, handle, log: list[int]):
        self._handle = handle
        self._log = log

    def read(self, *args):
        data = self._handle.read(*args)
        self._log.append(len(data))
        return data

    def __enter__(self):
        self._handle.__enter__()
        return self

    def __exit__(self, *exc):
        return self._handle.__exit__(*exc)

    def __getattr__(self, name):
        return getattr(self._handle, name)


def count_bytes_read(monkeypatch, path: Path) -> list[int]:
    """Every `read` made through `Path.open` on `path`, as a list of sizes.

    Scoped to one path so unrelated opens (pytest's, the import system's) are
    neither counted nor slowed.
    """
    reads: list[int] = []
    real_open = Path.open

    def counting_open(self, *args, **kwargs):
        handle = real_open(self, *args, **kwargs)
        if Path(self) == path:
            return CountingHandle(handle, reads)
        return handle

    monkeypatch.setattr(Path, "open", counting_open)
    return reads


class FakeCfg:
    """The Config fields the session paths touch, rooted in a temp directory."""

    def __init__(self, root: Path, mod_name: str = "Biomancy"):
        self.save_dir = root
        self.tml_dir = root
        self.dotnet = Path("/fake/dotnet")
        self.taskkill = Path("/fake/taskkill")
        self.powershell = Path("/fake/powershell")
        self.world_win = r"C:\fake\World.wld"
        self.mod_name = mod_name
        self.artifacts = artifacts_for(mod_name)

    def artifact(self, name: str, *, server: bool) -> Path:
        if not server:
            return self.save_dir / name
        stem, dot, ext = name.rpartition(".")
        return self.save_dir / (f"{stem}-server{dot}{ext}" if dot else f"{name}-server")


class Windows:
    """A process table that spawns and kills actually change, with counters.

    `queries` counts process-table reads (each one a PowerShell launch in the
    real code), `spawned` counts `Popen`, `killed` lists every pid taskkill was
    aimed at - so "how many subprocesses did this cost" is `queries +
    len(spawned) + len(killed)`, and each part is asserted on its own.
    """

    def __init__(self, live: dict[int, str] | None = None, *, unkillable=()):
        self.live = dict(live or {})
        self.unkillable = set(unkillable)
        self.queries = 0
        self.spawned: list[list[str]] = []
        self.killed: list[int] = []
        self._next_pid = 1000

    def pid_table(self, cfg):
        self.queries += 1
        return dict(self.live)

    def popen(self, cmd, **kwargs):
        self.spawned.append(list(cmd))
        self._next_pid += 1
        self.live[self._next_pid] = f"stamp-{self._next_pid}"

    def run(self, cmd, **kwargs):
        assert "/PID" in cmd, f"only taskkill is expected here, got {cmd}"
        pid = int(cmd[cmd.index("/PID") + 1])
        self.killed.append(pid)
        if pid not in self.unkillable:
            self.live.pop(pid, None)

        class Done:
            returncode = 0

        return Done()

    def install(self, monkeypatch) -> None:
        monkeypatch.setattr(session_mod, "_pid_table", self.pid_table)
        monkeypatch.setattr(session_mod.subprocess, "Popen", self.popen)
        monkeypatch.setattr(session_mod.subprocess, "run", self.run)


def _session(cfg: FakeCfg, **kwargs) -> Session:
    defaults = {"mode": "server_client", "port": 7810, "player": "n43n"}
    return Session(cfg=cfg, **{**defaults, **kwargs})


#: A command list the way the mod publishes one: name, arg/noarg, summary.
_PUBLISHED = "capture\tnoarg\ttake a picture\ndiag\tnoarg\tdump state\n"


def _publish(cfg: FakeCfg) -> None:
    (cfg.save_dir / cfg.artifacts.commands).write_text(_PUBLISHED, encoding="utf-8")


def _log(root: Path, data: bytes, name: str = "client.log") -> Path:
    directory = root / logs_mod.LOG_DIR
    directory.mkdir(exist_ok=True)
    path = directory / name
    path.write_bytes(data)
    return path


#: 100 bytes per line, so offsets and byte counts are easy to state exactly.
_LINE = b"x" * 99 + b"\n"


# ---- logs: bytes read ------------------------------------------------------


def test_a_resumed_read_reads_the_new_bytes_and_two_fingerprint_heads(
    tmp_path, monkeypatch
):
    """`read_since` with a fingerprint costs: the recorded head (to verify it
    is the same file), the new bytes, and the head again (to fingerprint it).
    Never the bytes before `offset` - which is the whole point of an offset."""
    path = _log(tmp_path, _LINE * 100)  # 10,000 bytes
    first = logs_mod.read_since(tmp_path, "client.log", offset=0)
    assert first.next_offset == 10_000
    assert first.fingerprint.startswith("4096:")

    with path.open("ab") as handle:
        handle.write(_LINE * 10)  # 1,000 new bytes

    reads = count_bytes_read(monkeypatch, path)
    again = logs_mod.read_since(
        tmp_path, "client.log", offset=first.next_offset, fingerprint=first.fingerprint
    )

    # Positive control: exactly the appended lines, from where we left off.
    assert again.text == (_LINE * 10).decode()
    assert again.next_offset == 11_000
    assert again.restarted is False
    # The work: head verify 4096, new bytes 1000, head fingerprint 4096.
    assert reads == [4096, 1000, 4096]
    assert sum(reads) == 9192


def test_a_limited_read_reads_no_more_than_the_limit_off_disk(tmp_path, monkeypatch):
    """`limit` bounds the bytes READ, not only the bytes returned: a 2 MB log
    read with a 64 KiB limit touches 64 KiB plus the fingerprint head."""
    path = _log(tmp_path, _LINE * 20_000)  # 2,000,000 bytes
    reads = count_bytes_read(monkeypatch, path)

    got = logs_mod.read_since(tmp_path, "client.log", offset=0, limit=65_536)

    assert reads == [65_536, 4096]
    # Positive control: cut at the last whole line inside the limit, and says
    # the rest is waiting rather than dropping it.
    assert got.truncated is True
    assert got.next_offset == 65_500
    assert len(got.text) == 65_500
    assert got.text.endswith("\n")


# ---- logs: poll iterations -------------------------------------------------


def test_a_watch_polls_once_per_interval_and_once_more_at_the_deadline(
    tmp_path, monkeypatch
):
    """timeout=3, poll=1: reads at t=0,1,2,3 - four polls, three sleeps - and
    the read at the deadline is the one a zero budget still gets."""
    _log(tmp_path, _LINE * 3)
    clock = FakeClock()
    monkeypatch.setattr(logs_mod, "time", clock)
    calls = []
    real = logs_mod.read_since

    def counted(*args, **kwargs):
        calls.append(kwargs["offset"])
        return real(*args, **kwargs)

    monkeypatch.setattr(logs_mod, "read_since", counted)

    missed = logs_mod.watch_for(
        tmp_path, "client.log", contains="never", timeout=3.0, poll=1.0
    )
    assert missed.matched is False
    assert missed.polls == 4
    assert len(calls) == 4
    assert clock.sleeps == [1.0, 1.0, 1.0]

    # Positive control: a match on the first read stops at one poll, no sleep.
    calls.clear()
    clock.sleeps.clear()
    found = logs_mod.watch_for(tmp_path, "client.log", contains="xxx", timeout=3.0)
    assert found.matched is True
    assert found.polls == 1
    assert len(calls) == 1
    assert clock.sleeps == []


def test_a_watch_reads_each_byte_of_the_log_once_across_its_polls(
    tmp_path, monkeypatch
):
    """Each poll resumes at the previous one's `next_offset`, so the text the
    polls return adds up to the file exactly once - no re-read of history."""
    path = _log(tmp_path, _LINE * 50)
    clock = FakeClock()
    monkeypatch.setattr(logs_mod, "time", clock)
    real_sleep = clock.sleep

    def sleep_and_append(seconds):
        real_sleep(seconds)
        with path.open("ab") as handle:
            if len(clock.sleeps) == 2:
                handle.write(b"Biomancy loaded\n")
            else:
                handle.write(_LINE * 5)

    clock.sleep = sleep_and_append

    seen: list[tuple[int, int, int]] = []
    real = logs_mod.read_since

    def recorded(*args, **kwargs):
        got = real(*args, **kwargs)
        seen.append((kwargs["offset"], got.next_offset, len(got.text.encode())))
        return got

    monkeypatch.setattr(logs_mod, "read_since", recorded)

    got = logs_mod.watch_for(tmp_path, "client.log", contains="biomancy loaded")

    assert got.matched is True
    assert got.lines == ["Biomancy loaded"]
    assert got.polls == 3
    # Offsets chain: every poll starts where the last stopped.
    assert seen == [(0, 5000, 5000), (5000, 5500, 500), (5500, 5516, 16)]
    assert sum(size for _, _, size in seen) == path.stat().st_size == 5516


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="log_watch reads and returns the whole remaining log with no byte "
    "cap, so one answer can be tens of MB - the bound log_since already has",
)
def test_a_log_watch_answer_is_bounded_like_a_log_since_answer(tmp_path, monkeypatch):
    """`log_since` caps one answer at `_LOG_SINCE_LIMIT` because "a single
    uncapped call once returned a whole session's log, tens of MB, as one MCP
    response". `log_watch` reads through the same `read_since` and passes no
    limit, so `offset=0` (its documented default, "includes the log's
    history") on a long session returns every matching line in one answer."""

    class Cfg:
        tml_dir = tmp_path

    monkeypatch.setattr(server_mod, "_cfg", lambda: Cfg())
    line = b"[INFO] tick " + b"y" * 100 + b"\n"  # 113 bytes

    # Positive control: a short log is watched and matched as documented.
    _log(tmp_path, line * 3)
    small = server_mod.log_watch("client.log", contains="tick", timeout=0)
    assert small["matched"] is True
    assert len(small["lines"]) == 3

    # The sibling tool holds the bound on the same 2.26 MB log...
    _log(tmp_path, line * 20_000)
    since = server_mod.log_since("client.log", contains="tick")
    assert since["truncated"] is True
    assert sum(len(x) + 1 for x in since["lines"]) <= server_mod._LOG_SINCE_LIMIT

    # ...and this one does not: 20,000 lines, 2,260,000 bytes, in one answer.
    watched = server_mod.log_watch("client.log", contains="tick", timeout=0)
    answered = sum(len(x) + 1 for x in watched["lines"])
    assert answered <= server_mod._LOG_SINCE_LIMIT, (
        f"log_watch returned {len(watched['lines'])} lines, {answered} bytes; "
        f"log_since stops at {server_mod._LOG_SINCE_LIMIT}"
    )


@pytest.mark.xfail(
    strict=True,
    raises=Runaway,
    reason="logs.watch_for never ends when timeout is NaN: `left <= 0` is "
    "False for NaN, and log_watch passes a JSON NaN straight through",
)
def test_a_watch_with_a_nan_budget_still_ends(tmp_path, monkeypatch):
    """MCP's transport and the tool's float argument both accept a JSON
    `NaN`. `deadline - monotonic()` is then NaN, `NaN <= 0` is False, and
    `min(poll, NaN)` is `poll`: the watch sleeps and re-reads forever, holding
    the server's one-call-at-a-time lock, so every later tool call waits
    behind it."""
    _log(tmp_path, _LINE)
    clock = FakeClock(max_steps=2_000)
    monkeypatch.setattr(logs_mod, "time", clock)

    class Cfg:
        tml_dir = tmp_path

    monkeypatch.setattr(server_mod, "_cfg", lambda: Cfg())

    # Positive control: a finite budget ends after its polls.
    done = server_mod.log_watch("client.log", contains="absent", timeout=2.0)
    assert done["matched"] is False
    assert done["polls"] == 3
    assert clock.sleeps == [1.0, 1.0]

    # A NaN budget must be refused or end; either is a bounded amount of work.
    clock.sleeps.clear()
    try:
        server_mod.log_watch("client.log", contains="absent", timeout=math.nan)
    except server_mod.ToolError:
        pass
    assert len(clock.sleeps) <= 1


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="logs.watch_for with poll=0 busy-polls: its read count is set by "
    "host speed, not by timeout/poll",
)
def test_how_often_a_watch_reads_does_not_depend_on_how_fast_the_host_is(
    tmp_path, monkeypatch
):
    """`poll=0` makes every `time.sleep(min(poll, left))` a zero sleep, so the
    loop re-opens and re-reads the log as fast as the machine allows until the
    timeout - holding the server lock the whole time. The number of reads is
    then a property of the HOST: halve the per-iteration cost and it doubles.
    A refusal of a non-positive poll is an equally good outcome and passes."""
    _log(tmp_path, _LINE)

    def polls(poll: float, tick: float):
        clock = FakeClock(tick=tick, max_steps=50_000)
        monkeypatch.setattr(logs_mod, "time", clock)
        try:
            got = logs_mod.watch_for(
                tmp_path, "client.log", contains="absent", timeout=1.0, poll=poll
            )
        except ValueError:
            return "refused"
        return got.polls

    # Positive control: a real interval gives the same five reads (t=0, .25,
    # .5, .75, 1.0) whether a clock read costs 1 ms or 2 ms.
    assert polls(0.25, 0.001) == 5
    assert polls(0.25, 0.002) == 5

    slow, fast = polls(0.0, 0.002), polls(0.0, 0.001)
    assert slow == fast, (
        f"poll=0 read the log {slow} times on one host, {fast} on another"
    )


# ---- session: subprocess launches ------------------------------------------


def test_stop_launches_one_taskkill_per_owned_pid_and_two_table_queries(
    tmp_path, monkeypatch
):
    """Three owned pids that die: 3 taskkills and 2 process-table queries (the
    one that aims, the one that verifies). The developer's own game - pid 999,
    in the table but not started by this session - costs nothing."""
    cfg = FakeCfg(tmp_path)
    windows = Windows({101: "", 102: "", 103: "", 999: ""})
    windows.install(monkeypatch)
    clock = FakeClock()
    monkeypatch.setattr(session_mod, "time", clock)

    session = _session(cfg, started={101, 102, 103})
    killed = session_mod.stop(cfg, session, settle=2.0)

    assert killed == [101, 102, 103]
    assert windows.killed == [101, 102, 103]
    assert windows.queries == 2
    assert windows.spawned == []
    assert clock.sleeps == []
    # Positive control on the bystander: still running, never aimed at.
    assert 999 in windows.live
    assert session.started == set()


def test_stop_spends_no_taskkill_on_a_pid_that_was_recycled(tmp_path, monkeypatch):
    """A pid whose creation stamp no longer matches is somebody else's
    process: zero kills for it. The genuine one beside it is still killed."""
    cfg = FakeCfg(tmp_path)
    windows = Windows({101: "someone-else", 102: "ours"})
    windows.install(monkeypatch)
    monkeypatch.setattr(session_mod, "time", FakeClock())

    session = _session(cfg, started={101, 102}, stamps={101: "ours-was", 102: "ours"})
    killed = session_mod.stop(cfg, session, settle=2.0)

    assert windows.killed == [102]
    assert killed == [102]
    assert windows.queries == 2
    assert 101 in windows.live


def test_stop_queries_the_table_once_per_settle_poll_and_no_more(tmp_path, monkeypatch):
    """A kill that does not take: the verify loop asks again every SETTLE_POLL
    until `settle` runs out - at t=0, .5, 1, 1.5, 2 - so 1 aiming query + 5
    verifying ones, 1 taskkill, 4 sleeps. Not a spin, and not one query more."""
    cfg = FakeCfg(tmp_path)
    windows = Windows({101: ""}, unkillable={101})
    windows.install(monkeypatch)
    clock = FakeClock()
    monkeypatch.setattr(session_mod, "time", clock)

    with pytest.raises(SessionError, match=r"\[101\] is still running"):
        session_mod.stop(cfg, _session(cfg, started={101}), settle=2.0)

    assert windows.killed == [101]
    assert windows.queries == 6
    assert clock.sleeps == [0.5, 0.5, 0.5, 0.5]

    # Positive control: once the process is killable, one verify suffices.
    windows.unkillable.clear()
    windows.queries = 0
    clock.sleeps.clear()
    assert session_mod.stop(cfg, _session(cfg, started={101}), settle=2.0) == [101]
    assert windows.queries == 2
    assert clock.sleeps == []


@pytest.mark.xfail(
    strict=True,
    raises=Runaway,
    reason="session.stop never ends when settle is NaN and a pid survives: "
    "`remaining <= 0` is False for NaN, so it re-queries forever",
)
def test_stop_with_a_nan_settle_still_ends(tmp_path, monkeypatch):
    """The `stop` tool takes `settle` as a float straight from the caller. A
    NaN makes `deadline - monotonic()` NaN; `NaN <= 0` is False and
    `min(SETTLE_POLL, NaN)` is SETTLE_POLL, so a process that outlives its
    kill is re-queried - a PowerShell launch each time - every half second,
    forever, under the server lock."""
    cfg = FakeCfg(tmp_path)
    windows = Windows({101: ""}, unkillable={101})
    windows.install(monkeypatch)
    clock = FakeClock(max_steps=2_000)
    monkeypatch.setattr(session_mod, "time", clock)

    # Positive control: a finite settle gives up after its five verifies.
    with pytest.raises(SessionError, match="still running"):
        session_mod.stop(cfg, _session(cfg, started={101}), settle=2.0)
    assert windows.queries == 6

    windows.queries = 0
    try:
        session_mod.stop(cfg, _session(cfg, started={101}), settle=math.nan)
    except (SessionError, ValueError):
        pass
    assert windows.queries <= 2


def _launch_doubles(monkeypatch, windows: Windows, *, ready_raises=None):
    windows.install(monkeypatch)
    monkeypatch.setattr(session_mod, "time", FakeClock())
    monkeypatch.setattr(session_mod, "_clear_stale_artifacts", lambda *a, **k: None)
    waits = []

    def wait_ready(cfg, **kwargs):
        waits.append(kwargs)
        if ready_raises is not None:
            raise ready_raises

    monkeypatch.setattr(session_mod, "_wait_ready", wait_ready)
    return waits


def test_launch_spawns_two_processes_and_reads_the_table_twice(tmp_path, monkeypatch):
    """server_client: one server and one client spawned, the table read once
    to refuse over a running game and once to adopt what started. Nothing
    killed."""
    cfg = FakeCfg(tmp_path)
    windows = Windows()
    waits = _launch_doubles(monkeypatch, windows)

    session = session_mod.launch(cfg, "server_client")

    assert len(windows.spawned) == 2
    assert windows.spawned[0][2] == "-server"
    assert "-join" in windows.spawned[1]
    assert windows.queries == 2
    assert windows.killed == []
    assert len(waits) == 1
    assert session.started == {1001, 1002}

    # Negative control: over a running game, ONE query and no spawn at all.
    windows = Windows({7: ""})
    _launch_doubles(monkeypatch, windows)
    with pytest.raises(SessionError, match=r"already running \(pids \[7\]\)"):
        session_mod.launch(cfg, "server_client")
    assert windows.spawned == []
    assert windows.queries == 1


def test_a_failed_launch_cleans_up_with_four_queries_and_one_kill_per_spawn(
    tmp_path, monkeypatch
):
    """Readiness fails: the unwind reads the table to salvage (1), `stop`
    reads it to aim (1) and to verify (1), on top of the pre-launch read (1);
    and exactly the two spawned pids are killed, once each."""
    cfg = FakeCfg(tmp_path)
    windows = Windows({55: "dev-game"})
    # The developer's game is running, so this launch must be refused - shown
    # first as the control - and then the failed launch proper over nothing.
    _launch_doubles(monkeypatch, windows)
    with pytest.raises(SessionError, match="already running"):
        session_mod.launch(cfg, "server_client")
    assert windows.spawned == []

    windows = Windows()
    _launch_doubles(monkeypatch, windows, ready_raises=SessionError("no heartbeat"))
    with pytest.raises(SessionError, match="no heartbeat"):
        session_mod.launch(cfg, "server_client")

    assert len(windows.spawned) == 2
    assert windows.queries == 4
    assert windows.killed == [1001, 1002]
    assert windows.live == {}


def test_join_checks_readiness_once_per_two_seconds_within_its_budget(
    tmp_path, monkeypatch
):
    """timeout=10: readiness asked at t=0,2,4,6,8 - five checks - then the
    stranded client is found (1 query), stopped (2 queries, 1 kill)."""
    cfg = FakeCfg(tmp_path)
    windows = Windows({1: "server", 2: "first-client"})
    windows.install(monkeypatch)
    clock = FakeClock()
    monkeypatch.setattr(session_mod, "time", clock)
    checks = []

    def never_ready(cfg, player):
        checks.append(player)
        return False

    monkeypatch.setattr(session_mod, "_client_is_ready", never_ready)
    session = _session(cfg, started={1, 2})

    with pytest.raises(SessionError, match="did not report a live"):
        session_mod.join(cfg, session, "alice", timeout=10.0)

    assert checks == ["alice"] * 5
    assert clock.sleeps == [2, 2, 2, 2, 2]
    assert len(windows.spawned) == 1
    assert windows.queries == 4  # before, stranded, stop's aim, stop's verify
    assert windows.killed == [1001]
    assert {1, 2} <= set(windows.live)

    # Positive control: ready on the third check - three checks, two sleeps,
    # two queries (before, adopt), and the session owns the new client.
    windows = Windows({1: "server", 2: "first-client"})
    windows.install(monkeypatch)
    clock = FakeClock()
    monkeypatch.setattr(session_mod, "time", clock)
    checks.clear()
    monkeypatch.setattr(
        session_mod,
        "_client_is_ready",
        lambda cfg, player: checks.append(player) or len(checks) == 3,
    )
    joined = session_mod.join(cfg, _session(cfg, started={1, 2}), "alice", timeout=10.0)
    assert checks == ["alice"] * 3
    assert clock.sleeps == [2, 2]
    assert windows.queries == 2
    assert windows.killed == []
    assert joined.started == {1, 2, 1001}


# ---- session: polls and reads ----------------------------------------------


def test_wait_until_takes_one_diag_per_poll_interval(tmp_path, monkeypatch):
    """timeout=10, poll=2, never true: diags at t=0,2,4,6,8 - five, each one
    a full round trip to the game, so one extra is real load on it."""
    cfg = FakeCfg(tmp_path)
    clock = FakeClock()
    monkeypatch.setattr(session_mod, "time", clock)
    readings = iter(range(100))
    asked = []

    def diag(self, *, server=False, target=None, timeout=60.0):
        asked.append(timeout)
        return Diag(fields={"vats": next(readings)}, records={})

    monkeypatch.setattr(Session, "diag", diag)
    session = _session(cfg)

    missed = session.wait_until("vats", "==", "99", timeout=10.0, poll=2.0)
    assert missed.matched is False
    assert missed.polls == 5
    assert asked == [10.0, 8.0, 6.0, 4.0, 2.0]  # each poll gets what is left
    assert clock.sleeps == [2.0] * 5

    # Positive control: the third reading satisfies it - three diags.
    asked.clear()
    readings = iter(range(100))
    hit = session.wait_until("vats", ">=", "2", timeout=10.0, poll=2.0)
    assert hit.matched is True
    assert hit.polls == 3
    assert hit.last == 2
    assert len(asked) == 3


def test_a_settled_reply_is_read_exactly_twice(tmp_path, monkeypatch):
    """`_await_text` reads once, waits one 0.2s step, reads again, and
    returns on the match. A reply that keeps changing is re-read once per
    step until the budget is gone: timeout=1.1 gives steps at t=0..1.0, so 1 +
    6 reads - bounded by the budget, not by how long the writer keeps going."""
    cfg = FakeCfg(tmp_path)
    clock = FakeClock()
    monkeypatch.setattr(session_mod, "time", clock)
    reply = tmp_path / "reply.txt"
    reply.write_text("OK done\n", encoding="utf-8")

    reads = []
    real_read_text = Path.read_text
    churn = iter(range(1000))

    def counting_read_text(self, *args, **kwargs):
        if self == reply:
            reads.append(self)
            if "churn" in reply.name:
                return f"partial {next(churn)}"
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read_text)
    session = _session(cfg)

    assert session._await_text(reply, timeout=5.0, what="reply") == "OK done\n"
    assert len(reads) == 2
    assert clock.sleeps == [0.2]

    # The never-settling case, same accounting.
    reply = tmp_path / "churn-reply.txt"
    reply.write_text("x", encoding="utf-8")
    reads.clear()
    clock.sleeps.clear()
    clock.now = 0.0
    with pytest.raises(TriggerError, match="still being written"):
        session._await_text(reply, timeout=1.1, what="reply")
    assert len(reads) == 7
    assert clock.sleeps == [0.2] * 6


def _png_bytes() -> bytes:
    import struct
    import zlib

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


def test_a_whole_png_is_read_once_and_a_foreign_file_once(tmp_path, monkeypatch):
    """A complete capture costs one read of its bytes. A file that is not a
    PNG is refused on that same first read - not waited on for the timeout."""
    cfg = FakeCfg(tmp_path)
    clock = FakeClock()
    monkeypatch.setattr(session_mod, "time", clock)
    reads = []
    real_read_bytes = Path.read_bytes

    def counting_read_bytes(self):
        reads.append(self.name)
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", counting_read_bytes)
    session = _session(cfg)

    shot = tmp_path / "shot.png"
    shot.write_bytes(_png_bytes())
    session._await_png(shot, timeout=30.0, what="shot PNG")
    assert reads == ["shot.png"]
    assert clock.sleeps == []

    reads.clear()
    shot.write_bytes(b"REFUSED: no such region\n")
    with pytest.raises(TriggerError, match="is not a PNG"):
        session._await_png(shot, timeout=30.0, what="shot PNG")
    assert reads == ["shot.png"]
    assert clock.sleeps == []


def test_one_request_reads_the_command_list_once_and_claims_once(tmp_path, monkeypatch):
    """`ask` re-reads the published list on purpose (a reload republishes it)
    - but once per request, not once per wait. A diag claims one slot (the
    trigger); a capture claims two (the lock, then the trigger)."""
    cfg = FakeCfg(tmp_path)
    _publish(cfg)
    monkeypatch.setattr(session_mod, "time", FakeClock())
    list_reads = []
    real_read = session_mod.commands_mod.read
    monkeypatch.setattr(
        session_mod.commands_mod,
        "read",
        lambda path: list_reads.append(path.name) or real_read(path),
    )
    claimed = []
    real_claim = session_mod._claim_atomically

    def counting_claim(path, text):
        claimed.append(path.name)
        real_claim(path, text)

    monkeypatch.setattr(session_mod, "_claim_atomically", counting_claim)
    monkeypatch.setattr(Session, "_await_text", lambda self, path, **kw: "OK fine")
    session = _session(cfg)

    reply = session.ask("diag")
    assert reply.text == "OK fine"
    assert list_reads == ["biomancy-commands.txt"]
    assert claimed == ["biomancy-capture.trigger"]

    list_reads.clear()
    claimed.clear()
    (tmp_path / "biomancy-capture.trigger").unlink()
    reply = session.ask("capture")
    assert reply.ok is True
    assert list_reads == ["biomancy-commands.txt"]
    assert claimed == ["biomancy-capture.lock", "biomancy-capture.trigger"]
    # The lock is given back on the way out - one claim, one release.
    assert not (tmp_path / "biomancy-capture.lock").exists()


def _occupy_trigger(cfg: FakeCfg) -> None:
    """Another session's live request on the shared trigger."""
    (cfg.save_dir / cfg.artifacts.trigger).write_text("diag@someoneelse")


@pytest.mark.xfail(
    strict=True,
    raises=Runaway,
    reason="Session._claim never ends when timeout is NaN and the trigger is "
    "held: `remaining <= 0` is False for NaN, so trigger(timeout=NaN) waits "
    "forever",
)
def test_a_trigger_claim_with_a_nan_budget_still_ends(tmp_path, monkeypatch):
    """`trigger`'s `timeout` arrives as a float from the caller and goes to
    `ask` -> `_claim`. While another session's request holds the slot, a NaN
    budget never runs out: the claim re-tries every CLAIM_POLL forever."""
    cfg = FakeCfg(tmp_path)
    _publish(cfg)
    _occupy_trigger(cfg)
    clock = FakeClock(max_steps=2_000)
    monkeypatch.setattr(session_mod, "time", clock)
    # A binary-exact poll so the control's sleeps add up exactly.
    monkeypatch.setattr(session_mod, "CLAIM_POLL", 0.25)
    session = _session(cfg)

    # Positive control: a finite budget is refused once it is spent, after
    # four retries at t=0, .25, .5, .75.
    with pytest.raises(TriggerError, match="still holds 'diag@someoneelse'"):
        session.ask("diag", timeout=1.0)
    assert clock.sleeps == [0.25] * 4

    clock.sleeps.clear()
    try:
        session.ask("diag", timeout=math.nan)
    except (TriggerError, ValueError):
        pass
    assert len(clock.sleeps) <= 1


@pytest.mark.xfail(
    strict=True,
    raises=Runaway,
    reason="Session._claim_capture never ends when timeout is NaN and another "
    "session holds the capture lock: `remaining <= 0` is False for NaN",
)
def test_a_capture_lock_claim_with_a_nan_budget_still_ends(tmp_path, monkeypatch):
    """The capture path waits on the LOCK before the trigger, and has the same
    NaN hole: with a live holder (fresh lock, deadline in the future) the loop
    neither breaks the lock nor runs out of budget."""
    cfg = FakeCfg(tmp_path)
    _publish(cfg)
    lock = cfg.save_dir / cfg.artifacts.capture_lock
    lock.write_text(f"4242\n{time.time() + 3600:.6f}")
    clock = FakeClock(max_steps=2_000)
    monkeypatch.setattr(session_mod, "time", clock)
    monkeypatch.setattr(session_mod, "CLAIM_POLL", 0.25)
    session = _session(cfg)

    # Positive control: a finite budget gives up on the live holder, after
    # four retries, and leaves the holder's lock where it was.
    with pytest.raises(TriggerError, match="another session is capturing"):
        session.ask("capture", timeout=1.0)
    assert clock.sleeps == [0.25] * 4
    assert lock.read_text().startswith("4242\n")

    clock.sleeps.clear()
    try:
        session.ask("capture", timeout=math.nan)
    except (TriggerError, ValueError):
        pass
    assert len(clock.sleeps) <= 1


# ---- inventory: bytes read --------------------------------------------------


def test_listing_characters_reads_only_each_files_header(tmp_path, monkeypatch):
    """A real .plr carries the whole character after its name - inventory,
    banks, buffs - and can be hundreds of KB. The name lives in the first
    512 bytes, and only those are read: 512 per file, never the body."""
    players = tmp_path / "Players"
    players.mkdir()
    body = b"\xaa" * 400_000
    alpha = players / "Alpha.plr"
    alpha.write_bytes(plr_bytes("Alpha_Calamity") + body)
    beta = players / "Beta.plr"
    beta.write_bytes(plr_bytes("Beta", difficulty=3) + body)

    reads = count_bytes_read(monkeypatch, alpha)
    blocks = []
    real_decrypt = inventory_mod._decrypt_block

    def counting_decrypt(round_keys, block):
        blocks.append(len(block))
        return real_decrypt(round_keys, block)

    monkeypatch.setattr(inventory_mod, "_decrypt_block", counting_decrypt)

    found = inventory_mod.players(tmp_path)

    # Positive control: the names come from inside the files.
    assert [(p.file, p.name, p.difficulty) for p in found] == [
        ("Alpha", "Alpha_Calamity", "classic"),
        ("Beta", "Beta", "journey"),
    ]
    assert reads == [512]
    # 512 bytes = 32 AES blocks per file, two files.
    assert blocks == [16] * 64


# ---- captures: deletions ----------------------------------------------------


def test_prune_unlinks_exactly_the_files_beyond_keep(tmp_path, monkeypatch):
    """Ten captures, keep three: seven unlinks, of the seven oldest, and no
    unlink of anything else in the save directory."""
    token = player_token("n43n")
    names = [f"biomancy-shot-{token}-{i:03d}-full.png" for i in range(1, 11)]
    for age, name in enumerate(reversed(names)):
        path = tmp_path / name
        path.write_bytes(b"png")
        stamp = 1_700_000_000 - age * 10
        os.utime(path, (stamp, stamp))
    (tmp_path / "Worlds.wld").write_bytes(b"world")
    (tmp_path / "biomancy-diag.txt").write_text("diag")

    unlinked = []
    real_unlink = Path.unlink

    def counting_unlink(self, missing_ok=False):
        unlinked.append(self.name)
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", counting_unlink)

    gone = captures_mod.prune(tmp_path, "Biomancy", keep=3)

    assert gone == names[:7]
    assert sorted(unlinked) == names[:7]
    # Positive control: the newest three and the non-captures are still there.
    assert captures_mod.available(tmp_path, "Biomancy") == names[7:]
    assert (tmp_path / "Worlds.wld").is_file()
    assert (tmp_path / "biomancy-diag.txt").is_file()


# ---- api: subprocess launches and bytes read --------------------------------


def test_the_api_index_is_built_once_and_then_costs_no_process(tmp_path, monkeypatch):
    """The first search indexes the DLL (one indexer run, plus one build of
    the indexer if it has never been built). Every later search on the same
    DLL launches nothing and reads no DLL bytes - only its size and mtime."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    dll = tmp_path / "tModLoader.dll"
    dll.write_bytes(b"\0" * 1_000_000)

    class Cfg:
        tml_dll = dll

    runs: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        runs.append(list(cmd))
        if cmd[1] != "build":
            Path(cmd[3]).write_text("Terraria.Main.raining\tfield\tSystem.Boolean\n")

        class Done:
            returncode = 0
            stdout = ""
            stderr = ""

        return Done()

    monkeypatch.setattr(api_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(api_mod, "_dotnet", lambda: "dotnet")
    dll_reads = []
    real_read_bytes = Path.read_bytes
    real_open = Path.open

    def no_dll_bytes(self, *args, **kwargs):
        if self == dll:
            dll_reads.append(self)
        return real_open(self, *args, **kwargs)

    def no_dll_read_bytes(self):
        if self == dll:
            dll_reads.append(self)
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "open", no_dll_bytes)
    monkeypatch.setattr(Path, "read_bytes", no_dll_read_bytes)

    tool = Path(api_mod.__file__).resolve().parent.parent.parent / "tools" / "ApiIndex"
    needs_build = not (tool / "bin" / "Debug" / "net8.0" / "ApiIndex.dll").is_file()

    first = api_mod.ensure_index(Cfg())
    index_runs = [cmd for cmd in runs if cmd[1] != "build"]
    build_runs = [cmd for cmd in runs if cmd[1] == "build"]
    assert len(index_runs) == 1
    assert index_runs[0][2] == str(dll)
    assert len(build_runs) == int(needs_build)
    # Positive control: the index it built is the one served.
    assert first.read_text().startswith("Terraria.Main.raining\t")

    runs.clear()
    for _ in range(5):
        assert api_mod.ensure_index(Cfg()) == first
    assert runs == []
    assert dll_reads == []
