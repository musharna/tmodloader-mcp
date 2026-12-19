"""Concurrency and re-entrancy: parallel calls on shared files, caches and state.

Two sessions sharing one save directory is the SUPPORTED arrangement here (see
`session._claim_atomically`), and under mcp 2.x a sync prompt or tool runs in a
worker thread, so "parallel" means real threads inside one server as well as
two server processes on one machine. Every interleaving below is forced
deterministically - a hook runs the competing call at the exact point the race
needs, or two threads are sequenced with Events - so no test depends on how
fast this machine schedules anything. Timeouts on Event waits and joins are
hang guards only; no assertion is decided by a clock.

Tests marked `xfail(strict=True)` reproduce a bug that is still present. Each
one was seen to fail for its stated reason on the current code; strict means a
fix makes it XPASS and fails the suite until the marker is removed.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from tmodloader_mcp import config as config_mod
from tmodloader_mcp import saves
from tmodloader_mcp import server as server_mod
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.triggers import Reply, artifacts_for

#: Hang guard for Event waits and thread joins. Never an assertion's decider.
GUARD = 5.0

WORLD = "TestWorld"
FOUR = {
    f"Worlds/{WORLD}.wld",
    f"Worlds/{WORLD}.twld",
    "Players/n43n.plr",
    "Players/n43n.tplr",
}


def _no_pids(_cfg) -> set[int]:
    return set()


def _save_cfg(root: Path) -> config_mod.Config:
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


def _write_save(cfg: config_mod.Config, version: str) -> None:
    (cfg.save_dir / "Worlds" / f"{WORLD}.wld").write_bytes(f"wld-{version}".encode())
    (cfg.save_dir / "Worlds" / f"{WORLD}.twld").write_bytes(f"twld-{version}".encode())
    (cfg.save_dir / "Players" / "n43n.plr").write_bytes(f"plr-{version}".encode())
    (cfg.save_dir / "Players" / "n43n.tplr").write_bytes(f"tplr-{version}".encode())


def _files_in(snapshot: Path) -> set[str]:
    return {
        p.relative_to(snapshot).as_posix()
        for p in snapshot.rglob("*")
        if p.is_file() and p.name != saves.MANIFEST
    }


def _control(observed, expected, what: str) -> None:
    """A POSITIVE CONTROL inside an `xfail(raises=AssertionError)` test.

    Not an `assert`: `raises=AssertionError` would absorb a failing control as
    the expected failure, so a broken legitimate path would read as the bug
    reproducing. `pytest.fail` raises `Failed`, which is not an
    AssertionError, so a broken control fails the test outright.
    """
    if observed != expected:
        pytest.fail(f"positive control broke - {what}: {observed!r} != {expected!r}")


# ---- saves: two processes taking or restoring at once -----------------------


def test_two_takes_of_one_label_never_publish_a_snapshot_missing_a_listed_file(
    tmp_path, monkeypatch
):
    """Process A is between files when process B takes the same label.

    B's `rmtree(staging)` removes the `.wld` A already copied; A's next
    `mkdir(parents=True)` recreates the directory and A carries on, writes a
    manifest naming all four files, and swaps its three-file staging in over
    B's complete one. Both calls report success. A later `restore` of that
    label then skips the absent `.wld` and keeps the live one beside the
    snapshot's `.twld` - the mismatched pair the module docstring calls worse
    than no snapshot.
    """
    cfg = _save_cfg(tmp_path)
    _write_save(cfg, "v1")

    # POSITIVE CONTROL: an uncontended take holds exactly what it lists.
    solo = saves.take(cfg, "solo", pids=_no_pids)
    _control(set(solo.files), FOUR, "an uncontended take's manifest")
    _control(_files_in(saves.snapshot_root(cfg) / "solo"), FOUR, "an uncontended take")

    real_sources = saves._sources
    seen = {"outer": True}
    other: list = []

    def interleaved(c, world=None):
        items = real_sources(c, world)
        if not seen["outer"]:
            return items
        seen["outer"] = False

        def gen():
            for index, item in enumerate(items):
                if index == 1:
                    # A has copied the .wld; B's whole take runs now.
                    try:
                        other.append(saves.take(cfg, "pre", pids=_no_pids))
                    except saves.SaveError as refused:
                        other.append(refused)
                yield item

        return gen()

    monkeypatch.setattr(saves, "_sources", interleaved)
    first = saves.take(cfg, "pre", pids=_no_pids)
    monkeypatch.setattr(saves, "_sources", real_sources)

    if len(other) != 1:
        # Not an assert: `raises=AssertionError` would absorb it, and an
        # interleave that never ran must not count as the bug reproducing.
        pytest.fail("the competing take never ran - the hook point moved")
    assert set(first.files) == FOUR
    published = saves.read(cfg, "pre")
    assert published is not None
    assert _files_in(saves.snapshot_root(cfg) / "pre") == set(published.files), (
        "the published snapshot does not hold every file its manifest lists"
    )


#: Holds an exclusive flock on argv[1] until its stdin closes or it is killed:
#: a take in another process, at the point it owns its label's staging.
_HOLDER = (
    "import fcntl, os, sys\n"
    "fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY)\n"
    "fcntl.flock(fd, fcntl.LOCK_EX)\n"
    "print('held', flush=True)\n"
    "sys.stdin.read()\n"
)


def test_a_take_another_process_holds_is_refused_until_that_process_dies(tmp_path):
    """The re-entrant interleaving above runs inside one process; this is the
    same exclusion between two real processes, and the property the fixed
    staging name depends on: a holder that dies (SIGKILL, so nothing of its
    own cleans up) frees the label for the next take with no marker to clear.
    """
    cfg = _save_cfg(tmp_path)
    _write_save(cfg, "v1")
    staging = saves.snapshot_root(cfg) / ".pre.partial"
    staging.mkdir(parents=True)
    (staging / "torn.wld").write_bytes(b"half")

    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(staging)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline() == "held\n"

        with pytest.raises(
            saves.SaveError, match="another take of 'pre' is in progress"
        ):
            saves.take(cfg, "pre", pids=_no_pids)
        # Refused without touching the holder's staging or publishing anything.
        assert sorted(p.name for p in staging.iterdir()) == ["torn.wld"]
        assert saves.read(cfg, "pre") is None
    finally:
        holder.kill()
        holder.wait(timeout=GUARD)

    # POSITIVE CONTROL: with the holder dead, the leftover is reclaimed and the
    # take is whole - none of the torn file, all four of the live ones.
    held = saves.take(cfg, "pre", pids=_no_pids)
    assert set(held.files) == FOUR
    assert _files_in(saves.snapshot_root(cfg) / "pre") == FOUR
    assert not staging.exists()


@pytest.mark.parametrize("replaced", [True, False], ids=["reclaimed", "removed"])
def test_a_take_whose_staging_moves_before_it_locks_leaves_it_alone(
    tmp_path, monkeypatch, replaced
):
    """Between opening the staging directory and locking it, the take holding
    it can finish (renaming it into place) and another can claim a fresh one
    under the same name. The lock is then on a directory that is no longer the
    staging, and emptying "the staging" would empty the other take's copy.
    The moved-away case refuses the same way, not as an unexplained OSError.
    """
    cfg = _save_cfg(tmp_path)
    _write_save(cfg, "v1")
    root = saves.snapshot_root(cfg)
    staging = root / ".pre.partial"
    real_lock = saves._lock
    calls = {"n": 0}

    def moved_first(fd):
        calls["n"] += 1
        if calls["n"] == 1:
            staging.replace(root / "elsewhere")
            if replaced:
                staging.mkdir()
                (staging / "theirs.wld").write_bytes(b"in flight")
        return real_lock(fd)

    monkeypatch.setattr(saves, "_lock", moved_first)
    with pytest.raises(saves.SaveError, match="another take of 'pre' is in progress"):
        saves.take(cfg, "pre", pids=_no_pids)
    if calls["n"] != 1:
        pytest.fail("the lock was never taken - the hook point moved")
    if replaced:
        assert (staging / "theirs.wld").read_bytes() == b"in flight"
        # POSITIVE CONTROL: once that take is done with the name, this one runs.
        staging.joinpath("theirs.wld").unlink()
        staging.rmdir()
    assert set(saves.take(cfg, "pre", pids=_no_pids).files) == FOUR


def test_two_overlapping_restores_both_complete(tmp_path, monkeypatch):
    """Process A has written its "mixed" record to staging when process B runs
    a whole restore. B's staging write lands on A's name and B's replace
    consumes it, so A's own replace finds nothing and A's restore refuses -
    after it has already re-taken the undo, and with nothing restored."""
    cfg = _save_cfg(tmp_path)
    _write_save(cfg, "v1")
    saves.take(cfg, "one", pids=_no_pids)
    _write_save(cfg, "v2")
    saves.take(cfg, "two", pids=_no_pids)
    _write_save(cfg, "v3")

    real_replace = Path.replace
    armed = {"on": True}
    other: list = []

    def interleaved(self, target):
        # Matched loosely so a fix that renames the staging file still meets
        # the hook: any staged write of the record, the first time.
        staged_record = self.name.startswith(f".{saves.RESTORE_STATE}")
        if armed["on"] and staged_record and self.name.endswith(".partial"):
            armed["on"] = False
            other.append(saves.restore(cfg, "two", pids=_no_pids))
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", interleaved)
    # CAUGHT, NOT LEFT TO PROPAGATE: under the bug this call is the one that
    # raises, and a bare call would make every check below it - the positive
    # control included - dead code on exactly the runs that reproduce it.
    try:
        first = saves.restore(cfg, "one", pids=_no_pids)
        refused = None
    except saves.SaveError as raised:
        first, refused = None, raised
    monkeypatch.setattr(Path, "replace", real_replace)

    if armed["on"]:
        pytest.fail("the record write was never intercepted - the hook point moved")

    # POSITIVE CONTROL, checked whatever A did: the overlapping restore B ran
    # to completion and put back the snapshot it was asked for.
    assert [r.label for r in other] == ["two"]
    assert set(other[0].files) == FOUR
    assert other[0].undo == saves.BEFORE_RESTORE

    # THE BUG, and only the stated one: any other refusal is a real failure.
    if refused is not None:
        if "could not record the restore of 'one'" not in str(refused):
            pytest.fail(f"A refused for an unexpected reason: {refused}")
        raise refused

    # A did not refuse, so what it promised must be on disk.
    assert first is not None and first.label == "one"
    assert (cfg.save_dir / "Worlds" / f"{WORLD}.wld").read_bytes() == b"wld-v1"
    assert saves.restore_state(cfg) == {
        "state": "restored",
        "from": "one",
        "undo": saves.BEFORE_RESTORE,
    }


# ---- config: the claim probe behind every tool call -------------------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "config._claim_support names its probe files per PROCESS, so two "
        "threads probing one directory delete each other's probe; the loser "
        "returns 'cannot support an exclusive claim' and lru_cache pins it, "
        "failing every later tool call with 'configuration is unusable'"
    ),
)
def test_a_racing_claim_probe_never_pins_a_false_verdict(tmp_path, monkeypatch):
    """Reachable inside ONE server: the prompts (`diagnose_silence`,
    `start_a_session`) call `_cfg()` without `_ONE_AT_A_TIME`, and the SDK runs
    them in worker threads, so on a cold cache a prompt and a tool probe the
    save directory at once.

    The order forced here: A probes fully; B writes the shared probe source;
    A's cleanup unlinks it; B links a source that is gone, gets ENOENT, and
    reports the directory as unable to link - and B finishes first, so its
    answer is the one `lru_cache` keeps.
    """
    # POSITIVE CONTROL: this directory links fine when probed alone.
    solo = tmp_path / "solo"
    solo.mkdir()
    config_mod._claim_support.cache_clear()
    _control(config_mod._claim_support(str(solo)), None, "a solo probe")

    raced = tmp_path / "raced"
    raced.mkdir()
    config_mod._claim_support.cache_clear()

    b_wrote = threading.Event()
    a_unlinked = threading.Event()
    b_done = threading.Event()
    real_link = os.link
    real_unlink = Path.unlink

    def link(src, dst, *args, **kwargs):
        if threading.current_thread().name == "probe-B":
            b_wrote.set()
            a_unlinked.wait(GUARD)
        return real_link(src, dst, *args, **kwargs)

    def unlink(self, missing_ok=False):
        if (
            threading.current_thread().name == "probe-A"
            and "claimprobe" in self.name
            and not self.name.endswith(".claim")
        ):
            b_wrote.wait(GUARD)
            real_unlink(self, missing_ok=missing_ok)
            a_unlinked.set()
            b_done.wait(GUARD)
            return
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(config_mod.os, "link", link)
    monkeypatch.setattr(Path, "unlink", unlink)

    verdicts: dict[str, str | None] = {}

    def probe(name):
        try:
            verdicts[name] = config_mod._claim_support(str(raced))
        finally:
            if name == "probe-B":
                b_done.set()

    threads = [
        threading.Thread(target=probe, args=(name,), name=name)
        for name in ("probe-A", "probe-B")
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(GUARD * 3)
    monkeypatch.setattr(config_mod.os, "link", real_link)
    monkeypatch.setattr(Path, "unlink", real_unlink)

    try:
        if set(verdicts) != {"probe-A", "probe-B"}:
            pytest.fail(f"a probe thread never finished: {verdicts}")
        if not b_wrote.is_set():
            pytest.fail("probe B never reached its link - the hook point moved")
        # POSITIVE CONTROL, before anything the bug decides: the probe that
        # was not interfered with answered correctly.
        _control(verdicts["probe-A"], None, "the undisturbed probe A")

        # THE BUG, as ONE comparison: B's own verdict and the cached one are
        # both evaluated and reported together, so neither check is dead code
        # behind the other on the runs that reproduce the race.
        assert (verdicts["probe-B"], config_mod._claim_support(str(raced))) == (
            None,
            None,
        ), "a directory that links fine was judged, and cached, as unable to"
    finally:
        config_mod._claim_support.cache_clear()


# ---- server: one tool at a time, and a retry finds the state it left --------


class _SentinelLock:
    """Stands in for `_ONE_AT_A_TIME` and proves a call went through it."""

    class Entered(Exception):
        pass

    def __enter__(self):
        raise self.Entered

    def __exit__(self, *exc):
        return False


def test_every_registered_tool_and_the_resource_enter_the_one_lock(monkeypatch):
    """Behavioural, unlike the AST scan in test_server_surface: whatever the
    SDK actually registered is called, and each must reach the lock before
    doing anything. Arguments are omitted on purpose - the lock is taken
    before they are bound, so even a tool with required arguments proves it.
    """
    import asyncio

    registered = sorted(t.name for t in asyncio.run(server_mod.mcp.list_tools()))
    assert len(registered) == 24

    # POSITIVE CONTROL with the real lock: a tool runs and returns normally.
    monkeypatch.setattr(server_mod, "_session", None)
    assert server_mod.stop() == {"killed_pids": [], "note": "no session was running"}

    class ReachedConfig(Exception):
        """An unlocked tool got as far as reading the install. Stops it there,
        so a regression here can never drive a real game."""

    def no_config():
        raise ReachedConfig

    monkeypatch.setattr(server_mod, "_ONE_AT_A_TIME", _SentinelLock())
    monkeypatch.setattr(server_mod, "_cfg", no_config)
    outcomes = {}
    for name in [*registered, "capture_resource"]:
        try:
            getattr(server_mod, name)()
        except Exception as exc:  # noqa: BLE001 - the type IS the observation
            outcomes[name] = type(exc).__name__
        else:
            outcomes[name] = "returned"

    unlocked = {name: seen for name, seen in outcomes.items() if seen != "Entered"}
    assert unlocked == {}, f"these ran without taking the server lock: {unlocked}"
    assert len(outcomes) == 25


def test_a_refused_call_gives_the_lock_back_so_the_retry_runs(monkeypatch):
    monkeypatch.setattr(server_mod, "_session", None)

    with pytest.raises(ToolError, match="no session — call `launch` first"):
        server_mod.join("tst2")

    assert server_mod._ONE_AT_A_TIME.acquire(blocking=False), (
        "a refusal left the server lock held; every later call would hang"
    )
    server_mod._ONE_AT_A_TIME.release()

    # POSITIVE CONTROL: the next call goes through.
    assert server_mod.stop() == {"killed_pids": [], "note": "no session was running"}


class _WatchedLock:
    """A real lock that announces, per thread, that it is about to wait."""

    def __init__(self):
        self._lock = threading.Lock()
        self.about_to_wait: dict[str, threading.Event] = {}

    def __enter__(self):
        event = self.about_to_wait.get(threading.current_thread().name)
        if event is not None:
            event.set()
        self._lock.acquire()
        return self

    def __exit__(self, *exc):
        self._lock.release()
        return False


class _BlockingSession:
    mode, port, player, world = "server_client", 7810, "n43n", r"C:\W.wld"

    def __init__(self):
        self.started = {11, 22}
        self.joined: list[str] = []
        self.in_ask = threading.Event()
        self.release = threading.Event()
        self.asking = False

    def ask(self, command, *, target=None, argument=None, server=False, timeout=60.0):
        self.asking = True
        self.in_ask.set()
        self.release.wait(GUARD)
        self.asking = False
        return Reply(command=command, text="answered")


def test_stop_waits_for_an_in_flight_trigger_instead_of_tearing_under_it(
    monkeypatch,
):
    """Two calls from one batching client: a `trigger` blocked waiting on the
    game, and a `stop`. Without the lock the stop would kill the game and
    clear `_session` while the trigger still reads through it."""
    fake = _BlockingSession()
    lock = _WatchedLock()
    # Set by whichever comes first: the stop reaching the lock (correct), or
    # the stop actually running (no lock - the torn state this test is for).
    stopper_progressed = threading.Event()
    lock.about_to_wait["stopper"] = stopper_progressed
    stops: list[bool] = []

    def fake_stop(cfg, session, *, settle):
        stops.append(session.asking)
        stopper_progressed.set()
        return sorted(session.started)

    monkeypatch.setattr(server_mod, "_ONE_AT_A_TIME", lock)
    monkeypatch.setattr(server_mod, "_session", fake)
    monkeypatch.setattr(server_mod, "_cfg", lambda: "cfg")
    monkeypatch.setattr(server_mod.session_mod, "stop", fake_stop)

    results: dict[str, object] = {}

    def run(name, call):
        results[name] = call()

    asker = threading.Thread(
        target=run, args=("trigger", lambda: server_mod.trigger("diag")), name="asker"
    )
    asker.start()
    assert fake.in_ask.wait(GUARD), "the trigger never reached the session"

    stopper = threading.Thread(
        target=run, args=("stop", lambda: server_mod.stop()), name="stopper"
    )
    stopper.start()
    assert stopper_progressed.wait(GUARD), "the stop never started"

    # The trigger holds the lock and is parked inside `ask`, so a stop that
    # went through the lock is waiting on it - deterministically, not by
    # timing. Without the lock it has already run, and run mid-ask.
    assert stops == [], "stop tore down the session while a trigger was asking"
    assert server_mod._session is fake

    fake.release.set()
    asker.join(GUARD)
    stopper.join(GUARD)

    assert results["trigger"] == {
        "command": "diag",
        "ok": True,
        "refused": False,
        "text": "answered",
        "note": None,
    }
    assert stops == [False], "stop ran while the trigger was still asking"
    assert results["stop"] == {"killed_pids": [11, 22], "note": None}
    assert server_mod._session is None


def test_a_stop_that_leaves_a_survivor_keeps_the_session_for_the_retry(monkeypatch):
    fake = SimpleNamespace(started={11, 22})
    outcomes = iter([session_mod.SessionError("[22] is still running 10s later"), [22]])

    def fake_stop(cfg, session, *, settle):
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(server_mod, "_session", fake)
    monkeypatch.setattr(server_mod, "_cfg", lambda: "cfg")
    monkeypatch.setattr(server_mod.session_mod, "stop", fake_stop)

    with pytest.raises(ToolError, match=r"\[22\] is still running 10s later"):
        server_mod.stop()
    assert server_mod._session is fake, "a survivor lost its owner"

    # POSITIVE CONTROL: the retry kills it and only then lets the session go.
    assert server_mod.stop() == {"killed_pids": [22], "note": None}
    assert server_mod._session is None


def test_restart_keeps_the_session_when_its_stop_fails_and_drops_it_when_the_build_does(
    monkeypatch,
):
    fake = SimpleNamespace(
        mode="server_client", port=7810, player="n43n", world=r"C:\W.wld"
    )
    built: list[float] = []
    launched: list[tuple] = []

    monkeypatch.setattr(server_mod, "_session", fake)
    monkeypatch.setattr(server_mod, "_cfg", lambda: "cfg")
    monkeypatch.setattr(
        server_mod.build_mod_impl,
        "build",
        lambda cfg, timeout: (
            built.append(timeout) or SimpleNamespace(ok=False, summary="CS1002")
        ),
    )
    monkeypatch.setattr(
        server_mod.session_mod, "launch", lambda *a, **k: launched.append(a)
    )

    def refusing_stop(cfg, session, *args, **kwargs):
        raise session_mod.SessionError("[22] is still running")

    monkeypatch.setattr(server_mod.session_mod, "stop", refusing_stop)
    with pytest.raises(ToolError, match=r"\[22\] is still running"):
        server_mod.restart()
    assert server_mod._session is fake
    assert built == [] and launched == []

    # POSITIVE CONTROL: once stop succeeds the session is released, and a
    # failed build relaunches nothing.
    monkeypatch.setattr(server_mod.session_mod, "stop", lambda *a, **k: [11, 22])
    with pytest.raises(ToolError, match="build failed, so nothing was relaunched"):
        server_mod.restart(build_timeout=7.0)
    assert server_mod._session is None
    assert built == [7.0]
    assert launched == []


# ---- session: releasing the shared trigger while another session claims it -


class _TriggerCfg:
    def __init__(self, root: Path):
        self.root = root
        self.mod_name = "Biomancy"
        self.artifacts = artifacts_for("Biomancy")

    def artifact(self, name: str, *, server: bool) -> Path:
        return self.root / (f"server-{name}" if server else name)


def test_release_puts_back_a_request_that_replaced_ours_mid_release(
    tmp_path, monkeypatch
):
    """Between deciding "this pending request is ours" and taking it, the
    game consumes ours and ANOTHER session claims the slot. The rename then
    takes their request; the re-check must notice and put it back."""
    cfg = _TriggerCfg(tmp_path)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)

    # POSITIVE CONTROL: with no interleave our own request is withdrawn.
    trigger.write_text("diag@n43n", encoding="utf-8")
    session_mod._release_trigger(cfg, player="n43n", port=7810)
    assert not trigger.exists()

    trigger.write_text("diag@n43n", encoding="utf-8")
    real_pending = session_mod._pending_payload
    armed = {"on": True}

    def interleaved(path):
        payload = real_pending(path)
        if armed["on"] and path == trigger:
            armed["on"] = False
            trigger.unlink()  # the game consumed ours
            session_mod._claim_atomically(trigger, "capture@tst2")
        return payload

    monkeypatch.setattr(session_mod, "_pending_payload", interleaved)
    session_mod._release_trigger(cfg, player="n43n", port=7810)

    if armed["on"]:
        pytest.fail("the ownership read was never intercepted - the hook moved")
    assert trigger.is_file(), "the release withdrew another session's request"
    assert trigger.read_text(encoding="utf-8") == "capture@tst2"
    assert sorted(p.name for p in tmp_path.iterdir()) == [trigger.name]


def test_threads_claiming_one_slot_admit_one_and_leave_its_payload_whole(tmp_path):
    """Eight threads, one name, distinct payloads. The process-level test in
    test_addressing counts winners; this one also checks that the file holds
    the WINNER's bytes exactly and that no per-write staging name survives."""
    slot = tmp_path / "biomancy-trigger.txt"
    start = threading.Barrier(8)
    outcomes: dict[int, str] = {}

    def claim(index):
        start.wait(GUARD)
        try:
            session_mod._claim_atomically(slot, f"diag@player{index}")
        except session_mod.SlotBusy:
            outcomes[index] = "busy"
        else:
            outcomes[index] = "won"

    threads = [threading.Thread(target=claim, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(GUARD)

    winners = [i for i, kind in outcomes.items() if kind == "won"]
    assert len(outcomes) == 8
    assert len(winners) == 1, outcomes
    assert slot.read_text(encoding="utf-8") == f"diag@player{winners[0]}"
    assert sorted(p.name for p in tmp_path.iterdir()) == [slot.name]

    # POSITIVE CONTROL: once freed, the slot is claimable again.
    slot.unlink()
    session_mod._claim_atomically(slot, "diag@n43n")
    assert slot.read_text(encoding="utf-8") == "diag@n43n"
