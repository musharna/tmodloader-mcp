"""Hidden shared state: caches, module globals, environment, mutable defaults.

An audit of the state that outlives one call - the claim-probe `lru_cache`,
the server's `_session` / `_last_world` globals and its lock, the environment
every path is read from, and the dataclass defaults a session carries - for
answers that leak from one call into the next.

Each `xfail(strict=True)` below reproduces a bug that is still in the source;
the reason names it. Every test also asserts the legitimate path succeeds, so
a fixture that could never reach the good path cannot pass by accident.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from tmodloader_mcp import api, config, heartbeat
from tmodloader_mcp import server as server_mod
from tmodloader_mcp import session as session_mod

# ---- fixtures ---------------------------------------------------------------


@pytest.fixture
def cold_claim_cache():
    """`_claim_support` is process-wide. Clear it on both sides so a verdict a
    test provokes cannot be served to a later test that reuses the key."""
    config._claim_support.cache_clear()
    yield
    config._claim_support.cache_clear()


@pytest.fixture
def server_globals(monkeypatch):
    """Snapshot `_session` and `_last_world`; monkeypatch restores both even
    though the tools under test reassign them with `global`."""
    monkeypatch.setattr(server_mod, "_session", None)
    monkeypatch.setattr(server_mod, "_last_world", None)
    monkeypatch.setattr(server_mod, "_cfg", lambda: "cfg")


class _Cfg:
    """`index_path_for` reads only `tml_dll`."""

    def __init__(self, dll: Path) -> None:
        self.tml_dll = dll


def _config(tmp_path: Path) -> config.Config:
    return config.Config(
        tml_dir=tmp_path / "game",
        save_dir=tmp_path / "save",
        mod_source=tmp_path / "src",
        mod_source_win=r"C:\src",
        mod_name="Yours",
        world_win=r"C:\W\Configured.wld",
        taskkill=Path("/taskkill"),
        tasklist=Path("/tasklist"),
        powershell=Path("/powershell"),
    )


class FakeSession:
    """What the server's globals hold; only the fields the tools read."""

    def __init__(self, world: str = r"C:\W\Driven.wld") -> None:
        self.mode = "server_client"
        self.port = 7810
        self.player = "n43n"
        self.world = world
        self.started = {22, 11}
        self.joined: list[str] = []


def _lock_is_free() -> bool:
    """Whether `_ONE_AT_A_TIME` can be taken right now; releases it again."""
    taken = server_mod._ONE_AT_A_TIME.acquire(blocking=False)
    if taken:
        server_mod._ONE_AT_A_TIME.release()
    return taken


# ---- environment: XDG_CACHE_HOME --------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "api.index_path_for takes an empty or relative XDG_CACHE_HOME as the "
        "cache root, so the API index is built under the server's working "
        "directory instead of ~/.cache"
    ),
)
@pytest.mark.parametrize("value", ["", "relative/cache"])
def test_an_unusable_xdg_cache_home_falls_back_to_the_home_cache(
    value, tmp_path, monkeypatch
):
    """The XDG Base Directory spec: a variable that is unset OR EMPTY means
    `$HOME/.cache`, and a relative path in it is invalid and must be ignored.
    `config._setting` already applies the empty-means-unset rule to every
    TMODLOADER_* variable for exactly this reason (`Path("")` is `Path(".")`);
    `index_path_for` reads XDG_CACHE_HOME with a bare `os.environ.get`, so
    `ensure_index` mkdirs `./tmodloader-mcp/` wherever the client started the
    server, and a second server started elsewhere rebuilds the index.
    """
    home = tmp_path / "home"
    home.mkdir()
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(cwd)
    cfg = _Cfg(tmp_path / "no-such.dll")
    expected = home / ".cache" / "tmodloader-mcp" / "api-absent.txt"

    # POSITIVE CONTROLS: unset falls back to the home cache, and an absolute
    # value is used as given.
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    assert api.index_path_for(cfg) == expected
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert api.index_path_for(cfg) == tmp_path / "xdg" / "tmodloader-mcp" / (
        "api-absent.txt"
    )

    monkeypatch.setenv("XDG_CACHE_HOME", value)
    got = api.index_path_for(cfg)

    assert got == expected, (
        f"XDG_CACHE_HOME={value!r} put the index at {got}, which is "
        f"{got.resolve()} from this working directory"
    )


# ---- the claim-probe cache ----------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "config._claim_support names its probe files by pid, not per call, so "
        "two overlapping first probes in one process delete each other's "
        "files and lru_cache keeps a false 'cannot claim' verdict for the "
        "rest of the process"
    ),
)
def test_two_overlapping_first_probes_do_not_cache_a_false_verdict(
    tmp_path, monkeypatch, cold_claim_cache
):
    """REACHABLE THROUGH THE PROMPTS. Every tool takes `_ONE_AT_A_TIME`, but
    `diagnose_silence` and `start_a_session` are `@mcp.prompt`s with no lock,
    the SDK runs a sync prompt in a worker thread (prompts/base.py
    `anyio.to_thread.run_sync`), and both call `_cfg()` -> `check()` ->
    `_claim_support`. So while the cache is cold, a prompt and a tool, or two
    prompts, probe one directory at once under the SAME two file names
    (`.tmodloader-mcp-claimprobe-<pid>` and its `.claim`).

    The interleaving forced here: A links once; B rewrites the shared source,
    finds the shared target taken (-> None) and deletes the target; A's
    second link, meant to prove an occupied name is refused, now lands on an
    empty name and succeeds, so A reports that this filesystem lets
    `os.link` overwrite. A returns first, `lru_cache` keeps the first result
    it stores, and every later `check()` in the process says the save
    directory is unusable - a directory that supports exclusive links fine.
    """
    # POSITIVE CONTROL: one probe on its own says this filesystem can claim.
    control = tmp_path / "control"
    control.mkdir()
    assert config._claim_support(str(control)) is None
    config._claim_support.cache_clear()

    raced = tmp_path / "raced"
    raced.mkdir()
    a_linked_once = threading.Event()
    b_target_gone = threading.Event()
    a_returned = threading.Event()
    real_link = os.link
    real_unlink = Path.unlink
    counts = {"a_links": 0, "b_unlinks": 0}
    waited: list[tuple[str, bool]] = []

    def link(src, dst):
        if threading.current_thread().name != "probe-a":
            return real_link(src, dst)
        counts["a_links"] += 1
        if counts["a_links"] == 2:
            waited.append(("A for B's cleanup", b_target_gone.wait(10)))
        try:
            return real_link(src, dst)
        finally:
            if counts["a_links"] == 1:
                a_linked_once.set()

    def unlink(self, missing_ok=False):
        if threading.current_thread().name != "probe-b":
            return real_unlink(self, missing_ok=missing_ok)
        counts["b_unlinks"] += 1
        if counts["b_unlinks"] == 2:
            # B's source, after its target: hold it until A has returned, so
            # the source A links from is still there.
            waited.append(("B for A to return", a_returned.wait(10)))
        try:
            return real_unlink(self, missing_ok=missing_ok)
        finally:
            if counts["b_unlinks"] == 1:
                b_target_gone.set()

    monkeypatch.setattr(config.os, "link", link)
    monkeypatch.setattr(Path, "unlink", unlink)

    results: dict[str, str | None] = {}

    def probe(tag: str) -> None:
        try:
            results[tag] = config._claim_support(str(raced))
        finally:
            if tag == "a":
                a_returned.set()

    thread_a = threading.Thread(target=probe, args=("a",), name="probe-a")
    thread_b = threading.Thread(target=probe, args=("b",), name="probe-b")
    thread_a.start()
    assert a_linked_once.wait(10), "A never reached its first link"
    thread_b.start()
    thread_a.join(30)
    thread_b.join(30)
    assert not thread_a.is_alive() and not thread_b.is_alive()

    verdict = config._claim_support(str(raced))

    assert list(raced.iterdir()) == [], "probe files left in the save directory"
    assert (results.get("a"), results.get("b"), verdict) == (None, None, None), (
        f"A={results.get('a')!r} B={results.get('b')!r}; the verdict every "
        f"later check() now gets is {verdict!r} (waits: {waited})"
    )


def test_a_claim_verdict_is_served_per_directory_from_one_probe(
    tmp_path, monkeypatch, cold_claim_cache
):
    """The cache is keyed by directory: a refusal pinned for one save
    directory is never served for another, and the good directory's verdict
    comes from one probe however often `check` asks."""
    refused = tmp_path / "refused"
    refused.mkdir()
    fine = tmp_path / "fine"
    fine.mkdir()
    real_link = os.link
    probed: list[str] = []

    def link(src, dst):
        probed.append(Path(src).parent.name)
        if Path(src).parent == refused:
            raise OSError(1, "operation not permitted")
        return real_link(src, dst)

    monkeypatch.setattr(config.os, "link", link)

    problem = config._claim_support(str(refused))
    assert problem == config._cannot_claim(str(refused), "operation not permitted")
    # POSITIVE CONTROL: the other directory is probed for itself and is fine,
    # repeatedly, from a single probe (two links: create, then refuse).
    assert config._claim_support(str(fine)) is None
    assert config._claim_support(str(fine)) is None
    assert config._claim_support(str(refused)) == problem
    assert probed == ["refused", "fine", "fine"]
    assert config._claim_support.cache_info().currsize == 2


# ---- environment: config.load -----------------------------------------------


def test_an_explicit_env_is_the_only_environment_load_reads(monkeypatch):
    """`load(env)` is how every test and every live check builds a config;
    a variable exported in the PROCESS must not leak into it, or a test's
    result depends on the shell that ran it."""
    monkeypatch.setenv("TMODLOADER_SAVE_DIR", "/mnt/c/Leaked/Save")
    monkeypatch.setenv("TMODLOADER_WORLD_WIN", r"C:\Leaked.wld")
    monkeypatch.setenv("TMODLOADER_MOD_NAME", "Leaked")
    monkeypatch.setenv("TMODLOADER_MOD_SOURCE", "${TMODLOADER_MOD_SOURCE}")

    cfg = config.load(
        {"TMODLOADER_SAVE_DIR": "/mnt/c/S", "TMODLOADER_MOD_SOURCE": "/mnt/c/M/Mine"}
    )

    assert cfg.save_dir == Path("/mnt/c/S")
    assert cfg.mod_source == Path("/mnt/c/M/Mine")
    assert cfg.mod_source_win == "C:\\M\\Mine"
    assert cfg.mod_name == "Mine"
    assert cfg.world_win is None
    assert cfg.unset == ()
    assert cfg.unexpanded == ()

    # POSITIVE CONTROL: with no env given, the process environment IS read.
    from_process = config.load()
    assert from_process.save_dir == Path("/mnt/c/Leaked/Save")
    assert from_process.world_win == r"C:\Leaked.wld"
    assert from_process.mod_name == "Leaked"
    assert from_process.unexpanded == (
        ("TMODLOADER_MOD_SOURCE", "${TMODLOADER_MOD_SOURCE}"),
    )


# ---- per-instance state that must not be shared ------------------------------


def test_join_grows_only_the_session_it_was_given(tmp_path, monkeypatch):
    """`started`, `stamps` and `joined` are mutated in place by `join` and
    `stop`. A default shared between instances would hand one session's pids
    to the next session built, and `stop` on that one would kill them."""
    cfg = _config(tmp_path)
    driven = session_mod.Session(
        cfg=cfg, mode="server_client", port=7810, player="n43n"
    )
    driven.started.add(100)
    driven.stamps[100] = "s100"
    bystander = session_mod.Session(
        cfg=cfg, mode="server_client", port=7811, player="other"
    )

    spawned: list[list[str]] = []
    monkeypatch.setattr(session_mod, "_tml_pids", lambda _cfg: {100})
    monkeypatch.setattr(
        session_mod.subprocess, "Popen", lambda cmd, **_kw: spawned.append(cmd)
    )
    monkeypatch.setattr(session_mod, "_client_is_ready", lambda _cfg, _p: True)
    monkeypatch.setattr(
        session_mod, "_pid_table", lambda _cfg: {100: "s100", 501: "s501"}
    )

    # POSITIVE CONTROL: the join itself lands, with exactly the new client.
    returned = session_mod.join(cfg, driven, "tst2", timeout=5.0)

    assert returned is driven
    assert spawned == [session_mod._client_join_cmd(cfg, 7810, "tst2")]
    assert driven.started == {100, 501}
    assert driven.stamps == {100: "s100", 501: "s501"}
    assert driven.joined == ["tst2"]

    built_after = session_mod.Session(
        cfg=cfg, mode="server_client", port=7812, player="third"
    )
    for other in (bystander, built_after):
        assert (other.started, other.stamps, other.joined) == (set(), {}, [])


def test_heartbeat_reads_hand_back_their_own_fields(tmp_path):
    """`Heartbeat` is frozen but its `fields` dict is not. An absent file's
    empty dict must be a new one each read, or a caller annotating one
    reading edits every later "no heartbeat" answer."""
    missing = tmp_path / "yours-hooks.txt"
    first = heartbeat.read(missing)
    first.fields["armed"] = True

    assert heartbeat.read(missing) == heartbeat.Heartbeat(
        side="unknown", present=False, live=False, age=None, fields={}
    )

    # POSITIVE CONTROL: a real file reads back exactly.
    real = tmp_path / "yours-hooks-n43n.txt"
    real.write_text("dedServ: False\narmed: True\nworld-ready: True\n")
    now = real.stat().st_mtime + 1.0
    hb = heartbeat.read(real, now=now)
    assert hb == heartbeat.Heartbeat(
        side="client",
        present=True,
        live=True,
        age=now - real.stat().st_mtime,
        fields={"dedServ": False, "armed": True, "world-ready": True},
    )
    assert (hb.world_ready, hb.armed) == (True, True)


# ---- the server's globals and its lock --------------------------------------


def test_launch_writes_the_session_globals_only_when_it_succeeds(
    monkeypatch, server_globals
):
    """`_last_world` is what stops the save verbs copying a world the run never
    touched. A failed launch must leave it, and `_session`, exactly as they
    were; a refused launch must not disturb the running session."""
    monkeypatch.setattr(server_mod, "_last_world", r"C:\W\Earlier.wld")

    def failing(cfg, mode, *, port, player, world, timeout):
        raise session_mod.SessionError("readiness timed out")

    monkeypatch.setattr(server_mod.session_mod, "launch", failing)

    with pytest.raises(ToolError, match=r"^readiness timed out$"):
        server_mod.launch(world=r"C:\W\Failed.wld")
    assert server_mod._session is None
    assert server_mod._last_world == r"C:\W\Earlier.wld"
    assert _lock_is_free()

    # POSITIVE CONTROL: a launch that succeeds records both.
    made = FakeSession(world=r"C:\W\New.wld")
    seen: list[tuple] = []

    def succeeding(cfg, mode, *, port, player, world, timeout):
        seen.append((cfg, mode, port, player, world, timeout))
        return made

    monkeypatch.setattr(server_mod.session_mod, "launch", succeeding)
    out = server_mod.launch(world=r"C:\W\New.wld")

    assert seen == [("cfg", "server_client", 7810, "n43n", r"C:\W\New.wld", 300.0)]
    assert out == {
        "mode": "server_client",
        "port": 7810,
        "player": "n43n",
        "world": r"C:\W\New.wld",
        "started_pids": [11, 22],
    }
    assert server_mod._session is made
    assert server_mod._last_world == r"C:\W\New.wld"

    with pytest.raises(ToolError, match=r"^a session is already running\. "):
        server_mod.launch(world=r"C:\W\Other.wld")
    assert server_mod._session is made
    assert server_mod._last_world == r"C:\W\New.wld"
    assert len(seen) == 1


def test_a_refused_stop_keeps_the_session_and_frees_the_lock(
    monkeypatch, server_globals
):
    """A survivor stays owned, so `_session` must survive a refused `stop`;
    and the lock must be free after any exit, refusal or crash, or every later
    tool call blocks forever."""
    held = FakeSession()
    monkeypatch.setattr(server_mod, "_session", held)
    calls: list[tuple] = []

    def refusing(cfg, session, *, settle):
        calls.append((cfg, session, settle))
        raise session_mod.SessionError("[42] is still running")

    monkeypatch.setattr(server_mod.session_mod, "stop", refusing)

    with pytest.raises(ToolError, match=r"^\[42\] is still running$"):
        server_mod.stop(settle=3.0)
    assert server_mod._session is held
    assert _lock_is_free()

    def broken_cfg():
        raise OSError(5, "input/output error")

    monkeypatch.setattr(server_mod, "_cfg", broken_cfg)
    with pytest.raises(OSError, match="input/output error"):
        server_mod.stop(settle=3.0)
    assert server_mod._session is held
    assert _lock_is_free()

    # POSITIVE CONTROL: a verified stop releases the session.
    monkeypatch.setattr(server_mod, "_cfg", lambda: "cfg")

    def verified(cfg, session, *, settle):
        calls.append((cfg, session, settle))
        return [42]

    monkeypatch.setattr(server_mod.session_mod, "stop", verified)
    assert server_mod.stop(settle=3.0) == {"killed_pids": [42], "note": None}
    assert server_mod._session is None
    assert calls == [("cfg", held, 3.0), ("cfg", held, 3.0)]
    assert server_mod.stop() == {"killed_pids": [], "note": "no session was running"}


def test_a_restart_whose_build_fails_drops_the_session_and_keeps_the_world(
    monkeypatch, server_globals
):
    """`restart` stops first, so a failed build leaves nothing running:
    `_session` must be None (not the stopped session), while `_last_world`
    must still name the world the stopped run changed."""
    stopped_one = FakeSession(world=r"C:\W\Driven.wld")
    monkeypatch.setattr(server_mod, "_session", stopped_one)
    monkeypatch.setattr(server_mod, "_last_world", r"C:\W\Driven.wld")
    stopped: list[object] = []
    launched: list[tuple] = []

    def stop(cfg, session):
        stopped.append(session)
        return [11, 22]

    def launch(cfg, mode, *, port, player, world, timeout):
        launched.append((mode, port, player, world, timeout))
        return relaunched

    monkeypatch.setattr(server_mod.session_mod, "stop", stop)
    monkeypatch.setattr(server_mod.session_mod, "launch", launch)
    monkeypatch.setattr(
        server_mod.build_mod_impl,
        "build",
        lambda cfg, *, timeout: SimpleNamespace(ok=False, summary="1 error"),
    )

    with pytest.raises(
        ToolError, match=r"^build failed, so nothing was relaunched: 1 error$"
    ):
        server_mod.restart()
    assert stopped == [stopped_one]
    assert launched == []
    assert server_mod._session is None
    assert server_mod._last_world == r"C:\W\Driven.wld"

    # POSITIVE CONTROL: a restart that builds relaunches the same settings and
    # records the new session.
    second = FakeSession(world=r"C:\W\Driven.wld")
    relaunched = FakeSession(world=r"C:\W\Driven.wld")
    monkeypatch.setattr(server_mod, "_session", second)
    monkeypatch.setattr(
        server_mod.build_mod_impl,
        "build",
        lambda cfg, *, timeout: SimpleNamespace(ok=True, summary="0 errors"),
    )

    out = server_mod.restart(timeout=60.0)

    assert stopped == [stopped_one, second]
    assert launched == [("server_client", 7810, "n43n", r"C:\W\Driven.wld", 60.0)]
    assert server_mod._session is relaunched
    assert server_mod._last_world == r"C:\W\Driven.wld"
    assert out["killed_pids"] == [11, 22]
    assert (out["built"], out["build_summary"]) == (True, "0 errors")
