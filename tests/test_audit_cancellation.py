"""Audit: cancellation and interruption, and the state each one leaves behind.

Timeouts, KeyboardInterrupt, and child processes that are killed or never
finish, at every place this package waits on something it does not control:
the API indexer, the mod build, the PowerShell process query, taskkill, the
readiness and join waits, the trigger and capture-lock claims, and the save
snapshot swaps.

REAL CHILD PROCESSES where the boundary is a child process. The build, the
indexer and the process query each get one check that starts a real executable
(a generated `/bin/sh` script standing in for `dotnet.exe` or `powershell.exe`)
and lets it time out or kill itself, rather than only a `subprocess.run` double
that raises the exception the code expects. The double cannot disagree with the
code about what a killed child looks like; the real `subprocess` module can.

FAKE CLOCK, NOT A WALL-CLOCK BUDGET, wherever the question is "how long did it
wait": a slow CI host cannot tell an overshoot from a busy machine, while a
recorded `sleep` total can.

Every test pairs its negative assertion with a positive control in the same
test. The tests marked `xfail(strict=True)` reproduce a defect in the current
source; each one's `reason` names it, and it will start failing as XPASS the
moment the defect is fixed, which is the signal to drop the marker.
"""

from __future__ import annotations

import json
import os
import subprocess
import textwrap
from dataclasses import replace
from pathlib import Path

import pytest

from tmodloader_mcp import api, build, saves
from tmodloader_mcp import config as config_mod
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.session import Session
from tmodloader_mcp.triggers import TriggerError, artifacts_for, parse

#: Long enough that no machine finishes it inside the timeouts below, so a
#: child that is still running when the call returns is a child nobody killed.
_FOREVER = 30

#: The timeout handed to the real children. Small, and an integer so the
#: `{timeout:.0f}` in the messages under test renders it exactly.
_SHORT = 1.0

#: A settle for `stop` that a test can afford.
_SETTLE = 0.05


def _script(path: Path, body: str) -> Path:
    """An executable `/bin/sh` script at `path`, standing in for a Windows tool."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + textwrap.dedent(body).lstrip())
    path.chmod(0o755)
    return path


def _gone(pid: int) -> bool:
    """Whether `pid` is no longer a live process (it was killed AND reaped)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


class FakeCfg:
    """The Config fields the session paths touch, rooted at a tmp directory.

    Same shape as the lifecycle tests' FakeCfg: the server side is prefixed
    rather than suffixed, which keeps the two sides apart without pretending
    to be the real path builder.
    """

    def __init__(self, root: Path, mod_name: str = "Biomancy"):
        self.root = root
        self.dotnet = Path("/fake/dotnet")
        self.tml_dir = Path("/fake/tml")
        self.taskkill = Path("/fake/taskkill")
        self.powershell = Path("/fake/powershell")
        self.world_win = r"C:\fake\World.wld"
        self.save_dir = root
        self.mod_name = mod_name
        self.artifacts = artifacts_for(mod_name)

    def artifact(self, name: str, *, server: bool) -> Path:
        return self.root / (f"server-{name}" if server else name)


class ProcessTable:
    """A Windows process table that taskkill can actually change.

    `broken` holds the 1-based numbers of the queries that FAIL (answer None,
    the way `_pid_table` reports a PowerShell that timed out or exited
    non-zero). Every other query answers with what is live at that moment, so
    a kill changes what a later query sees rather than being recorded and
    believed. `unkillable` pids survive their taskkill; `kill_raises` maps a
    pid to the exception its taskkill raises instead of returning.
    """

    def __init__(self, live, *, broken=(), unkillable=(), kill_raises=None):
        self.live = set(live)
        self.broken = set(broken)
        self.unkillable = set(unkillable)
        self.kill_raises = dict(kill_raises or {})
        self.queries = 0
        self.aimed: list[int] = []

    def query(self, cfg):
        self.queries += 1
        if self.queries in self.broken:
            return None
        return {pid: "" for pid in self.live}

    def run(self, cmd, **kwargs):
        pid = int(cmd[cmd.index("/PID") + 1])
        self.aimed.append(pid)
        if pid in self.kill_raises:
            raise self.kill_raises[pid]
        if pid not in self.unkillable:
            self.live.discard(pid)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    def install(self, monkeypatch) -> None:
        monkeypatch.setattr(session_mod, "_pid_table", self.query)
        monkeypatch.setattr(session_mod.subprocess, "run", self.run)


class FakeClock:
    """`session`'s view of `time`, advanced only by its own sleeps."""

    def __init__(self):
        self.now = 0.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return 1_700_000_000.0 + self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


# ---- api.ensure_index: a real indexer that never finishes ------------------


class _IndexCfg:
    def __init__(self, root: Path):
        self.tml_dll = root / "tModLoader.dll"


def _fake_dotnet(tmp_path: Path, *, hangs: bool) -> Path:
    """A `dotnet` that builds instantly and then indexes into its 3rd argument.

    `hangs`: writes HALF an index and then sleeps past every timeout here - an
    indexer caught mid-write by the timeout. Otherwise writes a whole index
    and exits 0. Its own pid is recorded so the test can ask whether the
    timeout left it running.
    """
    pidfile = tmp_path / "indexer.pid"
    tail = f"exec sleep {_FOREVER}" if hangs else "exit 0"
    index = r"Terraria.Main\ttype\tclass\n" + (r"[torn" if hangs else "")
    return _script(
        tmp_path / "bin" / "dotnet",
        f"""
        if [ "$1" = build ]; then exit 0; fi
        echo $$ > "{pidfile}"
        printf '{index}' > "$3"
        {tail}
        """,
    )


def test_an_indexer_that_times_out_leaves_no_index_no_staging_and_no_child(
    tmp_path, monkeypatch
):
    root = tmp_path / "install"
    root.mkdir()
    (root / "tModLoader.dll").write_bytes(b"not really a dll")
    cfg = _IndexCfg(root)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    cached = api.index_path_for(cfg)

    # POSITIVE CONTROL: the same real child, finishing, installs a whole index.
    finishing = _fake_dotnet(tmp_path, hangs=False)
    monkeypatch.setattr(api, "_dotnet", lambda: str(finishing))
    assert api.ensure_index(cfg, timeout=_FOREVER) == cached
    assert cached.read_text() == "Terraria.Main\ttype\tclass\n"
    cached.unlink()

    hanging = _fake_dotnet(tmp_path, hangs=True)
    monkeypatch.setattr(api, "_dotnet", lambda: str(hanging))

    with pytest.raises(api.ApiError) as e:
        api.ensure_index(cfg, timeout=_SHORT)

    assert str(e.value) == "indexing the API did not finish within 1s"
    assert not cached.exists(), "a timed-out indexer installed a torn index"
    assert sorted(p.name for p in cached.parent.iterdir()) == [], (
        "the timed-out indexer's half-written staging file was left behind"
    )
    pid = int((tmp_path / "indexer.pid").read_text())
    assert _gone(pid), f"the timed-out indexer (pid {pid}) is still running"


# ---- build.build: a real build that hangs, and one that is killed -----------


def _build_cfg(tmp_path: Path) -> config_mod.Config:
    return config_mod.Config(
        tml_dir=tmp_path / "tml",
        save_dir=tmp_path / "save",
        mod_source=tmp_path / "src",
        mod_source_win=r"C:\Mods\Biomancy",
        mod_name="Biomancy",
        world_win=r"C:\Worlds\Test.wld",
        taskkill=Path("/fake/taskkill"),
        tasklist=Path("/fake/tasklist"),
        powershell=Path("/fake/powershell"),
    )


#: tModLoader's own order: the compile verdict, THEN packaging the .tmod.
_COMPILED = (
    r"Reading properties: Biomancy\nBuilding: Biomancy\n"
    r"Compiling Biomancy.dll\n"
    r"Compilation finished with 0 errors and 0 warnings\n"
)
_PACKAGED = r"Packaging: Biomancy\n"


def test_a_build_that_times_out_reports_the_timeout_and_leaves_no_child(tmp_path):
    cfg = _build_cfg(tmp_path)
    dotnet = cfg.tml_dir / "dotnet" / "dotnet.exe"
    pidfile = tmp_path / "build.pid"

    # POSITIVE CONTROL: a real build that finishes is read off its output.
    _script(dotnet, f"printf '{_COMPILED}{_PACKAGED}'\n")
    done = build.build(cfg, timeout=_FOREVER)
    assert (done.ok, done.timed_out, done.errors, done.warnings) == (
        True,
        False,
        0,
        0,
    )

    _script(
        dotnet,
        f"""
        echo $$ > "{pidfile}"
        printf 'Reading properties: Biomancy\\n'
        exec sleep {_FOREVER}
        """,
    )
    hung = build.build(cfg, timeout=_SHORT)

    assert (hung.ok, hung.timed_out, hung.game_was_open) == (False, True, False)
    assert hung.summary == (
        "the build did not finish within 1s, so nothing is known about "
        "whether the code compiles"
    )
    pid = int(pidfile.read_text())
    assert _gone(pid), f"the timed-out build (pid {pid}) is still running"


@pytest.mark.xfail(
    strict=True,
    reason=(
        "build() reads success off the output alone, so a build killed by a "
        "signal after the compile line but before packaging reports ok=True"
    ),
)
def test_a_build_killed_before_packaging_is_not_reported_as_built(tmp_path):
    """`interpret` returns at the first `Compilation finished` line, and
    `build` never looks at how the process ended. tModLoader prints that line
    BEFORE `Packaging:`, so a build killed in between (OOM killer, an external
    kill, the MCP host reaping its children) wrote no .tmod - and is reported
    as `ok=True` with the summary of a clean build. `restart` then relaunches
    the PREVIOUS .tmod, which its own docstring calls worse than not starting.

    A negative returncode is not the unreliable exit code the module docstring
    distrusts: it is set by `subprocess` only when a signal ended the child.
    """
    cfg = _build_cfg(tmp_path)
    dotnet = cfg.tml_dir / "dotnet" / "dotnet.exe"

    # POSITIVE CONTROL: the same output, run to completion, is a good build.
    _script(dotnet, f"printf '{_COMPILED}{_PACKAGED}'\n")
    assert build.build(cfg, timeout=_FOREVER).ok

    _script(
        dotnet,
        f"""
        printf '{_COMPILED}'
        kill -9 $$
        printf '{_PACKAGED}'
        """,
    )
    killed = build.build(cfg, timeout=_FOREVER)

    assert "Packaging" not in killed.output, "the kill landed after packaging"
    assert "Compilation finished with 0 errors" in killed.output
    assert not killed.ok, (
        f"a build killed by SIGKILL before packaging reported ok=True: "
        f"{killed.summary!r}"
    )


# ---- session._pid_table: a real query that is killed, and one that hangs ----


class _QueryCfg:
    def __init__(self, powershell: Path):
        self.powershell = powershell


def test_a_process_query_killed_mid_output_is_a_broken_query_not_a_short_list(
    tmp_path,
):
    """The query's own child dies having printed one of two lines. That half
    list must not be read as "only this game is running": every caller then
    acts on it - refuses nothing, kills too little, releases a session."""
    lines = r"4808 133000000000000001\n5150 133000000000000002\n"

    # POSITIVE CONTROL: the same real child, exiting 0, is read in full.
    whole = _script(tmp_path / "ok" / "powershell.exe", f"printf '{lines}'\n")
    assert session_mod._pid_table(_QueryCfg(whole)) == {
        4808: "133000000000000001",
        5150: "133000000000000002",
    }

    killed = _script(
        tmp_path / "killed" / "powershell.exe",
        """
        printf '4808 133000000000000001\\n'
        kill -9 $$
        printf '5150 133000000000000002\\n'
        """,
    )
    assert session_mod._pid_table(_QueryCfg(killed)) is None

    with pytest.raises(session_mod.SessionError) as e:
        session_mod._tml_pids(_QueryCfg(killed))
    assert str(e.value).startswith(
        "the tModLoader process query failed, so whether a game is running is "
        "unknown. Nothing was acted on."
    )


def test_a_process_query_timeout_is_none_but_an_interrupt_is_not_swallowed(
    monkeypatch, tmp_path
):
    cfg = _QueryCfg(tmp_path / "powershell.exe")
    calls: list[float] = []

    def answers(cmd, **kwargs):
        calls.append(kwargs["timeout"])
        return subprocess.CompletedProcess(cmd, 0, "4808 1\n", "")

    def times_out(cmd, **kwargs):
        calls.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    def interrupted(cmd, **kwargs):
        raise KeyboardInterrupt

    # POSITIVE CONTROL: an answering query is read, and is bounded.
    monkeypatch.setattr(session_mod.subprocess, "run", answers)
    assert session_mod._pid_table(cfg) == {4808: "1"}

    monkeypatch.setattr(session_mod.subprocess, "run", times_out)
    assert session_mod._pid_table(cfg) is None
    assert calls == [60, 60]

    # Ctrl-C is the caller's, not a broken query: it must not turn into the
    # "unknown" answer and let the caller carry on.
    monkeypatch.setattr(session_mod.subprocess, "run", interrupted)
    with pytest.raises(KeyboardInterrupt):
        session_mod._pid_table(cfg)


# ---- stop(): a taskkill that hangs, and a stop that is interrupted ----------


def _stoppable(tmp_path, monkeypatch, table: ProcessTable) -> Session:
    table.install(monkeypatch)
    session = Session(
        cfg=FakeCfg(tmp_path), mode="server_client", port=1, player="n43n"
    )
    session.started = {4808, 5150}
    return session


def test_a_taskkill_that_times_out_leaves_its_pid_owned_and_retryable(
    tmp_path, monkeypatch
):
    table = ProcessTable(
        {4808, 5150},
        kill_raises={5150: subprocess.TimeoutExpired(["taskkill"], 30)},
    )
    session = _stoppable(tmp_path, monkeypatch, table)

    with pytest.raises(session_mod.SessionError) as e:
        session_mod.stop(session.cfg, session, settle=_SETTLE)

    assert str(e.value).startswith(
        "taskkill was issued for [4808, 5150], but [5150] is still running 0s later."
    )
    assert table.aimed == [4808, 5150], "the hung taskkill stopped the others"
    assert table.live == {5150}
    assert session.started == {5150}, (
        "the pid whose kill hung was released, so nothing owns a running game"
    )

    # POSITIVE CONTROL: the retry the message promises reaches exactly it.
    table.kill_raises.clear()
    assert session_mod.stop(session.cfg, session, settle=_SETTLE) == [5150]
    assert session.started == set()
    assert table.live == set()


def test_a_stop_interrupted_mid_settle_keeps_every_unverified_pid(
    tmp_path, monkeypatch
):
    """Ctrl-C during the settle wait lands between the kill and the check.
    Nothing has been VERIFIED gone, so nothing may leave the session - the
    server's `stop` keeps `_session` on any exception, and the retry has to
    find every pid still listed."""
    table = ProcessTable({4808, 5150}, unkillable={4808, 5150})
    session = _stoppable(tmp_path, monkeypatch, table)
    trigger = session.cfg.artifact(session.cfg.artifacts.trigger, server=False)
    trigger.write_text("shot:full@n43n")

    def interrupted(seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(session_mod.time, "sleep", interrupted)
    with pytest.raises(KeyboardInterrupt):
        session_mod.stop(session.cfg, session, settle=_FOREVER)

    assert table.aimed == [4808, 5150]
    assert session.started == {4808, 5150}, (
        "an interrupted stop let go of pids it never saw leave the table"
    )
    assert trigger.read_text() == "shot:full@n43n"

    # POSITIVE CONTROL: the retry finishes the job and releases the trigger.
    monkeypatch.undo()
    table.install(monkeypatch)
    table.unkillable.clear()
    assert session_mod.stop(session.cfg, session, settle=_SETTLE) == [4808, 5150]
    assert session.started == set()
    assert not trigger.exists()


# ---- launch() and join(): interrupted waits, and the unwind's own query -----


def _launchable(tmp_path, monkeypatch, table: ProcessTable, wait):
    """Spawning adds the server (4808) then the client (5150) to `table`."""
    table.install(monkeypatch)
    spawned = iter((4808, 5150))
    monkeypatch.setattr(
        session_mod.subprocess, "Popen", lambda cmd, **k: table.live.add(next(spawned))
    )
    monkeypatch.setattr(session_mod, "_wait_ready", wait)
    return FakeCfg(tmp_path)


def _ready(cfg, **kwargs):
    return None


def _never_ready(cfg, **kwargs):
    raise session_mod.SessionError("no live heartbeat within 300s")


def test_an_interrupted_launch_kills_what_it_spawned_and_reraises_the_interrupt(
    tmp_path, monkeypatch
):
    pressed = KeyboardInterrupt()

    def interrupted(cfg, **kwargs):
        raise pressed

    table = ProcessTable(set())
    cfg = _launchable(tmp_path, monkeypatch, table, interrupted)

    with pytest.raises(KeyboardInterrupt) as e:
        session_mod.launch(cfg, "server_client", port=1)

    assert e.value is pressed, "the unwind replaced the interrupt"
    assert sorted(table.aimed) == [4808, 5150]
    assert table.live == set(), f"an interrupted launch left {table.live} running"

    # POSITIVE CONTROL: the same launch, ready, keeps what it started.
    table2 = ProcessTable(set())
    cfg = _launchable(tmp_path, monkeypatch, table2, _ready)
    sess = session_mod.launch(cfg, "server_client", port=1)
    assert (sess.started, table2.aimed) == ({4808, 5150}, [])


@pytest.mark.xfail(
    strict=True,
    reason=(
        "launch's unwind reads a failed pid query as 'nothing spawned', so a "
        "failed launch leaves its game running and says nothing about it"
    ),
)
def test_a_launch_whose_unwind_query_fails_does_not_orphan_silently(
    tmp_path, monkeypatch
):
    """session.py:2270 is `salvage = _pid_table(cfg) or {}`. When that one
    query fails (a 60s PowerShell timeout on a loaded machine) and the next
    one - `stop`'s own - answers, `stop` is handed an empty `started`, kills
    nothing, returns [] without raising, and so attaches no note. The caller
    sees only the readiness timeout; the server and client it started are
    left running, owned by nobody, and the next `launch` refuses over them.
    The comment above `_tml_pids_or_empty` says the cost is "kills nothing,
    minus the shadowed diagnosis" - but here the diagnosis is gone too."""
    # POSITIVE CONTROL: with the unwind's query answering, the spawn is killed.
    table = ProcessTable(set())
    cfg = _launchable(tmp_path, monkeypatch, table, _never_ready)
    with pytest.raises(session_mod.SessionError, match="no live heartbeat"):
        session_mod.launch(cfg, "server_client", port=1)
    assert table.live == set()

    # Query 1 is the launch's own `existing` check; query 2 is the salvage.
    table = ProcessTable(set(), broken={2})
    cfg = _launchable(tmp_path, monkeypatch, table, _never_ready)
    with pytest.raises(session_mod.SessionError, match="no live heartbeat") as e:
        session_mod.launch(cfg, "server_client", port=1)

    told = getattr(e.value, "__notes__", [])
    assert table.live == set() or told, (
        f"the failed launch left pids {sorted(table.live)} running and the "
        f"error carries no note saying so: {str(e.value)!r}"
    )


def _joinable(tmp_path, monkeypatch, table: ProcessTable, ready):
    """A running session (4808 server, 5150 client); spawning adds 6100."""
    table.install(monkeypatch)
    monkeypatch.setattr(
        session_mod.subprocess, "Popen", lambda cmd, **k: table.live.add(6100)
    )
    monkeypatch.setattr(session_mod, "_client_is_ready", ready)
    monkeypatch.setattr(session_mod.time, "sleep", lambda s: None)
    cfg = FakeCfg(tmp_path)
    session = Session(
        cfg=cfg,
        mode="server_client",
        port=7810,
        player="n43n",
        world=r"C:\fake\World.wld",
        started={4808, 5150},
    )
    return cfg, session


def test_an_interrupted_join_kills_only_its_own_client_and_reraises(
    tmp_path, monkeypatch
):
    def interrupted(cfg, player):
        raise KeyboardInterrupt

    table = ProcessTable({4808, 5150})
    cfg, session = _joinable(tmp_path, monkeypatch, table, interrupted)

    with pytest.raises(KeyboardInterrupt):
        session_mod.join(cfg, session, "tst2", timeout=_FOREVER)

    assert table.aimed == [6100]
    assert table.live == {4808, 5150}, "the interrupted join took the session down"
    assert (session.started, session.joined) == ({4808, 5150}, [])

    # POSITIVE CONTROL: a join that becomes ready records its client.
    table = ProcessTable({4808, 5150})
    cfg, session = _joinable(tmp_path, monkeypatch, table, lambda c, p: True)
    session_mod.join(cfg, session, "tst2", timeout=_FOREVER)
    assert (session.started, session.joined, table.aimed) == (
        {4808, 5150, 6100},
        ["tst2"],
        [],
    )


@pytest.mark.xfail(
    strict=True,
    reason=(
        "join's unwind treats a failed pid query as 'nothing stranded', so it "
        "never calls stop and the spawned client is orphaned with no note"
    ),
)
def test_a_join_whose_unwind_query_fails_does_not_orphan_silently(
    tmp_path, monkeypatch
):
    """session.py:2408-2410 is `stranded_table = _pid_table(cfg) or {}` and
    then `if stranded:` - so a broken query skips `stop` entirely. Unlike
    `launch`, there is not even `stop`'s own query to raise and be attached as
    a note: with PowerShell failing from here on, the caller gets the bare
    readiness error, the client it just spawned keeps running, and nothing -
    not the session, not the error - records that it exists."""
    # POSITIVE CONTROL: with the query answering, the stranded client dies.
    table = ProcessTable({4808, 5150})
    cfg, session = _joinable(tmp_path, monkeypatch, table, lambda c, p: False)
    with pytest.raises(session_mod.SessionError, match="world-ready heartbeat"):
        session_mod.join(cfg, session, "tst2", timeout=0.0)
    assert (table.aimed, table.live) == ([6100], {4808, 5150})

    # Query 1 is the join's own `before`; every query after it fails.
    table = ProcessTable({4808, 5150}, broken=range(2, 100))
    cfg, session = _joinable(tmp_path, monkeypatch, table, lambda c, p: False)
    with pytest.raises(session_mod.SessionError, match="world-ready heartbeat") as e:
        session_mod.join(cfg, session, "tst2", timeout=0.0)

    told = getattr(e.value, "__notes__", [])
    assert 6100 not in table.live or told, (
        "the failed join left its client (6100) running and the error carries "
        f"no note saying so: {str(e.value)!r}"
    )


# ---- the trigger and capture-lock claims, interrupted ------------------------


def test_an_interrupt_between_staging_and_link_leaves_no_staging_file(
    tmp_path, monkeypatch
):
    trigger = tmp_path / "Biomancy-trigger.txt"

    # POSITIVE CONTROL: an uninterrupted claim lands whole, staging removed.
    session_mod._claim_atomically(trigger, "diag@n43n")
    assert trigger.read_text(encoding="utf-8") == "diag@n43n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["Biomancy-trigger.txt"]
    trigger.unlink()

    def interrupted(src, dst):
        raise KeyboardInterrupt

    monkeypatch.setattr(session_mod.os, "link", interrupted)
    with pytest.raises(KeyboardInterrupt):
        session_mod._claim_atomically(trigger, "diag@n43n")

    assert list(tmp_path.iterdir()) == [], (
        "an interrupted claim left its staging file (or a trigger) behind"
    )


def _publish(cfg: FakeCfg) -> None:
    cfg.artifact(cfg.artifacts.commands, server=False).write_text(
        "diag\tnoarg\tstate dump\ncapture\tnoarg\tsave a screenshot\n"
    )


def test_a_capture_interrupted_while_waiting_for_its_reply_releases_the_lock(
    tmp_path, monkeypatch
):
    """The lock is HELD through the reply wait, and `ask`'s `finally` is all
    that gives it back. An interrupt there must not leave a lock behind - nor
    skip the stamp, since the request is on the trigger and the game may still
    take the picture in this very second."""
    cfg = FakeCfg(tmp_path)
    _publish(cfg)
    sess = Session(cfg=cfg, mode="server_client", port=1, player="n43n")
    lock = cfg.artifact(cfg.artifacts.capture_lock, server=False)
    stamp = cfg.artifact(cfg.artifacts.capture_stamp, server=False)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)
    result = sess.path(sess._names(False, "n43n").result, server=False)
    real_sleep = session_mod.time.sleep
    held: list[bool] = []

    # POSITIVE CONTROL: the game answers during the wait; the lock goes back.
    def answers(seconds):
        held.append(lock.exists())
        trigger.unlink(missing_ok=True)
        result.write_text("ok\n")
        real_sleep(0)

    monkeypatch.setattr(session_mod.time, "sleep", answers)
    reply = sess.ask("capture", timeout=_FOREVER)
    assert (reply.text, reply.ok) == ("ok", True)
    assert held and all(held), "the lock was not held through the reply wait"
    assert not lock.exists()
    stamp.unlink()
    held.clear()

    def interrupted(seconds):
        held.append(lock.exists())
        raise KeyboardInterrupt

    monkeypatch.setattr(session_mod.time, "sleep", interrupted)
    with pytest.raises(KeyboardInterrupt):
        sess.ask("capture", timeout=_FOREVER)

    assert held == [True], "the interrupt did not land inside the held lock"
    assert not lock.exists(), "an interrupted capture kept the capture lock"
    assert float(stamp.read_text(encoding="utf-8")) > 0, "no stamp was written"
    request = parse(trigger.read_text(encoding="utf-8"))
    assert (request.command, request.target) == ("capture", "n43n"), (
        "the request is left claimed exactly as a timeout leaves it"
    )


# ---- budgets: a wait must not sleep past what is left of it ------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "_await_file sleeps a fixed 0.5s per poll whatever is left of its "
        "budget, so a short timeout is overshot by up to 0.5s"
    ),
)
def test_waiting_for_a_file_does_not_sleep_past_its_own_deadline(tmp_path, monkeypatch):
    """session.py:1762 is `time.sleep(0.5)`, unclamped. `stop`'s settle poll
    and `wait_until` both sleep `min(poll, left)` - `stop`'s docstring says
    the poll "cannot overshoot its own bound" - but every `ask`, `diag` and
    `shot` reply wait goes through this loop. `wait_until` hands its LAST poll
    whatever sliver of budget remains, so its final `ask` takes up to half a
    second longer than the whole call was allowed; a caller asking for a
    0.1s wait gets 0.5s, five times the budget."""
    clock = FakeClock()
    monkeypatch.setattr(session_mod, "time", clock)
    sess = Session(cfg=FakeCfg(tmp_path), mode="server_client", port=1, player="n43n")

    # POSITIVE CONTROL: a file already there costs no wait at all.
    present = tmp_path / "reply.txt"
    present.write_text("ok\n")
    sess._await_file(present, timeout=0.1, what="reply")
    assert clock.slept == []

    with pytest.raises(TriggerError, match="no reply within 0s"):
        sess._await_file(tmp_path / "absent.txt", timeout=0.1, what="reply")

    assert clock.now <= 0.1, (
        f"a 0.1s wait slept {clock.slept} - {clock.now:.2f}s in total"
    )


# ---- saves: snapshots and restores, interrupted -------------------------------

WORLD = "TestWorld"


def _no_pids(_cfg) -> set[int]:
    return set()


def _save_cfg(root: Path) -> config_mod.Config:
    save = root / "tModLoader"
    (save / "Worlds").mkdir(parents=True, exist_ok=True)
    (save / "Players").mkdir(parents=True, exist_ok=True)
    return replace(_build_cfg(root), save_dir=save, world_win=rf"C:\Worlds\{WORLD}.wld")


def _populate(cfg: config_mod.Config, world_body: bytes) -> None:
    (cfg.save_dir / "Worlds" / f"{WORLD}.wld").write_bytes(world_body)
    (cfg.save_dir / "Worlds" / f"{WORLD}.twld").write_bytes(b"tmod-v1")
    (cfg.save_dir / "Players" / "n43n.plr").write_bytes(b"player-v1")


def _snapshot_world(cfg, label: str) -> bytes:
    return (saves.snapshot_root(cfg) / label / "Worlds" / f"{WORLD}.wld").read_bytes()


def test_a_snapshot_interrupted_mid_copy_leaves_the_previous_one_whole(
    tmp_path, monkeypatch
):
    cfg = _save_cfg(tmp_path)
    _populate(cfg, b"old-state")
    saves.take(cfg, "pre-test", pids=_no_pids)

    _populate(cfg, b"new-state")
    real_copy = saves.shutil.copy2
    copies = {"n": 0}

    def interrupted_second_copy(src, dst):
        copies["n"] += 1
        if copies["n"] == 2:
            raise KeyboardInterrupt
        return real_copy(src, dst)

    monkeypatch.setattr(saves.shutil, "copy2", interrupted_second_copy)
    with pytest.raises(KeyboardInterrupt):
        saves.take(cfg, "pre-test", pids=_no_pids)
    monkeypatch.undo()

    held = saves.read(cfg, "pre-test")
    assert held is not None, "an interrupted re-take destroyed the old snapshot"
    assert _snapshot_world(cfg, "pre-test") == b"old-state"
    assert [s.label for s in saves.listing(cfg)] == ["pre-test"], (
        "the half-copied staging directory is listed as a snapshot"
    )

    # POSITIVE CONTROL: the next take replaces it and tidies the leftover.
    saves.take(cfg, "pre-test", pids=_no_pids)
    assert _snapshot_world(cfg, "pre-test") == b"new-state"
    assert sorted(p.name for p in saves.snapshot_root(cfg).iterdir()) == ["pre-test"]


def test_a_retake_interrupted_at_the_swap_keeps_the_old_snapshot(tmp_path, monkeypatch):
    """`take`'s swap. The old snapshot is renamed to `.<label>.replaced`,
    then the staging directory is renamed into place. The put-back was in
    `except OSError`, so a KeyboardInterrupt (or any signal handler's
    exception) landing on that second rename skipped it, and afterwards
    `read(label)` was None, `listing` hid both dot-directories,
    and `restore(label)` answered "there is no snapshot called ...". The old
    snapshot survived only as a hidden directory that the NEXT take of the
    label deleted first thing - the "re-taking destroyed both" state the
    comment above the swap says this ordering exists to prevent.

    When `restore` re-takes `auto-before-restore`, this is the undo."""
    cfg = _save_cfg(tmp_path)
    _populate(cfg, b"old-state")
    saves.take(cfg, "pre-test", pids=_no_pids)
    _populate(cfg, b"new-state")

    real_replace = Path.replace
    fails_with: list[BaseException] = []

    def swap(self, target):
        if self.name == ".pre-test.partial" and fails_with:
            raise fails_with.pop()
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", swap)

    # POSITIVE CONTROL: an OSError at the same instant puts the old one back.
    fails_with.append(OSError("resource busy"))
    with pytest.raises(saves.SaveError, match="could not take the snapshot"):
        saves.take(cfg, "pre-test", pids=_no_pids)
    assert _snapshot_world(cfg, "pre-test") == b"old-state"

    fails_with.append(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        saves.take(cfg, "pre-test", pids=_no_pids)
    monkeypatch.undo()

    assert saves.read(cfg, "pre-test") is not None, (
        "an interrupted re-take left no 'pre-test' snapshot: the old one sits "
        f"hidden in {sorted(p.name for p in saves.snapshot_root(cfg).iterdir())}"
    )
    assert _snapshot_world(cfg, "pre-test") == b"old-state"


def test_a_retake_interrupted_just_after_moving_the_old_snapshot_aside_keeps_it(
    tmp_path, monkeypatch
):
    """The other half of the swap: an interrupt that lands once the old
    snapshot's rename to `.<label>.replaced` has RETURNED, before anything
    after it runs. A put-back decided by a flag set after that rename skips
    this instant (the flag is still unset while the rename is done on disk),
    so the put-back is decided from what is on disk.
    """
    cfg = _save_cfg(tmp_path)
    _populate(cfg, b"old-state")
    saves.take(cfg, "pre-test", pids=_no_pids)
    _populate(cfg, b"new-state")

    real_replace = Path.replace
    armed = {"on": True}

    def interrupted_after_aside(self, target):
        moved = real_replace(self, target)
        if armed["on"] and self.name == "pre-test":
            armed["on"] = False
            raise KeyboardInterrupt
        return moved

    monkeypatch.setattr(Path, "replace", interrupted_after_aside)
    with pytest.raises(KeyboardInterrupt):
        saves.take(cfg, "pre-test", pids=_no_pids)
    monkeypatch.undo()
    if armed["on"]:
        pytest.fail("the old snapshot was never moved aside - the hook point moved")

    assert saves.read(cfg, "pre-test") is not None, (
        "an interrupt just after the aside rename left no 'pre-test' snapshot: "
        f"{sorted(p.name for p in saves.snapshot_root(cfg).iterdir())}"
    )
    assert _snapshot_world(cfg, "pre-test") == b"old-state"

    # POSITIVE CONTROL: uninterrupted, the same re-take replaces it and tidies up.
    saves.take(cfg, "pre-test", pids=_no_pids)
    assert _snapshot_world(cfg, "pre-test") == b"new-state"
    assert sorted(p.name for p in saves.snapshot_root(cfg).iterdir()) == ["pre-test"]


def test_a_restore_interrupted_mid_copy_is_on_record_and_its_retry_keeps_the_undo(
    tmp_path, monkeypatch
):
    """The record is written as "mixed" BEFORE the first byte moves, so an
    interrupt - which reaches no `except OSError` - still leaves the next
    restore knowing the save on disk is half of each. The retry must then
    KEEP the undo rather than re-taking it from the half-restored save."""
    cfg = _save_cfg(tmp_path)
    _populate(cfg, b"world-v1")
    saves.take(cfg, "base", pids=_no_pids)
    _populate(cfg, b"played-on")

    real_copy = saves.shutil.copy2
    into_save = {"n": 0}

    def interrupted_second_put_back(src, dst):
        if Path(dst).is_relative_to(cfg.save_dir):
            into_save["n"] += 1
            if into_save["n"] == 2:
                raise KeyboardInterrupt
        return real_copy(src, dst)

    monkeypatch.setattr(saves.shutil, "copy2", interrupted_second_put_back)
    with pytest.raises(KeyboardInterrupt):
        saves.restore(cfg, "base", pids=_no_pids)
    monkeypatch.undo()

    assert into_save["n"] == 2, "the interrupt did not land mid-restore"
    assert saves.restore_state(cfg) == {
        "state": "mixed",
        "from": "base",
        "undo": saves.BEFORE_RESTORE,
    }
    assert _snapshot_world(cfg, saves.BEFORE_RESTORE) == b"played-on"

    # POSITIVE CONTROL: the retry completes, keeping the undo it already had.
    done = saves.restore(cfg, "base", pids=_no_pids)
    assert (done.undo, done.undo_kept) == (saves.BEFORE_RESTORE, "mixed")
    assert (cfg.save_dir / "Worlds" / f"{WORLD}.wld").read_bytes() == b"world-v1"
    assert _snapshot_world(cfg, saves.BEFORE_RESTORE) == b"played-on", (
        "the retry re-took the undo from the half-restored save and lost the "
        "only copy of the played-on world"
    )
    record = json.loads(
        (saves.snapshot_root(cfg) / saves.RESTORE_STATE).read_text(encoding="utf-8")
    )
    assert record["state"] == "restored"
