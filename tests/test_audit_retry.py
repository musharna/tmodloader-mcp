"""Retry and idempotency audit: the same operation twice, a resume after a
failure partway through, and a retry loop that runs out.

Every test here drives the real module against real files in a tmp_path, or
a process table a kill can actually change. The seams that are faked are the
two this harness cannot reach from Linux - `powershell.exe`'s process query
and `taskkill` - and the compiler, whose output is a string the code reads.
Nothing here starts a game, a server or the MCP stdio transport.

THE THREE STRICT XFAILS ARE BUGS, not wishes. Each was run against the code
as it stands and fails for the reason its `reason=` states, which the
`raises=` pins so that an unrelated breakage cannot satisfy it. When one of
them is fixed, strict mode turns its XPASS into a failure, and the marker
comes off in the fix's commit.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from tmodloader_mcp import api, saves
from tmodloader_mcp import build as build_mod
from tmodloader_mcp import config as config_mod
from tmodloader_mcp import logs as logs_mod
from tmodloader_mcp import server as server_mod
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.session import Session
from tmodloader_mcp.triggers import artifacts_for

WORLD = "AuditWorld"

#: The settle these tests hand `stop`. Short because nothing here waits on
#: Windows, and passed explicitly because `stop`'s default is bound at
#: definition time - patching the module constant moves nothing.
SETTLE = 0.05


def _idle(_cfg) -> set[int]:
    return set()


def _config(root: Path, *, world: str | None = rf"C:\Worlds\{WORLD}.wld"):
    save = root / "tModLoader"
    (save / "Worlds").mkdir(parents=True, exist_ok=True)
    (save / "Players").mkdir(parents=True, exist_ok=True)
    return config_mod.Config(
        tml_dir=root / "game",
        save_dir=save,
        mod_source=root / "src",
        mod_source_win=r"C:\src",
        mod_name="Audit",
        world_win=world,
        taskkill=Path("/fake/taskkill"),
        tasklist=Path("/fake/tasklist"),
        powershell=Path("/fake/powershell"),
    )


def _populate(cfg: config_mod.Config, *, world: bytes, extra: bytes | None = None):
    (cfg.save_dir / "Worlds" / f"{WORLD}.wld").write_bytes(world)
    (cfg.save_dir / "Worlds" / f"{WORLD}.twld").write_bytes(b"tmod-" + world)
    (cfg.save_dir / "Players" / "n43n.plr").write_bytes(b"player-" + world)
    if extra is not None:
        (cfg.save_dir / "Players" / "late.plr").write_bytes(extra)


def _live_world(cfg: config_mod.Config) -> bytes:
    return (cfg.save_dir / "Worlds" / f"{WORLD}.wld").read_bytes()


def _held(cfg: config_mod.Config, label: str, name: str) -> bytes:
    return (saves.snapshot_root(cfg) / label / name).read_bytes()


class FakeWindows:
    """A process table a taskkill really changes, so a kill is checked against
    what is left rather than believed. `unkillable` is a kill that is issued,
    returns, and leaves the process running."""

    def __init__(self, live: set[int], *, unkillable: set[int] = frozenset()):
        self.live = set(live)
        self.unkillable = set(unkillable)
        self.aimed: list[int] = []

    def run(self, cmd, **_kwargs):
        if "/PID" in cmd:
            pid = int(cmd[cmd.index("/PID") + 1])
            self.aimed.append(pid)
            if pid not in self.unkillable:
                self.live.discard(pid)

        class Done:
            returncode = 0

        return Done()

    def install(self, monkeypatch) -> None:
        monkeypatch.setattr(
            session_mod, "_pid_table", lambda _cfg: {pid: "" for pid in self.live}
        )
        monkeypatch.setattr(session_mod.subprocess, "run", self.run)


# ---- saves: a take killed partway, then taken again -------------------------


def test_a_take_killed_partway_is_cleaned_up_by_the_next_take(tmp_path):
    """A SIGKILL inside `take` leaves its scaffolding: a `.partial` staging
    directory holding a TORN copy, and - if it died between the two renames -
    a `.replaced` aside directory. Neither may surface as a snapshot, and the
    next `take` of that label must come out whole, holding the live bytes and
    not the torn ones."""
    cfg = _config(tmp_path)
    _populate(cfg, world=b"world-v1")
    first = saves.take(cfg, "pre", pids=_idle)

    root = saves.snapshot_root(cfg)
    # What a kill mid-copy leaves: a staging copy holding half a world and no
    # manifest, plus the aside copy of the previous snapshot.
    torn = root / ".pre.partial" / "Worlds"
    torn.mkdir(parents=True)
    (torn / f"{WORLD}.wld").write_bytes(b"wor")
    (root / ".pre.replaced").mkdir()
    (root / ".pre.replaced" / "junk").write_bytes(b"x")

    # Neither leftover is a snapshot: the listing still holds exactly one.
    assert [s.label for s in saves.listing(cfg)] == ["pre"]

    _populate(cfg, world=b"world-v2")
    second = saves.take(cfg, "pre", pids=_idle)

    assert (
        second.files
        == first.files
        == (
            f"Worlds/{WORLD}.wld",
            f"Worlds/{WORLD}.twld",
            "Players/n43n.plr",
        )
    )
    assert _held(cfg, "pre", f"Worlds/{WORLD}.wld") == b"world-v2"
    assert second.size == len(b"world-v2") + len(b"tmod-world-v2") + len(
        b"player-world-v2"
    )
    assert sorted(p.name for p in root.iterdir()) == ["pre"], (
        "the retake left the dead take's scaffolding behind"
    )


def test_taking_the_same_label_twice_is_idempotent_on_disk(tmp_path):
    """Run twice with nothing changed in between, `take` must land on the
    same bytes and manifest file list - not a second copy beside the first,
    and not a manifest that grew a duplicate entry."""
    cfg = _config(tmp_path)
    _populate(cfg, world=b"same")

    once = saves.take(cfg, "twice", pids=_idle)
    again = saves.take(cfg, "twice", pids=_idle)

    assert (
        again.files
        == once.files
        == (
            f"Worlds/{WORLD}.wld",
            f"Worlds/{WORLD}.twld",
            "Players/n43n.plr",
        )
    )
    assert (
        again.size
        == once.size
        == len(b"same") + len(b"tmod-same") + len(b"player-same")
    )
    manifest = json.loads(
        (saves.snapshot_root(cfg) / "twice" / saves.MANIFEST).read_text()
    )
    assert manifest["files"] == list(once.files)
    assert again.taken >= once.taken
    # POSITIVE CONTROL: a change between the two takes IS picked up, so the
    # second take really copied rather than keeping the first.
    _populate(cfg, world=b"changed")
    third = saves.take(cfg, "twice", pids=_idle)
    assert _held(cfg, "twice", f"Worlds/{WORLD}.wld") == b"changed"
    assert third.size == len(b"changed") + len(b"tmod-changed") + len(b"player-changed")


# ---- saves: a restore that fails late, then is retried ----------------------


def test_a_restore_whose_final_record_fails_is_retried_without_losing_the_undo(
    tmp_path, monkeypatch
):
    """The LAST step of a restore is writing "restored". If that write fails
    the files are all back but the record still says "mixed" - and the retry
    then has to keep the undo it took, not re-take it from the restored save,
    which would leave no copy of what was there before the first attempt."""
    cfg = _config(tmp_path)
    _populate(cfg, world=b"world-SNAP")
    saves.take(cfg, "snap", pids=_idle)
    _populate(cfg, world=b"world-ORIGINAL")

    real_write = Path.write_text
    failed = {"n": 0}

    def full_disk_on_the_restored_record(self, data, *args, **kwargs):
        if (
            self.name == f".{saves.RESTORE_STATE}.partial"
            and '"state": "restored"' in data
            and failed["n"] == 0
        ):
            failed["n"] += 1
            raise OSError(28, "No space left on device")
        return real_write(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", full_disk_on_the_restored_record)
    with pytest.raises(saves.SaveError, match="could not record the restore of 'snap'"):
        saves.restore(cfg, "snap", pids=_idle)
    monkeypatch.undo()

    assert failed["n"] == 1, "the injected failure never fired"
    assert _live_world(cfg) == b"world-SNAP"
    assert saves.restore_state(cfg) == {
        "state": "mixed",
        "from": "snap",
        "undo": saves.BEFORE_RESTORE,
    }

    put = saves.restore(cfg, "snap", pids=_idle)

    assert put.undo == saves.BEFORE_RESTORE
    assert put.undo_kept == "mixed"
    assert put.removed == ()
    assert _held(cfg, saves.BEFORE_RESTORE, f"Worlds/{WORLD}.wld") == (
        b"world-ORIGINAL"
    ), "the retry re-took the undo from the already-restored save"
    assert saves.restore_state(cfg) == {
        "state": "restored",
        "from": "snap",
        "undo": saves.BEFORE_RESTORE,
    }
    # POSITIVE CONTROL: the undo that survived really puts the original back.
    saves.restore(cfg, saves.BEFORE_RESTORE, pids=_idle)
    assert _live_world(cfg) == b"world-ORIGINAL"


def test_a_restore_that_fails_removing_a_file_is_retried_to_a_clean_state(
    tmp_path, monkeypatch
):
    """The removal phase runs after every copy, so a lock on one extra file
    fails a restore with the snapshot's files ALL back and one stranger left
    beside them. The retry must finish the job - remove it, keep the undo
    that holds it - rather than snapshot the stranger as the new original."""
    cfg = _config(tmp_path)
    _populate(cfg, world=b"world-SNAP")
    saves.take(cfg, "snap", pids=_idle)
    _populate(cfg, world=b"world-ORIGINAL", extra=b"LATE-CHARACTER")

    late = cfg.save_dir / "Players" / "late.plr"
    real_unlink = Path.unlink
    locked = {"n": 0}

    def locked_once(self, *args, **kwargs):
        if self == late and locked["n"] == 0:
            locked["n"] += 1
            raise PermissionError(13, "Permission denied (simulated /mnt/c lock)")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked_once)
    with pytest.raises(saves.SaveError, match="could not remove Players/late.plr"):
        saves.restore(cfg, "snap", pids=_idle)
    monkeypatch.undo()

    assert locked["n"] == 1, "the injected failure never fired"
    assert late.read_bytes() == b"LATE-CHARACTER"
    assert saves.restore_state(cfg)["state"] == "mixed"

    put = saves.restore(cfg, "snap", pids=_idle)

    assert put.removed == ("Players/late.plr",)
    assert put.undo == saves.BEFORE_RESTORE
    assert put.undo_kept == "mixed"
    assert not late.exists()
    assert _live_world(cfg) == b"world-SNAP"
    assert _held(cfg, saves.BEFORE_RESTORE, "Players/late.plr") == b"LATE-CHARACTER"
    assert _held(cfg, saves.BEFORE_RESTORE, f"Worlds/{WORLD}.wld") == (
        b"world-ORIGINAL"
    )


def test_putting_the_undo_back_twice_is_idempotent(tmp_path):
    """`restore(auto-before-restore)` takes no undo of its own, so running it
    a second time must be a no-op on disk that still succeeds: the save is
    already exactly the undo, so nothing on disk is unheld."""
    cfg = _config(tmp_path)
    _populate(cfg, world=b"world-SNAP")
    saves.take(cfg, "snap", pids=_idle)
    _populate(cfg, world=b"world-ORIGINAL")
    saves.restore(cfg, "snap", pids=_idle)

    first = saves.restore(cfg, saves.BEFORE_RESTORE, pids=_idle)
    second = saves.restore(cfg, saves.BEFORE_RESTORE, pids=_idle)

    for put in (first, second):
        assert put.label == saves.BEFORE_RESTORE
        assert put.undo is None
        assert put.removed == ()
        assert put.files == (
            f"Worlds/{WORLD}.wld",
            f"Worlds/{WORLD}.twld",
            "Players/n43n.plr",
        )
    assert _live_world(cfg) == b"world-ORIGINAL"
    assert saves.restore_state(cfg) == {
        "state": "restored",
        "from": saves.BEFORE_RESTORE,
        "undo": saves.BEFORE_RESTORE,
    }
    # POSITIVE CONTROL: a restore of the snapshot after that keeps the undo
    # ("unchanged": the save is byte for byte what was last put back).
    again = saves.restore(cfg, "snap", pids=_idle)
    assert again.undo == saves.BEFORE_RESTORE
    assert again.undo_kept == "unchanged"
    assert _held(cfg, saves.BEFORE_RESTORE, f"Worlds/{WORLD}.wld") == (
        b"world-ORIGINAL"
    )


# ---- api: the index cache across a failed build -----------------------------


class _DllCfg:
    def __init__(self, root: Path):
        self.tml_dll = root / "tModLoader.dll"


def test_the_api_index_retries_after_a_failure_and_then_is_served_from_cache(
    tmp_path, monkeypatch
):
    """A failed indexing run must leave nothing a later call would trust; the
    retry builds the index; and every call after that is served from disk
    without running the indexer again. A stale staging file from a DIFFERENT,
    killed process is not mistaken for the index either."""
    install = tmp_path / "install"
    install.mkdir()
    (install / "tModLoader.dll").write_bytes(b"not really a dll")
    cfg = _DllCfg(install)

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(api, "_dotnet", lambda: "/fake/dotnet")

    cached = api.index_path_for(cfg)
    cached.parent.mkdir(parents=True)
    dead = cached.with_name(f"{cached.name}.{os.getpid() + 1}.partial")
    dead.write_text("Terraria.Main\ttype\tclass\nTerraria.Ma")

    runs: list[str] = []
    outcomes = iter(["fail", "ok"])

    def indexer(command, *, timeout, what):
        runs.append(what)
        if what != "indexing the API":
            return
        if next(outcomes) == "fail":
            Path(command[-1]).write_text("Terraria.Main\ttype\tcl")
            raise api.ApiError("indexing the API failed (137):\nKilled")
        Path(command[-1]).write_text("Terraria.Main.raining\tfield\tSystem.Boolean\n")

    monkeypatch.setattr(api, "_run", indexer)

    with pytest.raises(api.ApiError, match=r"failed \(137\)"):
        api.ensure_index(cfg)
    assert not cached.exists(), "a failed run left something at the cached path"
    assert sorted(p.name for p in cached.parent.iterdir()) == [dead.name], (
        "the failed run's own staging file leaked"
    )

    index_runs_before = runs.count("indexing the API")
    assert api.ensure_index(cfg) == cached
    assert cached.read_text() == "Terraria.Main.raining\tfield\tSystem.Boolean\n"
    assert runs.count("indexing the API") == index_runs_before + 1

    # Idempotent from here: served from disk, the indexer not run again.
    runs_after_success = len(runs)
    assert api.ensure_index(cfg) == cached
    assert api.ensure_index(cfg) == cached
    assert len(runs) == runs_after_success
    assert [m.path for m in api.parse(cached.read_text())] == ["Terraria.Main.raining"]


# ---- logs: resuming a read and a watch --------------------------------------


def _log(tmp_path: Path, text: str) -> Path:
    logs_mod.directory(tmp_path).mkdir(parents=True, exist_ok=True)
    path = logs_mod.directory(tmp_path) / "client.log"
    path.write_text(text, encoding="utf-8")
    return path


def test_resuming_a_capped_read_covers_the_log_exactly_once(tmp_path):
    """`limit` is only safe because `next_offset` resumes exactly where the
    capped read stopped. Chained to the end, the chunks must add up to the
    file with nothing doubled and nothing dropped - and asking again from the
    same offset must answer the same thing, which is what makes a retry of a
    call whose answer was lost safe."""
    body = "".join(f"line {n:03d} " + "x" * (n % 7) + "\n" for n in range(60))
    _log(tmp_path, body)

    seen: list[str] = []
    offset = 0
    fingerprint = None
    for _ in range(200):
        got = logs_mod.read_since(
            tmp_path, "client.log", offset=offset, fingerprint=fingerprint, limit=37
        )
        again = logs_mod.read_since(
            tmp_path, "client.log", offset=offset, fingerprint=fingerprint, limit=37
        )
        assert again == got, "the same read asked twice answered differently"
        assert not got.restarted
        seen.append(got.text)
        offset, fingerprint = got.next_offset, got.fingerprint
        if not got.truncated:
            break

    assert "".join(seen) == body
    assert offset == len(body.encode("utf-8"))
    # POSITIVE CONTROL: the resume point is live - an append after the end is
    # returned whole, and only it.
    with (logs_mod.directory(tmp_path) / "client.log").open("a") as handle:
        handle.write("appended\n")
    tail = logs_mod.read_since(
        tmp_path, "client.log", offset=offset, fingerprint=fingerprint
    )
    assert tail.text == "appended\n"
    assert tail.next_offset == offset + len("appended\n")


def test_a_watch_that_timed_out_on_a_half_written_line_resumes_onto_it_whole(
    tmp_path,
):
    """A watch that times out while the matching line is half written must
    hand back a resume point BEFORE the fragment - so the retry, once the
    newline lands, matches the whole line instead of starting after it."""
    log = _log(tmp_path, "boot\nMod Audit load")

    first = logs_mod.watch_for(
        tmp_path, "client.log", contains="Mod Audit loaded", timeout=0.0
    )
    assert not first.matched
    assert first.next_offset == len(b"boot\n")
    assert first.polls == 1

    with log.open("a", encoding="utf-8") as handle:
        handle.write("ed\nafter\n")

    retry = logs_mod.watch_for(
        tmp_path,
        "client.log",
        contains="Mod Audit loaded",
        offset=first.next_offset,
        fingerprint=first.fingerprint,
        timeout=0.0,
    )
    assert retry.matched
    assert retry.lines == ["Mod Audit loaded"]
    assert retry.restarted is False
    assert retry.next_offset == len(b"boot\nMod Audit loaded\n")


# ---- server: stop retried after a survivor ----------------------------------


def test_a_stop_that_left_a_survivor_is_retried_to_completion(tmp_path, monkeypatch):
    """`stop` keeps the session when a pid survives, so calling it again
    retries exactly the survivor. The second call must report that pid, and
    a third must be a clean no-op - not a second kill of anything."""
    cfg = _config(tmp_path)
    monkeypatch.setattr(server_mod, "_cfg", lambda: cfg)
    windows = FakeWindows({4808, 5150, 31337}, unkillable={5150})
    windows.install(monkeypatch)
    monkeypatch.setattr(
        server_mod,
        "_session",
        Session(
            cfg=cfg,
            mode="server_client",
            port=7810,
            player="n43n",
            started={4808, 5150},
        ),
    )

    with pytest.raises(ToolError, match=r"\[5150\] is still running"):
        server_mod.stop(settle=SETTLE)
    assert server_mod._session is not None, "a survivor's session was released"
    assert server_mod._session.started == {5150}
    assert windows.live == {5150, 31337}

    windows.unkillable.clear()
    second = server_mod.stop(settle=SETTLE)
    assert second == {"killed_pids": [5150], "note": None}
    assert server_mod._session is None

    aimed = list(windows.aimed)
    third = server_mod.stop(settle=SETTLE)
    assert third == {"killed_pids": [], "note": "no session was running"}
    assert windows.aimed == aimed, "a stop with nothing to stop issued a kill"
    assert windows.live == {31337}, "a game this session never started was killed"


# ---- server: restart retried after its own build failure --------------------


def _ok_build() -> build_mod.BuildResult:
    return build_mod.interpret("Compilation finished with 0 errors and 0 warnings\n")


def _failed_build() -> build_mod.BuildResult:
    return build_mod.interpret(
        "Foo.cs(3,1): error CS1002: ; expected\n"
        "Compilation finished with 1 errors and 0 warnings\n"
    )


def test_restart_can_be_retried_after_its_own_build_failed(tmp_path, monkeypatch):
    """The loop `restart` exists for is edit, restart, read the compile error,
    edit, restart. The first restart stops the game and then fails the build
    - correctly refusing to relaunch the old .tmod - but it has already set
    `_session = None`, and with it the mode, port, player and world it says it
    reuses. The second restart is refused, and the fallback it names,
    `launch`, takes the configured defaults: the different world the
    docstring warns a relaunch must not quietly load."""
    cfg = _config(tmp_path, world=r"C:\Worlds\Configured.wld")
    monkeypatch.setattr(server_mod, "_cfg", lambda: cfg)
    tested = r"C:\Worlds\UnderTest.wld"
    monkeypatch.setattr(
        server_mod,
        "_session",
        Session(
            cfg=cfg,
            mode="server_client",
            port=7811,
            player="tst9",
            world=tested,
            started={4808},
        ),
    )
    monkeypatch.setattr(server_mod, "_last_world", tested)

    stopped: list[set[int]] = []

    def fake_stop(_cfg, session, **_kwargs):
        stopped.append(set(session.started))
        return sorted(session.started)

    monkeypatch.setattr(server_mod.session_mod, "stop", fake_stop)
    builds = iter([_failed_build(), _ok_build()])
    monkeypatch.setattr(
        server_mod.build_mod_impl, "build", lambda _cfg, *, timeout: next(builds)
    )
    launched: list[tuple] = []

    def fake_launch(cfg_, mode, *, port, player, world, timeout):
        launched.append((mode, port, player, world))
        return Session(
            cfg=cfg_, mode=mode, port=port, player=player, world=world, started={9001}
        )

    monkeypatch.setattr(server_mod.session_mod, "launch", fake_launch)

    with pytest.raises(ToolError, match="build failed, so nothing was relaunched"):
        server_mod.restart()
    assert stopped == [{4808}]
    assert launched == [], "a mod that did not compile was relaunched"

    # The code is fixed; restart again. This is the call that is refused.
    out = server_mod.restart()

    assert launched == [("server_client", 7811, "tst9", tested)]
    assert out["world"] == tested
    assert out["built"] is True
    assert out["started_pids"] == [9001]


def _restartable(tmp_path, monkeypatch, *, launches):
    """A session on `UnderTest.wld`, a build that works, and a `launch` that
    takes its outcomes from `launches`: an exception to raise, or None to come
    up. Returns the stops and launches seen."""
    cfg = _config(tmp_path, world=r"C:\Worlds\Configured.wld")
    tested = r"C:\Worlds\UnderTest.wld"
    monkeypatch.setattr(server_mod, "_cfg", lambda: cfg)
    monkeypatch.setattr(server_mod, "_last_world", tested)
    monkeypatch.setattr(
        server_mod,
        "_session",
        Session(
            cfg=cfg,
            mode="server_client",
            port=7811,
            player="tst9",
            world=tested,
            started={4808},
        ),
    )
    stopped: list[list[int]] = []
    launched: list[tuple] = []
    outcomes = iter(launches)

    def fake_stop(_cfg, session, **_kwargs):
        stopped.append(sorted(session.started))
        return sorted(session.started)

    def fake_launch(cfg_, mode, *, port, player, world, timeout):
        launched.append((mode, port, player, world))
        failure = next(outcomes)
        if failure is not None:
            raise failure
        return Session(
            cfg=cfg_, mode=mode, port=port, player=player, world=world, started={9001}
        )

    monkeypatch.setattr(server_mod.session_mod, "stop", fake_stop)
    monkeypatch.setattr(server_mod.session_mod, "launch", fake_launch)
    monkeypatch.setattr(
        server_mod.build_mod_impl, "build", lambda _cfg, *, timeout: _ok_build()
    )
    return stopped, launched


def test_restart_can_be_retried_after_its_own_relaunch_failed(tmp_path, monkeypatch):
    """The other way to fail after the stop: the build is fine and the game
    never becomes ready. The retry relaunches the same session, and stops
    nothing, because nothing of this session's is running."""
    stopped, launched = _restartable(
        tmp_path,
        monkeypatch,
        launches=[session_mod.SessionError("no live heartbeat within 1s"), None],
    )
    tested = ("server_client", 7811, "tst9", r"C:\Worlds\UnderTest.wld")

    with pytest.raises(ToolError, match="no live heartbeat within 1s"):
        server_mod.restart()
    assert server_mod.status()["running"] is False

    out = server_mod.restart()

    assert launched == [tested, tested]
    assert stopped == [[4808]]
    assert out["killed_pids"] == []
    assert server_mod.status()["started_pids"] == [9001]


@pytest.mark.parametrize("relaunch_first", [False, True])
def test_a_stop_ends_what_a_failed_restart_left_to_retry(
    tmp_path, monkeypatch, relaunch_first
):
    """`stop` means finished. After it, `restart` must not bring back the
    session an earlier restart was interrupted on - least of all when another
    world was launched and stopped in between."""
    _, launched = _restartable(
        tmp_path,
        monkeypatch,
        launches=[session_mod.SessionError("no live heartbeat within 1s"), None, None],
    )
    with pytest.raises(ToolError, match="no live heartbeat"):
        server_mod.restart()

    other = r"C:\Worlds\Other.wld"
    if relaunch_first:
        # Positive control: with a session up, restart reuses THAT one's
        # settings and not the ones the failed restart kept.
        server_mod.launch(world=other)
        assert server_mod.restart()["world"] == other
    server_mod.stop()
    before = list(launched)

    with pytest.raises(ToolError, match="no session to restart"):
        server_mod.restart()
    assert launched == before


def test_a_launch_that_failed_ends_what_a_failed_restart_left_to_retry(
    tmp_path, monkeypatch
):
    """`launch` is a new choice of settings, even when it does not come up.
    After it, `restart` must not go back to the world the caller had moved on
    from: with nothing running and nothing kept, it refuses."""
    down = session_mod.SessionError("no live heartbeat within 1s")
    # The last outcome is a launch that works: nothing but the refusal may stop it.
    _, launched = _restartable(
        tmp_path, monkeypatch, launches=[down, None, down, down, None]
    )
    tested, other = r"C:\Worlds\UnderTest.wld", r"C:\Worlds\Other.wld"

    # Positive control: with no `launch` in between, the retry comes up on the
    # settings the failed restart kept.
    with pytest.raises(ToolError, match="no live heartbeat"):
        server_mod.restart()
    assert server_mod.restart()["world"] == tested

    with pytest.raises(ToolError, match="no live heartbeat"):
        server_mod.restart()
    with pytest.raises(ToolError, match="no live heartbeat"):
        server_mod.launch(world=other)
    before = list(launched)
    assert before[-1][-1] == other

    with pytest.raises(ToolError, match="no session to restart"):
        server_mod.restart()
    assert launched == before


# ---- session.join: a retry after a join that failed -------------------------


def _joinable(monkeypatch, tmp_path, *, spawns, unkillable=frozenset()):
    """A running session (server 4808, client 5150) and a Windows where
    starting a client puts `spawns` in the process table."""
    cfg = _config(tmp_path)
    windows = FakeWindows({4808, 5150}, unkillable=set(unkillable))
    windows.install(monkeypatch)
    session = Session(
        cfg=cfg,
        mode="server_client",
        port=7810,
        player="n43n",
        world=rf"C:\Worlds\{WORLD}.wld",
        started={4808, 5150},
    )
    spawned: list[list[str]] = []

    def fake_popen(cmd, **_kwargs):
        spawned.append(list(cmd))
        windows.live |= set(spawns)

    monkeypatch.setattr(session_mod.subprocess, "Popen", fake_popen)
    # The join's readiness poll sleeps 2s per round; the bound is its
    # timeout on time.monotonic, which this does not touch.
    monkeypatch.setattr(session_mod.time, "sleep", lambda _s: None)
    real_stop = session_mod.stop
    monkeypatch.setattr(
        session_mod,
        "stop",
        lambda cfg_, sess, settle=SETTLE: real_stop(cfg_, sess, settle=settle),
    )
    return cfg, session, windows, spawned


def _tokened_heartbeat(cfg, player: str) -> Path:
    return cfg.artifact(artifacts_for(cfg.mod_name, player).heartbeat, server=False)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "a failed join whose cleanup cannot kill the client it spawned never "
        "adds that pid to session.started, so stop() leaves it running"
    ),
)
def test_a_client_a_failed_join_could_not_kill_stays_owned_by_the_session(
    tmp_path, monkeypatch
):
    """`join`'s docstring: "THE PIDS GO INTO `session.started`, which is the
    whole of teardown ... a client this harness spawned and did not record is
    a game left running that nothing owns." Its failure path kills what it
    started through a THROWAWAY session; when that kill does not take, the
    survivor is named in a note and then dropped. The real session never
    learns the pid, so the server's `stop` reports a clean teardown over a
    running client, and the next `launch` refuses over it."""
    cfg, session, windows, _ = _joinable(
        monkeypatch, tmp_path, spawns={6100}, unkillable={6100}
    )

    with pytest.raises(session_mod.SessionError, match="world-ready heartbeat") as e:
        session_mod.join(cfg, session, "tst2", timeout=0.2)
    assert "[6100] is still running" in "\n".join(e.value.__notes__)
    assert windows.aimed == [6100]
    assert session.joined == []

    assert 6100 in session.started, (
        "the stranded client is owned by nobody: stop() cannot reach it"
    )

    # And so teardown takes it down with the rest once it can be killed.
    windows.unkillable.clear()
    killed = session_mod.stop(cfg, session, settle=SETTLE)
    assert killed == [4808, 5150, 6100]
    assert windows.live == set()


def test_a_failed_join_whose_client_died_leaves_the_session_as_it_was(
    tmp_path, monkeypatch
):
    """POSITIVE CONTROL for the test above: when the failed join's cleanup
    DOES kill its client, nothing is left to own, the session's own pids are
    untouched, and a retry of the same join can then succeed."""
    cfg, session, windows, spawned = _joinable(monkeypatch, tmp_path, spawns={6100})

    with pytest.raises(session_mod.SessionError, match="world-ready heartbeat") as e:
        session_mod.join(cfg, session, "tst2", timeout=0.2)
    assert getattr(e.value, "__notes__", []) == []
    assert windows.aimed == [6100]
    assert windows.live == {4808, 5150}
    assert session.started == {4808, 5150}
    assert session.joined == []

    # The retry: this time the client loads a character into the world.
    def popen_and_load(cmd, **_kwargs):
        spawned.append(list(cmd))
        windows.live.add(6200)
        _tokened_heartbeat(cfg, "tst2").write_text("world-ready: True\n")

    monkeypatch.setattr(session_mod.subprocess, "Popen", popen_and_load)
    session_mod.join(cfg, session, "tst2", timeout=5.0)

    assert session.joined == ["tst2"]
    assert session.started == {4808, 5150, 6200}
    assert len(spawned) == 2
    assert spawned[0] == spawned[1] == session_mod._client_join_cmd(cfg, 7810, "tst2")


def test_a_rejoin_does_not_return_on_the_previous_clients_heartbeat(
    tmp_path, monkeypatch
):
    """Join `tst2`, stop, launch, join `tst2` again: the same operation twice.
    The first `tst2` client's tokened heartbeat is still on disk - world-ready,
    and fresh for HEARTBEAT_MAX_AGE (45s) after the kill. `launch` clears its
    OWN player's leftovers for exactly this reason (`_clear_stale_artifacts`);
    `join` clears nothing, and `_client_is_ready` reads that file - so the
    re-join returns "ready" before its new client has loaded at all, and every
    request addressed to `tst2` then goes to a client that is not there."""
    cfg, session, windows, _ = _joinable(monkeypatch, tmp_path, spawns={6100})

    # Left by the previous session's tst2, killed a few seconds ago by stop().
    leftover = _tokened_heartbeat(cfg, "tst2")
    leftover.write_text("dedServ: False\nworld-ready: True\n")
    stamp = time.time() - 5.0
    os.utime(leftover, (stamp, stamp))

    # The new tst2 client starts and never loads: it writes no heartbeat.
    try:
        session_mod.join(cfg, session, "tst2", timeout=0.2)
        outcome = "returned ready"
    except session_mod.SessionError:
        outcome = "refused"

    assert outcome == "refused", (
        "join returned ready on the heartbeat a DEAD tst2 client left behind"
    )
    assert session.joined == []
    assert windows.live == {4808, 5150}

    # POSITIVE CONTROL: a client that does load is still accepted.
    def popen_and_load(cmd, **_kwargs):
        windows.live.add(6200)
        _tokened_heartbeat(cfg, "tst2").write_text("world-ready: True\n")

    monkeypatch.setattr(session_mod.subprocess, "Popen", popen_and_load)
    session_mod.join(cfg, session, "tst2", timeout=5.0)
    assert session.joined == ["tst2"]
    assert session.started == {4808, 5150, 6200}
