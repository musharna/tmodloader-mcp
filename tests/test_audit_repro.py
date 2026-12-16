"""Reproducibility: the same inputs give the same outputs, byte for byte.

Three things can make two runs over identical inputs disagree, and each has
its own section here:

1. THE HASH SEED. `set` and `frozenset` of `str` iterate in an order that
   changes with PYTHONHASHSEED, so anything that reaches output by iterating
   one unsorted differs between two processes. Checked by running the same
   script in fresh interpreters under several seeds and comparing stdout
   bytes - with a positive control proving the seeds really do reorder a set,
   so a harness that silently ran one seed four times cannot pass.

2. DIRECTORY ENUMERATION ORDER. `iterdir` and `glob` yield entries in the
   filesystem's order: hash order on ext4 (seeded per filesystem), creation
   order on others, and nothing promised on NTFS through DrvFs. A listing
   whose sort key can TIE falls back to that order for the tied entries, so
   one save directory copied to another machine lists differently. Checked by
   enumerating the same directory forwards and backwards and requiring the
   same answer. The tests that fail on the current code are strict xfails,
   each naming the defect.

3. THE CLOCK. Every timestamp a module writes is checked under a pinned clock
   for exact bytes, with a second clock value as the control that the stamp
   really comes from that clock.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from tmodloader_mcp import captures, heartbeat, inventory, logs, saves
from tmodloader_mcp import config as config_mod

TESTS = Path(__file__).resolve().parent
SRC = TESTS.parent / "src"

#: Seeds that, measured, put the control set below into at least two different
#: orders. "random" is included so a fixed list cannot hide a seed-specific
#: accident.
SEEDS = ("0", "1", "2", "3", "random")

#: A fixed instant for every pinned clock: 2025-12-15T12:00:00.25Z.
T0 = 1765800000.25
T1 = 1765803600.5


# ---- enumeration order -----------------------------------------------------


_REAL_ITERDIR = Path.iterdir
_REAL_GLOB = Path.glob


def _enumerate(monkeypatch: pytest.MonkeyPatch, order: str) -> None:
    """Make every `iterdir` and `glob` yield in a chosen order.

    "forward" is name-ascending and "reverse" name-descending: the two
    extremes a real filesystem could hand back. Both are patched because in
    Python 3.13 `glob` reads the directory through `os.scandir`, not through
    `iterdir`, so patching one alone leaves half the listings untouched.
    """
    descending = order == "reverse"

    def iterdir(self):
        return iter(
            sorted(_REAL_ITERDIR(self), key=lambda p: p.name, reverse=descending)
        )

    def glob(self, pattern, **kwargs):
        return iter(
            sorted(
                _REAL_GLOB(self, pattern, **kwargs),
                key=lambda p: p.name,
                reverse=descending,
            )
        )

    monkeypatch.setattr(Path, "iterdir", iterdir)
    monkeypatch.setattr(Path, "glob", glob)


def _both_orders(monkeypatch: pytest.MonkeyPatch, call):
    """`call()` under forward and then reverse enumeration."""
    results = []
    for order in ("forward", "reverse"):
        with monkeypatch.context() as patch:
            _enumerate(patch, order)
            results.append(call())
    return results


def test_the_enumeration_patch_really_reverses_both_listings(tmp_path, monkeypatch):
    """The control for every test in this section: without it, a patch that
    silently did nothing would make every invariance check below pass."""
    for name in ("b", "a", "c"):
        (tmp_path / f"{name}.wld").write_bytes(b"")

    forward, reverse = _both_orders(
        monkeypatch,
        lambda: (
            [p.name for p in tmp_path.iterdir()],
            [p.name for p in tmp_path.glob("*.wld")],
        ),
    )

    assert forward == (["a.wld", "b.wld", "c.wld"], ["a.wld", "b.wld", "c.wld"])
    assert reverse == (["c.wld", "b.wld", "a.wld"], ["c.wld", "b.wld", "a.wld"])


def _stamp(path: Path, when: float) -> None:
    os.utime(path, (when, when))


# -- inventory.worlds


def test_worlds_with_distinct_mtimes_list_identically_in_any_order(
    tmp_path, monkeypatch
):
    """Positive control for the tie below: distinct mtimes already decide."""
    worlds = tmp_path / "Worlds"
    worlds.mkdir()
    for name, when in (("Alpha", T0), ("Beta", T0 + 20), ("Gamma", T0 + 10)):
        (worlds / f"{name}.wld").write_bytes(b"w")
        _stamp(worlds / f"{name}.wld", when)

    forward, reverse = _both_orders(
        monkeypatch, lambda: [w.name for w in inventory.worlds(tmp_path)]
    )

    assert forward == ["Beta", "Gamma", "Alpha"]
    assert reverse == ["Beta", "Gamma", "Alpha"]
    # And unpatched, on whatever this filesystem does.
    assert [w.name for w in inventory.worlds(tmp_path)] == ["Beta", "Gamma", "Alpha"]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "inventory.worlds sorts by st_mtime alone, so worlds with equal mtimes "
        "come out in directory-enumeration order"
    ),
)
def test_worlds_with_equal_mtimes_list_identically_in_any_order(tmp_path, monkeypatch):
    """Equal mtimes are what an unzipped or FAT-copied Worlds folder holds:
    zip stores mtimes to 2 s, so worlds saved inside one 2 s window tie."""
    worlds = tmp_path / "Worlds"
    worlds.mkdir()
    for name in ("Alpha", "Beta", "Gamma"):
        (worlds / f"{name}.wld").write_bytes(b"w")
        _stamp(worlds / f"{name}.wld", T0)
    (worlds / "Newest.wld").write_bytes(b"w")
    _stamp(worlds / "Newest.wld", T0 + 60)

    forward, reverse = _both_orders(
        monkeypatch, lambda: [w.name for w in inventory.worlds(tmp_path)]
    )

    # Positive control: the untied part is right under both orders.
    assert forward[0] == reverse[0] == "Newest"
    assert sorted(forward) == sorted(reverse) == ["Alpha", "Beta", "Gamma", "Newest"]
    # The defect: the tied three follow the directory, not a rule.
    assert forward == reverse


# -- logs.archives and the previous-run read built on it


def _archive(old: Path, name: str, body: str, when: float) -> None:
    with zipfile.ZipFile(old / name, "w") as z:
        z.writestr("client.log", body)
    _stamp(old / name, when)


def test_previous_log_with_distinct_archive_mtimes_reads_the_same_run(
    tmp_path, monkeypatch
):
    old = tmp_path / logs.LOG_DIR / logs.ARCHIVE_DIR
    old.mkdir(parents=True)
    _archive(old, "run-b.zip", "run B\n", T0 + 5)
    _archive(old, "run-a.zip", "run A\n", T0)

    forward, reverse = _both_orders(
        monkeypatch,
        lambda: (
            [p.name for p in logs.archives(tmp_path)],
            logs.read(tmp_path, "client.log", previous=True),
        ),
    )

    assert forward == (["run-a.zip", "run-b.zip"], "run B\n")
    assert reverse == (["run-a.zip", "run-b.zip"], "run B\n")


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "logs.archives sorts by st_mtime alone, so on a tie read(previous=True) "
        "returns whichever archive the directory lists last"
    ),
)
def test_previous_log_with_equal_archive_mtimes_reads_the_same_run(
    tmp_path, monkeypatch
):
    old = tmp_path / logs.LOG_DIR / logs.ARCHIVE_DIR
    old.mkdir(parents=True)
    _archive(old, "run-a.zip", "run A\n", T0)
    _archive(old, "run-b.zip", "run B\n", T0)

    forward, reverse = _both_orders(
        monkeypatch, lambda: logs.read(tmp_path, "client.log", previous=True)
    )

    # Positive control: each answer is one real archived run, not garbage.
    assert {forward, reverse} <= {"run A\n", "run B\n"}
    # The defect: WHICH run is "the previous one" follows the directory.
    assert forward == reverse


# -- saves.listing, and the restore refusal that names its labels


def _cfg(root: Path) -> config_mod.Config:
    save = root / "tModLoader"
    (save / "Worlds").mkdir(parents=True, exist_ok=True)
    (save / "Players").mkdir(parents=True, exist_ok=True)
    return config_mod.Config(
        tml_dir=root / "game",
        save_dir=save,
        mod_source=root / "src",
        mod_source_win=r"C:\src",
        mod_name="Yours",
        world_win=r"C:\Worlds\TestWorld.wld",
        taskkill=Path("/taskkill"),
        tasklist=Path("/tasklist"),
        powershell=Path("/powershell"),
    )


def _idle(_cfg: config_mod.Config) -> set[int]:
    return set()


def _populate(cfg: config_mod.Config) -> None:
    (cfg.save_dir / "Worlds" / "TestWorld.wld").write_bytes(b"world-v1")
    (cfg.save_dir / "Worlds" / "TestWorld.twld").write_bytes(b"twld")
    for name, body in (
        ("beta.plr", b"bb"),
        ("Alpha.tplr", b"at"),
        ("Alpha.plr", b"ap"),
        ("notes.txt", b"not copied"),
    ):
        (cfg.save_dir / "Players" / name).write_bytes(body)


def _clock(monkeypatch: pytest.MonkeyPatch, when: float) -> None:
    monkeypatch.setattr(saves, "time", SimpleNamespace(time=lambda: when))


def _take_at(cfg, monkeypatch, label: str, when: float) -> None:
    with monkeypatch.context() as patch:
        _clock(patch, when)
        saves.take(cfg, label, pids=_idle)


def test_snapshots_with_distinct_stamps_list_identically_in_any_order(
    tmp_path, monkeypatch
):
    cfg = _cfg(tmp_path)
    _populate(cfg)
    _take_at(cfg, monkeypatch, "alpha", T0)
    _take_at(cfg, monkeypatch, "gamma", T0 + 2)
    _take_at(cfg, monkeypatch, "beta", T0 + 1)

    forward, reverse = _both_orders(
        monkeypatch, lambda: [s.label for s in saves.listing(cfg)]
    )

    assert forward == ["gamma", "beta", "alpha"]
    assert reverse == ["gamma", "beta", "alpha"]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "saves.listing sorts by `taken` alone, so snapshots stamped in one "
        "clock tick list (and are named in restore's refusal) in directory order"
    ),
)
def test_snapshots_with_equal_stamps_list_identically_in_any_order(
    tmp_path, monkeypatch
):
    """`test_saves.py` already notes that two takes "can land inside one clock
    tick"; this is what the listing does when they do."""
    cfg = _cfg(tmp_path)
    _populate(cfg)
    for label in ("alpha", "beta", "gamma"):
        _take_at(cfg, monkeypatch, label, T0)
    _take_at(cfg, monkeypatch, "latest", T0 + 60)

    def refusal() -> str:
        with pytest.raises(saves.SaveError) as caught:
            saves.restore(cfg, "missing", pids=_idle)
        return str(caught.value)

    forward, reverse = _both_orders(
        monkeypatch, lambda: ([s.label for s in saves.listing(cfg)], refusal())
    )

    # Positive control: the untied snapshot leads, and every label is there.
    assert forward[0][0] == reverse[0][0] == "latest"
    assert sorted(forward[0]) == ["alpha", "beta", "gamma", "latest"]
    assert forward[1].startswith("there is no snapshot called 'missing'. There is: ")
    # The defect, in the listing and in the message a caller reads.
    assert forward == reverse


# -- listings that already break ties: these pin that they keep doing so


def test_other_directory_listings_do_not_follow_enumeration_order(
    tmp_path, monkeypatch
):
    save = tmp_path
    for name in (
        "yours-shot-n43n-1a2b-002-full.png",
        "yours-shot-n43n-1a2b-001-full.png",
        "yours-shot-tst2-9f9f-001-top.png",
        "theirs-shot-n43n-1a2b-001-full.png",
        "yours-hooks.txt",
        "yours-hooks-tst2-9f9f.txt",
        "yours-hooks-n43n-1a2b.txt",
        "yours-hooks-server.txt",
    ):
        (save / name).write_bytes(b"x")
        _stamp(save / name, T0)
    (save / "Mods").mkdir()
    (save / "Mods" / "enabled.json").write_text(
        json.dumps(["Zeta", "alpha", "CheatSheet", "Beta"])
    )
    for name in ("Biomancy", "alpha"):
        (save / "Mods" / f"{name}.tmod").write_bytes(b"")
    logs_dir = save / logs.LOG_DIR
    logs_dir.mkdir()
    for name in ("server.log", "client.log", "Launch.log", "notes.txt"):
        (logs_dir / name).write_text("")

    def snapshot():
        return (
            captures.available(save, "Yours"),
            [p.name for p in heartbeat.client_files(save, "yours")],
            [(m.name, m.enabled, m.built_here) for m in inventory.mods(save)],
            logs.available(save),
        )

    forward, reverse = _both_orders(monkeypatch, snapshot)

    expected = (
        [
            "yours-shot-n43n-1a2b-001-full.png",
            "yours-shot-n43n-1a2b-002-full.png",
            "yours-shot-tst2-9f9f-001-top.png",
        ],
        ["yours-hooks-n43n-1a2b.txt", "yours-hooks-tst2-9f9f.txt", "yours-hooks.txt"],
        [
            ("Beta", True, False),
            ("Biomancy", False, True),
            ("CheatSheet", True, False),
            ("Zeta", True, False),
            ("alpha", True, True),
        ],
        ["Launch.log", "client.log", "server.log"],
    )
    assert forward == expected
    assert reverse == expected


def test_prune_with_equal_mtimes_removes_the_same_captures_in_any_order(
    tmp_path, monkeypatch
):
    """Prune's docstring promises ties break on name. Equal mtimes, two
    enumeration orders, one answer - and the files left on disk agree."""
    names = [f"yours-shot-n43n-1a2b-00{i}-full.png" for i in (3, 1, 2, 4)]

    def run(order: str):
        root = tmp_path / order
        root.mkdir()
        for name in names:
            (root / name).write_bytes(b"x")
            _stamp(root / name, T0)
        with monkeypatch.context() as patch:
            _enumerate(patch, order)
            removed = captures.prune(root, "Yours", keep=2)
        return removed, sorted(p.name for p in _REAL_ITERDIR(root))

    forward = run("forward")
    reverse = run("reverse")

    assert forward == (
        ["yours-shot-n43n-1a2b-001-full.png", "yours-shot-n43n-1a2b-002-full.png"],
        ["yours-shot-n43n-1a2b-003-full.png", "yours-shot-n43n-1a2b-004-full.png"],
    )
    assert reverse == forward


def test_players_with_equal_names_list_identically_in_any_order(tmp_path, monkeypatch):
    """Two files can hold characters of one name (and one name in two cases);
    the file stem breaks the tie, so the order is the files', not the disk's."""
    sys.path.insert(0, str(TESTS))
    try:
        from plr_fixture import plr_bytes
    finally:
        sys.path.remove(str(TESTS))

    players = tmp_path / "Players"
    players.mkdir()
    for stem, name in (("b2", "Same"), ("a1", "same"), ("c3", "Other")):
        (players / f"{stem}.plr").write_bytes(plr_bytes(name)[:512])
    (players / "zz.plr").write_bytes(b"short")

    forward, reverse = _both_orders(
        monkeypatch,
        lambda: [
            (p.file, p.name, p.error is None) for p in inventory.players(tmp_path)
        ],
    )

    expected = [
        ("c3", "Other", True),
        ("a1", "same", True),
        ("b2", "Same", True),
        ("zz", None, False),
    ]
    assert forward == expected
    assert reverse == expected


# ---- the clock -------------------------------------------------------------


_MANIFEST_AT_T0 = """\
{
  "label": "pre-test",
  "taken": 1765800000.25,
  "files": [
    "Worlds/TestWorld.wld",
    "Worlds/TestWorld.twld",
    "Players/Alpha.plr",
    "Players/Alpha.tplr",
    "Players/beta.plr"
  ],
  "size": 18
}
"""


def _tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def test_a_snapshot_is_byte_identical_under_one_clock_in_any_order(
    tmp_path, monkeypatch
):
    """Two installs with the same bytes, snapshotted at the same instant under
    opposite enumeration orders, give the same snapshot tree byte for byte -
    the manifest's file order included, which follows `_sources`' sort."""
    trees = []
    for order in ("forward", "reverse"):
        cfg = _cfg(tmp_path / order)
        _populate(cfg)
        with monkeypatch.context() as patch:
            _enumerate(patch, order)
            _clock(patch, T0)
            held = saves.take(cfg, "pre-test", pids=_idle)
        assert held.taken == T0
        trees.append(_tree(saves.snapshot_root(cfg) / "pre-test"))

    assert trees[0][saves.MANIFEST].decode() == _MANIFEST_AT_T0
    assert trees[0] == trees[1]

    # Control: the stamp is the clock's, so another instant is another manifest.
    cfg = _cfg(tmp_path / "later")
    _populate(cfg)
    _take_at(cfg, monkeypatch, "pre-test", T1)
    later = (saves.snapshot_root(cfg) / "pre-test" / saves.MANIFEST).read_text()
    assert later == _MANIFEST_AT_T0.replace("1765800000.25", "1765803600.5")


def test_a_restore_record_and_its_result_are_identical_in_any_order(
    tmp_path, monkeypatch
):
    """The restore record's bytes, the files put back, the files removed, and
    the mtimes restored are the same whichever way the directory reads."""
    outcomes = []
    for order in ("forward", "reverse"):
        cfg = _cfg(tmp_path / order)
        _populate(cfg)
        original = (cfg.save_dir / "Worlds" / "TestWorld.wld").stat().st_mtime_ns
        _take_at(cfg, monkeypatch, "pre-test", T0)
        # Played on since: the world changed, and two characters appeared.
        (cfg.save_dir / "Worlds" / "TestWorld.wld").write_bytes(b"world-v2")
        for name in ("zed.plr", "Mid.tplr"):
            (cfg.save_dir / "Players" / name).write_bytes(b"new")
        with monkeypatch.context() as patch:
            _enumerate(patch, order)
            _clock(patch, T1)
            put = saves.restore(cfg, "pre-test", pids=_idle)
        record = (saves.snapshot_root(cfg) / saves.RESTORE_STATE).read_text()
        world = cfg.save_dir / "Worlds" / "TestWorld.wld"
        outcomes.append(
            (
                put.files,
                put.removed,
                put.undo,
                record,
                world.read_bytes(),
                world.stat().st_mtime_ns == original,
            )
        )

    assert outcomes[0] == (
        (
            "Worlds/TestWorld.wld",
            "Worlds/TestWorld.twld",
            "Players/Alpha.plr",
            "Players/Alpha.tplr",
            "Players/beta.plr",
        ),
        ("Players/Mid.tplr", "Players/zed.plr"),
        "auto-before-restore",
        (
            "{\n"
            '  "state": "restored",\n'
            '  "from": "pre-test",\n'
            '  "undo": "auto-before-restore",\n'
            '  "world": "TestWorld"\n'
            "}\n"
        ),
        b"world-v1",
        True,
    )
    assert outcomes[1] == outcomes[0]


def test_heartbeat_age_and_liveness_come_from_the_clock_they_are_given(tmp_path):
    path = tmp_path / "yours-hooks.txt"
    path.write_text("dedServ: False\nworld-ready: True\narmed: True\n")
    _stamp(path, T0)

    at = heartbeat.read(path, now=T0 + 10.5)
    assert (at.age, at.live, at.side, at.world_ready, at.armed) == (
        10.5,
        True,
        "client",
        True,
        True,
    )
    # Control: the same file judged at another instant is stale, by exactly
    # that instant's arithmetic - so `now` is what decides, not the wall clock.
    late = heartbeat.read(path, now=T0 + 45.5)
    assert (late.age, late.live) == (45.5, False)


def test_a_log_fingerprint_is_a_pure_function_of_the_head(tmp_path):
    """The fingerprint is handed back to a later call, possibly in another
    process, so it must depend on the bytes and nothing else."""
    log_dir = tmp_path / logs.LOG_DIR
    log_dir.mkdir()
    (log_dir / "client.log").write_bytes(b"line one\nline two\npartial")

    first = logs.read_since(tmp_path, "client.log", offset=0)
    again = logs.read_since(tmp_path, "client.log", offset=0)

    assert first == again
    assert (first.text, first.next_offset, first.fingerprint) == (
        "line one\nline two\n",
        18,
        "25:7bcb3682b700",
    )
    # Control: a different head is a different fingerprint.
    (log_dir / "client.log").write_bytes(b"line ONE\nline two\npartial")
    assert logs.read_since(tmp_path, "client.log", offset=0).fingerprint != (
        first.fingerprint
    )


# ---- the hash seed ---------------------------------------------------------


#: Run in a fresh interpreter per seed. Everything it prints is something a
#: caller sees: a listing, a message, a name, a manifest. Paths are left out
#: because each run gets its own directory.
_PROBE = textwrap.dedent(
    """
    import json, sys
    from pathlib import Path
    from types import SimpleNamespace

    sys.path.insert(0, sys.argv[2])
    from plr_fixture import plr_bytes
    from tmodloader_mcp import (
        api, commands, config, diag, inventory, saves, session, triggers,
    )

    root = Path(sys.argv[1])
    save = root / "save"
    for sub in ("Worlds", "Players", "Mods"):
        (save / sub).mkdir(parents=True)
    (save / "Mods" / "enabled.json").write_text(
        json.dumps(["Zeta", "alpha", "CheatSheet", "Beta", "Zeta"])
    )
    for name in ("Biomancy", "alpha", "omega"):
        (save / "Mods" / f"{name}.tmod").write_bytes(b"")
    for stem, name in (("b", "Betula_Calamity"), ("n", "n43n"), ("t", "tst2")):
        (save / "Players" / f"{stem}.plr").write_bytes(plr_bytes(name)[:512])
    (save / "Worlds" / "TestWorld.wld").write_bytes(b"world")

    cfg = config.Config(
        tml_dir=root / "game", save_dir=save, mod_source=root / "src",
        mod_source_win="C:\\\\src", mod_name="Yours",
        world_win="C:\\\\Worlds\\\\TestWorld.wld", taskkill=Path("/k"),
        tasklist=Path("/l"), powershell=Path("/p"),
    )
    saves.time = SimpleNamespace(time=lambda: 1765800000.25)
    saves.take(cfg, "pre", pids=lambda _c: set())
    manifest = (saves.snapshot_root(cfg) / "pre" / saves.MANIFEST).read_text()
    try:
        saves.snapshot_world(saves.Snapshot(
            "x", 0.0, tuple(f"Worlds/{w}.wld" for w in ("q", "b", "m", "a")), 0
        ))
        two_worlds = None
    except saves.SaveError as e:
        two_worlds = str(e)
    try:
        saves._check_idle(cfg, "take", lambda _c: {4242, 99, 7})
        running = None
    except saves.SaveError as e:
        running = str(e).replace(str(save), "<save>")

    env = {
        "TMODLOADER_ZED": "${TMODLOADER_ZED}",
        "TMODLOADER_ALPHA": "${TMODLOADER_ALPHA}",
        "TMODLOADER_MID": " ${TMODLOADER_MID} ",
        "OTHER": "${OTHER}",
    }
    published = commands.parse_published(
        "# replies: tagged\\nshot\\targ\\tregion\\nDiag\\tnoarg\\n"
        "give\\targ\\titem\\tcount\\nsay\\targ\\n"
    )
    dump = "zeta: 1\\nalpha: True\\nside: client netmode=1\\nmid: NONE\\n"
    dump += "npcs: active=2\\n  idx=1\\n  idx=0\\nplayer: 0043\\n"
    members = api.parse(
        "T.Main.rain\\tfield\\tint\\nT.B.rain\\tfield\\tint\\n"
        "T.A.rain\\tfield\\tint\\nT.Main.raining\\tfield\\tbool\\n"
        "T.Main.Go(int rain)\\tmethod\\tvoid\\n"
    )
    out = {
        "mods": [(m.name, m.enabled, m.built_here) for m in inventory.mods(save)],
        "players": [(p.file, p.name, p.difficulty) for p in inventory.players(save)],
        "manifest": manifest,
        "two_worlds": two_worlds,
        "running": running,
        "unexpanded": list(config.load(env).unexpanded),
        "commands": [published.names, published.taking_an_argument,
                     published.tagged_replies],
        "diag": [list(diag.parse(dump).items()), diag.sections(dump)],
        "unknown_field": session._unknown_field_message(
            "nope", {"zeta": 1, "alpha": 2, "side": "s", "Mid": 3}
        ),
        "pids": sorted(session.parse_pids("12 a\\r\\n7\\r\\n12 b\\r\\nx 9\\r\\n")),
        "tokens": [triggers.player_token(n) for n in
                   ("Betula_Calamity", "n43n", "\\u00c9lan Vital", "!!!")],
        "names": list(triggers.artifacts_for("Yours", "n43n").all),
        "search": [m.path for m in api.search(members, "rain")],
    }
    sys.stdout.write(json.dumps(out, indent=1, sort_keys=False))
    """
)


def _run(code: list[str], seed: str, cwd: Path) -> bytes:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONHASHSEED"}
    env["PYTHONHASHSEED"] = seed
    env["PYTHONPATH"] = str(SRC)
    done = subprocess.run(  # nosec B603 - sys.executable with fixed argv, no shell
        [sys.executable, *code],
        capture_output=True,
        cwd=cwd,
        env=env,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr.decode(errors="replace")
    return done.stdout


def test_the_hash_seed_really_varies_between_the_probe_runs(tmp_path):
    """The control for the probe below. A harness that failed to vary the
    seed - an inherited PYTHONHASHSEED, an env not passed through - would run
    the same order five times and call any set-iterating code reproducible."""
    control = [
        "-c",
        "print(list({'alpha', 'beta', 'gamma', 'delta', 'epsilon', 'zeta'}))",
    ]
    orders = {_run(control, seed, tmp_path) for seed in SEEDS}
    assert len(orders) >= 2

    # And a fixed seed is a fixed order, so the variation is the seed's.
    assert _run(control, "1", tmp_path) == _run(control, "1", tmp_path)


def test_every_caller_visible_output_is_identical_under_every_hash_seed(tmp_path):
    outputs = {}
    for seed in SEEDS:
        run = tmp_path / f"seed-{seed}"
        run.mkdir()
        outputs[seed] = _run(["-c", _PROBE, str(run), str(TESTS)], seed, run)

    assert len(set(outputs.values())) == 1, outputs
    seen = json.loads(outputs["0"])

    # Exact values, so "identical" cannot mean "identically empty".
    assert seen["mods"] == [
        ["Beta", True, False],
        ["Biomancy", False, True],
        ["CheatSheet", True, False],
        ["Zeta", True, False],
        ["alpha", True, True],
        ["omega", False, True],
    ]
    assert seen["players"] == [
        ["b", "Betula_Calamity", "classic"],
        ["n", "n43n", "classic"],
        ["t", "tst2", "classic"],
    ]
    assert json.loads(seen["manifest"]) == {
        "label": "pre",
        "taken": 1765800000.25,
        "files": [
            "Worlds/TestWorld.wld",
            "Players/b.plr",
            "Players/n.plr",
            "Players/t.plr",
        ],
        "size": 5 + 3 * 512,
    }
    assert seen["two_worlds"] == (
        "the snapshot 'x' holds more than one world (a, b, m, q); "
        "`take` never writes that."
    )
    assert seen["running"].startswith(
        "cannot take while tModLoader is running (pids [7, 99, 4242])."
    )
    assert seen["unexpanded"] == [
        ["TMODLOADER_ALPHA", "${TMODLOADER_ALPHA}"],
        ["TMODLOADER_MID", "${TMODLOADER_MID}"],
        ["TMODLOADER_ZED", "${TMODLOADER_ZED}"],
    ]
    assert seen["commands"] == [
        ["shot", "diag", "give", "say"],
        ["shot", "give", "say"],
        True,
    ]
    assert seen["diag"] == [
        [
            ["zeta", 1],
            ["alpha", True],
            ["side", "client netmode=1"],
            ["mid", None],
            ["npcs", "active=2"],
            ["player", "0043"],
        ],
        {"npcs": ["idx=1", "idx=0"]},
    ]
    assert seen["unknown_field"] == (
        "the server reports no field named 'nope', so no amount of waiting will "
        "produce one. It reports: Mid, alpha, side, zeta. Indented list bodies "
        "(`records`) are not fields and cannot be waited on."
    )
    assert seen["pids"] == [7, 12]
    assert seen["tokens"] == [
        triggers_token("Betula_Calamity", "betula-calamity"),
        triggers_token("n43n", "n43n"),
        triggers_token("\u00c9lan Vital", "lan-vital"),
        triggers_token("!!!", "player"),
    ]
    assert seen["names"] == [
        "yours-capture.trigger",
        "yours-capture.lock",
        "yours-capture.stamp",
        f"yours-capture-{seen['tokens'][1]}.txt",
        f"yours-diag-{seen['tokens'][1]}.txt",
        f"yours-hooks-{seen['tokens'][1]}.txt",
        f"yours-shot-{seen['tokens'][1]}.png",
        "yours-commands.txt",
    ]
    assert seen["search"] == [
        "T.A.rain",
        "T.B.rain",
        "T.Main.rain",
        "T.Main.raining",
        "T.Main.Go(int rain)",
    ]


def triggers_token(name: str, slug: str) -> str:
    """The token spelled out from its definition - slug, then four hex of the
    MD5 of the UTF-8 name - so the expected value is not the code's own."""
    import hashlib

    return f"{slug}-{hashlib.md5(name.encode('utf-8'), usedforsecurity=False).hexdigest()[:4]}"
