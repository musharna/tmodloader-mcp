"""Resource leaks: processes, file handles and temp files left behind.

An audit, test-only: no source module is changed here. A test that found a
real leak is kept as a STRICT xfail naming the bug, so it starts failing the
build (XPASS) the day the leak is fixed and can be promoted to a plain test.

HOW EACH CLASS IS MADE TO SHOW ITSELF, without a game, a server or a mock of
the thing that leaks:

- A dropped process handle: real `subprocess.Popen` on a real shell script,
  with warnings recorded. CPython's `Popen.__del__` warns "subprocess N is
  still running" when the last reference to a live child goes, which is
  exactly the moment the handle is lost.
- A temp file left on an error path: a REAL write failure, from the kernel.
  A child interpreter sets `RLIMIT_FSIZE` to 0 with SIGXFSZ ignored, so any
  write of a byte fails with EFBIG after `open` has already created the file -
  the same shape as a disk filling mid-write. A child, because the limit is
  per process and pytest's own capture writes to files.
- A file descriptor left open: `/proc/self/fd` counted before and after, and
  ResourceWarning recorded, on the success path AND the error path.

Every test carries its positive control: the same call succeeding, and the
resource it took being given back on that path too.
"""

from __future__ import annotations

import errno
import gc
import json
import os
import signal
import subprocess
import sys
import textwrap
import time
import types
import warnings
import zipfile
from pathlib import Path

import pytest

from tmodloader_mcp import api, build, inventory, logs
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.session import Session
from tmodloader_mcp.triggers import artifacts_for

pytestmark = pytest.mark.skipif(
    not Path("/proc/self/fd").is_dir() or not hasattr(signal, "SIGXFSZ"),
    reason="needs Linux /proc and RLIMIT_FSIZE to observe the leak directly",
)

#: The message `Popen.__del__` emits for a child it still believes is running.
_STILL_RUNNING = "subprocess {pid} is still running"


# ---- helpers ----------------------------------------------------------------


#: Prepended to every child script: `no_bytes()` makes every file write in the
#: child fail with EFBIG for its duration, and only for its duration.
_CHILD_PRELUDE = textwrap.dedent(
    """
    import json, resource, signal, sys
    from pathlib import Path

    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    _SOFT, _HARD = resource.getrlimit(resource.RLIMIT_FSIZE)


    class no_bytes:
        def __enter__(self):
            resource.setrlimit(resource.RLIMIT_FSIZE, (0, _HARD))

        def __exit__(self, *exc):
            resource.setrlimit(resource.RLIMIT_FSIZE, (_SOFT, _HARD))


    def names(directory):
        return sorted(p.name for p in Path(directory).iterdir())
    """
)


def _in_child(body: str, *args: object) -> dict:
    """Run `body` in a fresh interpreter and return the JSON it prints last."""
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD_PRELUDE + textwrap.dedent(body), *map(str, args)],
        capture_output=True,
        text=True,
        # A guard against a wedged child, not a measurement: every body here
        # finishes in well under a second.
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _open_fds() -> set[str]:
    return set(os.listdir("/proc/self/fd"))


def _process_state(pid: int) -> str | None:
    """The kernel's state letter for `pid` ("S", "Z", ...), or None if gone."""
    try:
        status = Path(f"/proc/{pid}/status").read_text()
    except FileNotFoundError:
        return None
    for line in status.splitlines():
        if line.startswith("State:"):
            return line.split()[1]
    return None


def _wait_for_lines(path: Path, count: int, *, within: float = 30.0) -> list[int]:
    """The pids a stand-in game wrote to `path`, once `count` have arrived."""
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if path.is_file():
            found = [int(x) for x in path.read_text().split()]
            if len(found) >= count:
                return found
        time.sleep(0.01)
    raise AssertionError(f"{path} never held {count} pid(s)")


def _kill_and_reap(pid_log: Path) -> None:
    """End every stand-in that wrote its pid, whatever the test got to."""
    pids = [int(x) for x in pid_log.read_text().split()] if pid_log.is_file() else []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            continue
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass


def _stand_in_game(tmp_path: Path) -> tuple[Path, Path]:
    """An executable that records its pid and then stays up like a game."""
    pid_log = tmp_path / "spawned.pids"
    script = tmp_path / "dotnet"
    script.write_text(f'#!/bin/sh\necho $$ >> "{pid_log}"\nexec sleep 60\n')
    script.chmod(0o755)
    return script, pid_log


class _Cfg:
    """The Config fields `launch` and `join` read, rooted in a real directory."""

    def __init__(self, root: Path, dotnet: Path):
        self.dotnet = dotnet
        self.tml_dir = root
        self.save_dir = root
        self.world_win = r"C:\fake\World.wld"
        self.mod_name = "Biomancy"
        self.artifacts = artifacts_for(self.mod_name)

    def artifact(self, name: str, *, server: bool) -> Path:
        return self.tml_dir / (f"server-{name}" if server else name)


def _still_running_warnings(caught) -> list[str]:
    return sorted(
        str(w.message)
        for w in caught
        if issubclass(w.category, ResourceWarning) and "still running" in str(w.message)
    )


# ---- dropped process handles -------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "session.launch discards both live Popen handles: CPython warns "
        "'subprocess N is still running' per spawn, and an exited child stays "
        "a zombie until some later subprocess call reaps it"
    ),
)
def test_launch_keeps_a_handle_on_every_process_it_starts(tmp_path, monkeypatch):
    dotnet, pid_log = _stand_in_game(tmp_path)
    cfg = _Cfg(tmp_path, dotnet)

    # The Windows process table is the one thing faked: empty before the
    # spawn (nothing running, so launch proceeds), one game after it.
    table: dict[int, str] = {}
    monkeypatch.setattr(session_mod, "_pid_table", lambda c: dict(table))
    monkeypatch.setattr(session_mod, "world_problem", lambda w: None)

    def ready(c, *, mode, player, timeout, port=None):
        # Readiness is "both stand-ins are really running", read off disk.
        _wait_for_lines(pid_log, 2)
        table[4808] = ""

    monkeypatch.setattr(session_mod, "_wait_ready", ready)

    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            sess = session_mod.launch(cfg, "server_client", port=7810)
            gc.collect()
        spawned = _wait_for_lines(pid_log, 2)

        # POSITIVE CONTROL: the launch really happened, through real processes.
        assert sess.started == {4808}
        assert len(spawned) == 2
        assert [_process_state(pid) in ("S", "R") for pid in spawned] == [True, True]

        # THE LEAK: nothing holds the children, so their handles died here.
        assert _still_running_warnings(caught) == []
    finally:
        _kill_and_reap(pid_log)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "session.join discards the live Popen handle of the client it "
        "starts, so CPython warns 'subprocess N is still running'"
    ),
)
def test_join_keeps_a_handle_on_the_client_it_starts(tmp_path, monkeypatch):
    dotnet, pid_log = _stand_in_game(tmp_path)
    cfg = _Cfg(tmp_path, dotnet)

    table: dict[int, str] = {4808: "", 5150: ""}
    monkeypatch.setattr(session_mod, "_pid_table", lambda c: dict(table))

    def ready(c, player):
        # Ready once the stand-in client is really running, read off disk.
        _wait_for_lines(pid_log, 1)
        table[6100] = ""
        return True

    monkeypatch.setattr(session_mod, "_client_is_ready", ready)
    sess = Session(
        cfg=cfg,
        mode="server_client",
        port=7810,
        player="n43n",
        world=r"C:\fake\World.wld",
        started={4808, 5150},
    )

    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            back = session_mod.join(cfg, sess, "tst2", timeout=30.0)
            gc.collect()
        spawned = _wait_for_lines(pid_log, 1)

        # POSITIVE CONTROL: a real client was started and recorded.
        assert back is sess
        assert sess.joined == ["tst2"]
        assert sess.started == {4808, 5150, 6100}
        assert _process_state(spawned[0]) in ("S", "R")

        assert _still_running_warnings(caught) == []
    finally:
        _kill_and_reap(pid_log)


def test_a_build_that_times_out_leaves_no_process_behind(tmp_path):
    """`build` on timeout: the child is killed AND reaped, not orphaned."""
    pid_file = tmp_path / "build.pid"
    exe = tmp_path / "tml" / "dotnet" / "dotnet.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text(
        "#!/bin/sh\n"
        f'echo $$ > "{pid_file}"\n'
        'if [ "$4" = slow ]; then exec sleep 60; fi\n'
        'echo "Compilation finished with 0 errors and 2 warnings"\n'
    )
    exe.chmod(0o755)

    def cfg(source: str):
        return types.SimpleNamespace(
            tml_dir=tmp_path / "tml", mod_source=tmp_path, mod_source_win=source
        )

    # POSITIVE CONTROL: a build that finishes is read and its child reaped.
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        done = build.build(cfg("fast"), timeout=60.0)
        gc.collect()
    assert (done.ok, done.errors, done.warnings, done.timed_out) == (True, 0, 2, False)
    assert _process_state(int(pid_file.read_text())) is None

    with warnings.catch_warnings(record=True) as caught_slow:
        warnings.simplefilter("always")
        slow = build.build(cfg("slow"), timeout=1.0)
        gc.collect()
    pid = int(pid_file.read_text())

    assert slow == build.BuildResult(
        ok=False,
        errors=0,
        warnings=0,
        game_was_open=False,
        output=(
            "the build did not finish within 1s, so nothing is known about "
            "whether the code compiles"
        ),
        timed_out=True,
    )
    # None, not "Z": killed and waited for, so not even a zombie remains.
    assert _process_state(pid) is None
    assert [w for w in [*caught, *caught_slow] if w.category is ResourceWarning] == []


def test_an_api_step_that_times_out_leaves_no_process_behind(tmp_path):
    pid_file = tmp_path / "step.pid"
    step = tmp_path / "step"
    step.write_text(f'#!/bin/sh\necho $$ > "{pid_file}"\nexec sleep 60\n')
    step.chmod(0o755)

    # POSITIVE CONTROL: a step that exits 0 returns quietly.
    assert (
        api._run([sys.executable, "-c", "pass"], timeout=60.0, what="probing") is None
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(api.ApiError) as refused:
            api._run([str(step)], timeout=1.0, what="probing")
        gc.collect()

    assert str(refused.value) == "probing did not finish within 1s"
    assert _process_state(int(pid_file.read_text())) is None
    assert [w for w in caught if w.category is ResourceWarning] == []


def test_a_failed_index_build_leaves_no_partial_index_in_the_cache(
    tmp_path, monkeypatch
):
    """The staging file is removed on the failure path, not only renamed away
    on the success path - a stand-in indexer really writes it, then fails."""
    dll = tmp_path / "tModLoader.dll"
    dll.write_bytes(b"MZ")
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))

    indexer = tmp_path / "dotnet"
    indexer.write_text(
        "#!/bin/sh\n"
        '[ "$1" = build ] && exit 0\n'
        "printf 'T:Terraria.Item\\n' > \"$3\"\n"
        f'exit "$(cat "{tmp_path / "exit"}")"\n'
    )
    indexer.chmod(0o755)
    monkeypatch.setattr(api, "_dotnet", lambda: str(indexer))
    cfg = types.SimpleNamespace(tml_dll=dll)
    where = cache / "tmodloader-mcp"

    (tmp_path / "exit").write_text("3")
    with pytest.raises(api.ApiError) as refused:
        api.ensure_index(cfg)
    assert str(refused.value) == "indexing the API failed (3):\n"
    assert sorted(p.name for p in where.iterdir()) == []

    # POSITIVE CONTROL: the same indexer succeeding leaves exactly the index.
    (tmp_path / "exit").write_text("0")
    cached = api.ensure_index(cfg)
    assert sorted(p.name for p in where.iterdir()) == [cached.name]
    assert cached.read_text() == "T:Terraria.Item\n"


# ---- temp files left by a write that fails -----------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "config._claim_support leaves its probe file in the save directory "
        "when writing it fails (disk full): the unlink is in a finally that "
        "the write is outside of"
    ),
)
def test_a_claim_probe_that_cannot_write_leaves_nothing_in_the_save_dir(tmp_path):
    out = _in_child(
        """
        from tmodloader_mcp import config

        d = sys.argv[1]
        with no_bytes():
            try:
                config._claim_support(d)
                refused = None
            except OSError as e:
                refused = [type(e).__name__, e.errno]
        after_failure = names(d)
        verdict = config._claim_support(d)
        print(json.dumps({"refused": refused, "after_failure": after_failure,
                          "verdict": verdict, "after_success": names(d)}))
        """,
        tmp_path,
    )

    assert out["refused"] == ["_ProbeWriteFailed", errno.EFBIG]
    # POSITIVE CONTROL: the probe that can write proves linking and tidies up.
    assert out["verdict"] is None
    assert out["after_success"] == []
    # THE LEAK: a hidden `.tmodloader-mcp-claimprobe-<pid>` left in the
    # game's save directory, under a pid no later process will reuse.
    assert out["after_failure"] == []


_SAVES_CHILD = textwrap.dedent(
    """
    from tmodloader_mcp import config, saves

    root = Path(sys.argv[1])
    save = root / "tModLoader"
    (save / "Worlds").mkdir(parents=True)
    (save / "Players").mkdir()
    cfg = config.Config(
        tml_dir=root / "game", save_dir=save, mod_source=root / "src",
        mod_source_win=r"C:\\src", mod_name="Yours",
        world_win=r"C:\\Worlds\\TestWorld.wld", taskkill=Path("/taskkill"),
        tasklist=Path("/tasklist"), powershell=Path("/powershell"),
    )
    idle = lambda c: set()
    world = save / "Worlds" / "TestWorld.wld"
    world.write_bytes(b"world-v1")
    snaps = saves.snapshot_root(cfg)
"""
)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "saves._record_restore leaves .restore-state.json.partial in the "
        "snapshot root when writing or renaming it fails"
    ),
)
def test_a_restore_record_that_cannot_be_written_leaves_no_staging_file(tmp_path):
    out = _in_child(
        _SAVES_CHILD
        + textwrap.dedent(
            """
        saves.take(cfg, "first", pids=idle)
        world.unlink()  # nothing live, so the undo copy writes no bytes

        with no_bytes():
            try:
                saves.restore(cfg, "first", pids=idle)
                refused = None
            except saves.SaveError as e:
                refused = str(e)
        after_failure = names(snaps)

        back = saves.restore(cfg, "first", pids=idle)
        print(json.dumps({
            "refused": refused, "after_failure": after_failure,
            "files": list(back.files), "undo": back.undo,
            "live": world.read_bytes().decode(), "after_success": names(snaps),
        }))
        """
        ),
        tmp_path,
    )

    assert out["refused"] == (
        "could not record the restore of 'first' as mixed ([Errno 27] File too large)."
    )
    # POSITIVE CONTROL: the same restore with room to write succeeds and
    # leaves only the snapshot and the finished record.
    assert out["files"] == ["Worlds/TestWorld.wld"]
    assert out["undo"] is None
    assert out["live"] == "world-v1"
    assert out["after_success"] == ["first", "restore-state.json"]
    # THE LEAK.
    assert out["after_failure"] == ["first"]


def test_a_snapshot_that_cannot_be_written_leaves_no_staging_directory(tmp_path):
    out = _in_child(
        _SAVES_CHILD
        + textwrap.dedent(
            """
        with no_bytes():
            try:
                saves.take(cfg, "first", pids=idle)
                refused = None
            except saves.SaveError as e:
                refused = [type(e).__name__, type(e.__cause__).__name__,
                           e.__cause__.errno]
        after_failure = names(snaps)
        held = saves.take(cfg, "first", pids=idle)
        print(json.dumps({"refused": refused, "after_failure": after_failure,
                          "files": list(held.files), "size": held.size,
                          "after_success": names(snaps)}))
        """
        ),
        tmp_path,
    )

    assert out["refused"] == ["SaveError", "OSError", errno.EFBIG]
    assert out["after_failure"] == []
    # POSITIVE CONTROL.
    assert out["files"] == ["Worlds/TestWorld.wld"]
    assert out["size"] == len(b"world-v1")
    assert out["after_success"] == ["first"]


def test_a_request_that_cannot_be_staged_leaves_no_staging_file(tmp_path):
    out = _in_child(
        """
        from tmodloader_mcp import session

        d = Path(sys.argv[1])
        with no_bytes():
            try:
                session._claim_atomically(d / "trigger", "diag@n43n")
                refused = None
            except OSError as e:
                refused = e.errno
        after_failure = names(d)
        session._claim_atomically(d / "trigger", "diag@n43n")
        print(json.dumps({"refused": refused, "after_failure": after_failure,
                          "after_success": names(d),
                          "payload": (d / "trigger").read_text()}))
        """,
        tmp_path,
    )

    assert out["refused"] == errno.EFBIG
    assert out["after_failure"] == []
    # POSITIVE CONTROL: the claim lands, and its staging name is gone too.
    assert out["after_success"] == ["trigger"]
    assert out["payload"] == "diag@n43n"


def test_breaking_a_stale_lock_leaves_no_renamed_copy_behind(tmp_path):
    lock = tmp_path / "capture.lock"
    lock.write_text("1234\n")  # no deadline: the age rule decides
    old = time.time() - session_mod.CAPTURE_LOCK_STALE - 30
    os.utime(lock, (old, old))

    broken = session_mod._break_stale_lock(lock)

    assert broken is not None and broken.by_deadline is False
    assert sorted(p.name for p in tmp_path.iterdir()) == []

    # POSITIVE CONTROL: a fresh lock is left exactly where it is, alone.
    lock.write_text("1234\n")
    assert session_mod._break_stale_lock(lock) is None
    assert sorted(p.name for p in tmp_path.iterdir()) == ["capture.lock"]


# ---- file descriptors on read paths ------------------------------------------


def _fd_and_warning_audit(call):
    """(result or exception, fds opened and not closed, ResourceWarnings)."""
    gc.collect()
    before = _open_fds()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            result = call()
        except Exception as raised:  # noqa: BLE001 - returned and asserted exactly
            result = raised
        gc.collect()
    leaked = sorted(_open_fds() - before)
    return (
        result,
        leaked,
        [str(w.message) for w in caught if w.category is ResourceWarning],
    )


def test_log_reads_close_their_files_on_every_path(tmp_path):
    log_dir = tmp_path / logs.LOG_DIR
    (log_dir / logs.ARCHIVE_DIR).mkdir(parents=True)
    (log_dir / "client.log").write_bytes(b"one\ntwo\npart")
    with zipfile.ZipFile(log_dir / logs.ARCHIVE_DIR / "run.zip", "w") as z:
        z.writestr("server.log", "old run\n")

    since, leaked, warned = _fd_and_warning_audit(
        lambda: logs.read_since(tmp_path, "client.log", offset=0)
    )
    assert (since.text, since.next_offset, leaked, warned) == ("one\ntwo\n", 8, [], [])

    gone, leaked, warned = _fd_and_warning_audit(
        lambda: logs.read_since(tmp_path, "server.log", offset=0)
    )
    assert type(gone) is logs.LogMissing
    assert (leaked, warned) == ([], [])

    old, leaked, warned = _fd_and_warning_audit(
        lambda: logs.read(tmp_path, "server.log", previous=True)
    )
    assert (old, leaked, warned) == ("old run\n", [], [])

    # The error raised INSIDE the archive's `with`: the zip is still closed.
    absent, leaked, warned = _fd_and_warning_audit(
        lambda: logs.read(tmp_path, "client.log", previous=True)
    )
    assert type(absent) is logs.LogMissing
    assert str(absent) == (
        "'client.log' is not in the newest archive run.zip, which holds "
        "['server.log']. That run may not have had this side."
    )
    assert (leaked, warned) == ([], [])


def test_reading_players_closes_every_file_including_unreadable_ones(tmp_path):
    folder = tmp_path / "Players"
    folder.mkdir()
    (folder / "junk.plr").write_bytes(b"not a player file")
    (folder / "dir.plr").mkdir()  # `open` fails AFTER the kernel gave an fd

    found, leaked, warned = _fd_and_warning_audit(lambda: inventory.players(tmp_path))

    assert (leaked, warned) == ([], [])
    by_file = {p.file: p for p in found}
    assert sorted(by_file) == ["dir", "junk"]
    assert by_file["dir"].error == (
        f"cannot read dir.plr: [Errno 21] Is a directory: '{folder / 'dir.plr'}'"
    )
    # POSITIVE CONTROL that the junk file was really opened and read: the
    # error is the parser's, not the open's.
    assert by_file["junk"].name is None
    assert by_file["junk"].error.startswith("junk.plr: ")
