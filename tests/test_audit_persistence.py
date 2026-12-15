"""Persistence audit: files written by one run or version and read by another.

Scope: what a later call finds on disk after an earlier one was killed, edited
by hand, written by another program, or written by an older version - the
snapshot manifests and the restore record (`saves`), the capture stamp
(`session`), the mod list and the world listing (`inventory`), and the cached
API index (`api`).

REAL FILES in tmp_path throughout; nothing here starts a game or the server.

Every test that records a bug is `xfail(strict=True, raises=...)`: strict so a
fix turns it into an XPASS the suite refuses, and `raises` narrowed to the
exception the bug produces today, so a test failing for some OTHER reason is a
plain failure rather than a silently "expected" one. Each also carries its
positive control - the legitimate path succeeding - in the same test, before
the step that reproduces the bug.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from tmodloader_mcp import api, inventory, saves
from tmodloader_mcp import config as config_mod
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.session import Session
from tmodloader_mcp.triggers import artifacts_for

WORLD = "TestWorld"


def _no_pids(_cfg: config_mod.Config) -> set[int]:
    return set()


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
        world_win=rf"C:\Worlds\{WORLD}.wld",
        taskkill=Path("/taskkill"),
        tasklist=Path("/tasklist"),
        powershell=Path("/powershell"),
    )


def _write_save(cfg: config_mod.Config, version: str) -> None:
    """One whole save, every file tagged with `version`."""
    (cfg.save_dir / "Worlds" / f"{WORLD}.wld").write_bytes(f"world-{version}".encode())
    (cfg.save_dir / "Worlds" / f"{WORLD}.twld").write_bytes(f"tmod-{version}".encode())
    (cfg.save_dir / "Players" / "n43n.plr").write_bytes(f"player-{version}".encode())


def _live(cfg: config_mod.Config) -> dict[str, bytes]:
    return {
        name: (cfg.save_dir / name).read_bytes()
        for name in (
            f"Worlds/{WORLD}.wld",
            f"Worlds/{WORLD}.twld",
            "Players/n43n.plr",
        )
    }


def _save_of(version: str) -> dict[str, bytes]:
    return {
        f"Worlds/{WORLD}.wld": f"world-{version}".encode(),
        f"Worlds/{WORLD}.twld": f"tmod-{version}".encode(),
        "Players/n43n.plr": f"player-{version}".encode(),
    }


# ---- saves: a snapshot damaged on disk --------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "restore of a snapshot whose manifest lists a file missing from its "
        "directory skips that file, keeps the live one, and reports success: "
        "an old .wld beside a newer .twld"
    ),
)
def test_a_snapshot_missing_a_listed_file_is_not_restored_as_a_mixed_pair(
    tmp_path,
):
    """`take` stages and swaps precisely so that a snapshot can never hold a
    `.wld` without its `.twld` - the module calls that state "worse than no
    snapshot". `restore` reaches the same state from the other side: a
    snapshot directory that has lost one listed file (deleted by hand, a
    cleanup tool, a sync client) is restored file by file, the missing one is
    skipped by `if not source.is_file(): continue`, and the live `.twld` is
    neither overwritten nor removed (it IS in the manifest, so the removal
    pass leaves it). Only a snapshot that lost EVERY file is refused.
    """
    cfg = _cfg(tmp_path)
    _write_save(cfg, "v1")
    saves.take(cfg, "pre", pids=_no_pids)

    # POSITIVE CONTROL: the intact snapshot puts every byte back.
    _write_save(cfg, "v2")
    put = saves.restore(cfg, "pre", pids=_no_pids)
    assert put.files == (
        f"Worlds/{WORLD}.wld",
        f"Worlds/{WORLD}.twld",
        "Players/n43n.plr",
    )
    assert _live(cfg) == _save_of("v1")

    # The snapshot loses its tModLoader half; the game is played on.
    (saves.snapshot_root(cfg) / "pre" / "Worlds" / f"{WORLD}.twld").unlink()
    _write_save(cfg, "v3")

    try:
        saves.restore(cfg, "pre", pids=_no_pids)
    except saves.SaveError:
        refused = True
    else:
        refused = False

    # Today: wld is world-v1 and twld is tmod-v3, and the call succeeded.
    assert _live(cfg) == _save_of("v3"), (
        "the restore wrote part of a snapshot it could not restore whole"
    )
    assert refused


# ---- saves: which name a snapshot answers to --------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "listing labels a snapshot by the label inside its manifest, not its "
        "directory, so a copied snapshot folder lists twice under one label"
    ),
)
def test_every_listed_label_names_one_snapshot_that_read_finds(tmp_path):
    """The directory name is the address - `read`, `restore` and `forget` all
    join the label to the snapshot root - but `read` reports the label stored
    INSIDE the manifest. A snapshot folder copied by hand (the obvious way to
    keep a copy before retaking a label) is then listed under the original's
    label: two entries called `pre`, one of which no label reaches, and a
    `forget('pre')` aimed at "the duplicate" deletes the original.
    """
    cfg = _cfg(tmp_path)
    _write_save(cfg, "v1")
    saves.take(cfg, "pre", pids=_no_pids)

    # POSITIVE CONTROL: a snapshot taken normally lists under its own label.
    assert [s.label for s in saves.listing(cfg)] == ["pre"]
    assert saves.read(cfg, "pre").label == "pre"

    root = saves.snapshot_root(cfg)
    shutil.copytree(root / "pre", root / "pre-copy")

    labels = sorted(s.label for s in saves.listing(cfg))
    # Today: ["pre", "pre"].
    assert len(labels) == len(set(labels)), labels
    for label in labels:
        found = saves.read(cfg, label)
        assert found is not None and found.label == label


@pytest.mark.xfail(
    strict=True,
    raises=TypeError,
    reason=(
        "a manifest whose label is not a string is read as a snapshot, and "
        "restore of an unknown label then crashes joining the label list"
    ),
)
def test_a_manifest_with_a_non_string_label_does_not_crash_restore(tmp_path):
    """`read` promises that a manifest that cannot be trusted is reported
    absent, and catches TypeError for that - but only around the fields it
    converts (`float`, `int`, `str` per file name). `label` is taken as is, so
    `"label": null` produces `Snapshot(label=None)`, `listing` returns it, and
    the "there is no snapshot called ..." refusal in `restore` raises
    `TypeError: sequence item 0: expected str instance, NoneType found`
    instead of naming the snapshots that exist.
    """
    cfg = _cfg(tmp_path)
    _write_save(cfg, "v1")
    saves.take(cfg, "good", pids=_no_pids)
    saves.take(cfg, "bad", pids=_no_pids)

    # POSITIVE CONTROL: with both manifests intact, a typo is refused by name.
    with pytest.raises(saves.SaveError) as refused:
        saves.restore(cfg, "typo", pids=_no_pids)
    assert "there is no snapshot called 'typo'" in str(refused.value)
    assert "good" in str(refused.value) and "bad" in str(refused.value)

    manifest = saves.snapshot_root(cfg) / "bad" / saves.MANIFEST
    held = json.loads(manifest.read_text(encoding="utf-8"))
    held["label"] = None
    manifest.write_text(json.dumps(held), encoding="utf-8")

    # Either fix is right - drop the untrustworthy snapshot from the list, or
    # name it by its directory - so only what both satisfy is asserted.
    with pytest.raises(saves.SaveError) as refused:
        saves.restore(cfg, "typo", pids=_no_pids)
    assert "there is no snapshot called 'typo'" in str(refused.value)
    assert "good" in str(refused.value)


# ---- saves: what a killed run leaves behind ---------------------------------


def test_a_take_killed_between_its_renames_is_cleaned_up_by_the_next_take(
    tmp_path,
):
    """A process killed inside `take` leaves `.pre.partial` (the staged copy)
    and possibly `.pre.replaced` (the previous snapshot moved aside). Neither
    may be listed, and the next `take` of the label must replace both with
    exactly the save on disk now.
    """
    cfg = _cfg(tmp_path)
    root = saves.snapshot_root(cfg)
    for leftover in (".pre.partial", ".pre.replaced"):
        (root / leftover / "Worlds").mkdir(parents=True)
        (root / leftover / "Worlds" / f"{WORLD}.wld").write_bytes(b"stale")
        # A character since deleted from the save: carried over from the
        # leftover, it would be a file in the snapshot its manifest omits.
        (root / leftover / "Players").mkdir()
        (root / leftover / "Players" / "ghost.plr").write_bytes(b"stale")
        (root / leftover / saves.MANIFEST).write_text(
            json.dumps(
                {
                    "label": "pre",
                    "taken": 1.0,
                    "files": [f"Worlds/{WORLD}.wld"],
                    "size": 5,
                }
            )
        )

    assert saves.listing(cfg) == ()
    assert saves.read(cfg, "pre") is None

    # POSITIVE CONTROL: the next take succeeds and holds today's bytes only.
    _write_save(cfg, "v1")
    held = saves.take(cfg, "pre", pids=_no_pids)

    assert held.files == (
        f"Worlds/{WORLD}.wld",
        f"Worlds/{WORLD}.twld",
        "Players/n43n.plr",
    )
    assert held.size == len(b"world-v1") + len(b"tmod-v1") + len(b"player-v1")
    assert sorted(p.name for p in root.iterdir()) == ["pre"]
    on_disk = {
        p.relative_to(root / "pre").as_posix(): p.read_bytes()
        for p in (root / "pre").rglob("*")
        if p.is_file() and p.name != saves.MANIFEST
    }
    assert on_disk == _save_of("v1")
    assert [s.label for s in saves.listing(cfg)] == ["pre"]


def test_an_unreadable_restore_record_refuses_before_any_byte_moves(tmp_path):
    """The restore record decides whether the undo slot may be retaken, so a
    torn or hand-mangled one must stop a restore BEFORE the undo is taken or
    the save is touched - and deleting it must let the same restore through.
    """
    cfg = _cfg(tmp_path)
    _write_save(cfg, "v1")
    saves.take(cfg, "pre", pids=_no_pids)
    _write_save(cfg, "v2")

    record = saves.snapshot_root(cfg) / saves.RESTORE_STATE
    record.write_text('{"state": "mixed", "fr', encoding="utf-8")

    with pytest.raises(saves.SaveError) as refused:
        saves.restore(cfg, "pre", pids=_no_pids)
    assert "cannot be read" in str(refused.value)
    assert _live(cfg) == _save_of("v2")
    assert not (saves.snapshot_root(cfg) / saves.BEFORE_RESTORE).exists()
    assert record.read_text(encoding="utf-8") == '{"state": "mixed", "fr'

    # POSITIVE CONTROL: the record removed by hand, the same restore works.
    record.unlink()
    put = saves.restore(cfg, "pre", pids=_no_pids)
    assert put.undo == saves.BEFORE_RESTORE
    assert _live(cfg) == _save_of("v1")
    assert saves.restore_state(cfg) == {
        "state": "restored",
        "from": "pre",
        "undo": saves.BEFORE_RESTORE,
    }


def test_a_record_write_killed_before_its_rename_changes_nothing(tmp_path):
    """`_record_restore` stages to `.restore-state.json.partial`. A kill
    between that write and the rename leaves the staging file and no record:
    it must read as "no restore has run", and the next restore must write a
    whole record over it.
    """
    cfg = _cfg(tmp_path)
    _write_save(cfg, "v1")
    saves.take(cfg, "pre", pids=_no_pids)
    root = saves.snapshot_root(cfg)
    staged = root / f".{saves.RESTORE_STATE}.partial"
    staged.write_text('{"state": "mi', encoding="utf-8")

    assert saves.restore_state(cfg) is None
    assert [s.label for s in saves.listing(cfg)] == ["pre"]

    # POSITIVE CONTROL: a restore runs and its record is whole and exact.
    _write_save(cfg, "v2")
    saves.restore(cfg, "pre", pids=_no_pids)
    assert not staged.exists()
    assert json.loads((root / saves.RESTORE_STATE).read_text(encoding="utf-8")) == {
        "state": "restored",
        "from": "pre",
        "undo": saves.BEFORE_RESTORE,
        "world": WORLD,
    }


# ---- session: the capture stamp ---------------------------------------------


@pytest.mark.parametrize(
    ("text", "error"),
    [
        pytest.param("nan", ValueError, id="nan"),
        pytest.param("inf", OverflowError, id="inf"),
        pytest.param("-inf", OverflowError, id="minus-inf"),
        pytest.param("1e999", OverflowError, id="overflowing-literal"),
    ],
)
def test_a_stamp_holding_a_non_finite_number_waits_zero(text, error, request):
    """`_stamp_wait` promises ZERO "for everything doubtful", and its sibling
    `_lock_deadline` refuses NaN and infinity for exactly this reason - text
    somebody wrote by hand reaches `float()`. Here `float()` succeeds and
    `math.floor` then raises outside the `try`.
    """
    request.applymarker(
        pytest.mark.xfail(
            strict=True,
            raises=error,
            reason=(
                "_stamp_wait parses a non-finite stamp and math.floor raises "
                "instead of returning 0.0"
            ),
        )
    )
    stamp = request.getfixturevalue("tmp_path") / "biomancy-capture.stamp"

    # POSITIVE CONTROL: a finite stamp still yields the boundary wait.
    session_mod._write_stamp(stamp, 1000.25)
    assert session_mod._stamp_wait(stamp, now=1000.25) == pytest.approx(0.75)

    stamp.write_text(text, encoding="utf-8")
    assert session_mod._stamp_wait(stamp, now=1000.25) == 0.0


class _FakeCfg:
    """The Config fields `_claim_capture` touches (same shape as the one in
    `tests/test_addressing.py`)."""

    def __init__(self, root: Path, mod_name: str = "Biomancy"):
        self.root = root
        self.mod_name = mod_name
        self.artifacts = artifacts_for(mod_name)

    def artifact(self, name: str, *, server: bool) -> Path:
        return self.root / (f"server-{name}" if server else name)


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason=(
        "a capture stamp reading 'nan' makes every capture claim raise, and "
        "nothing on that path rewrites the stamp, so captures stay wedged"
    ),
)
def test_a_corrupt_stamp_does_not_wedge_every_later_capture(tmp_path):
    """Why the stamp bug is more than a crash: `_claim_capture` calls
    `_stamp_wait` under the lock, its `except BaseException` unlinks the lock
    and re-raises, and - by design - "no stamp on any of these paths". So the
    bad stamp is still there for the next capture, and the one after: every
    capture from every session sharing the save directory fails until somebody
    deletes the file by hand. `_stamp_wait`'s own docstring: "never a reason
    to refuse or to stall".
    """
    cfg = _FakeCfg(tmp_path)
    sess = Session(cfg=cfg, mode="server_client", port=1, player="n43n")
    lock = cfg.artifact(cfg.artifacts.capture_lock, server=False)
    stamp = cfg.artifact(cfg.artifacts.capture_stamp, server=False)

    # POSITIVE CONTROL: a stamp from a second long past claims at once.
    session_mod._write_stamp(stamp, 1000.0)
    remaining, note = sess._claim_capture(lock, stamp, timeout=5.0)
    assert 0 < remaining <= 5.0
    assert note is None
    assert lock.exists()
    lock.unlink()

    stamp.write_text("nan", encoding="utf-8")
    for _attempt in range(2):
        remaining, note = sess._claim_capture(lock, stamp, timeout=5.0)
        assert 0 < remaining <= 5.0
        assert note is None
        lock.unlink()


# ---- inventory: files another program wrote ---------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=inventory.InventoryError,
    reason=(
        "mods() refuses an enabled.json that starts with a UTF-8 BOM, which "
        ".NET's File.ReadAllText/StreamReader strip by default"
    ),
)
def test_an_enabled_list_saved_with_a_byte_order_mark_is_read(tmp_path):
    """`enabled.json` is tModLoader's file, and people edit it with Windows
    tools - PowerShell 5.1's `Set-Content -Encoding UTF8` and older Notepad
    both write a UTF-8 BOM. .NET's text readers detect and drop a BOM by
    default, so the game reads such a list; `mods()` reads it with
    `encoding="utf-8"`, which keeps U+FEFF, and `json.loads` rejects it
    ("Unexpected UTF-8 BOM"), so the `inventory` tool raises "is not valid
    JSON" about a mod list the game accepts.
    """
    mods = tmp_path / "Mods"
    mods.mkdir()
    (mods / "Biomancy.tmod").write_bytes(b"")
    manifest = mods / "enabled.json"
    body = b'[\r\n  "Biomancy",\r\n  "CheatSheet"\r\n]'
    expected = [
        inventory.Mod(name="Biomancy", enabled=True, built_here=True),
        inventory.Mod(name="CheatSheet", enabled=True, built_here=False),
    ]

    # POSITIVE CONTROLS: the same list without a BOM is read exactly, and a
    # list that really is broken is still refused.
    manifest.write_bytes(body)
    assert inventory.mods(tmp_path) == expected
    manifest.write_bytes(b'["Biomancy",')
    with pytest.raises(inventory.InventoryError, match="is not valid JSON"):
        inventory.mods(tmp_path)

    manifest.write_bytes(b"\xef\xbb\xbf" + body)
    assert inventory.mods(tmp_path) == expected


@pytest.mark.xfail(
    strict=True,
    raises=FileNotFoundError,
    reason=(
        "worlds() stats every *.wld in its sort key unguarded, so one world "
        "that vanishes (or dangles) mid-listing fails the whole inventory"
    ),
)
def test_a_world_that_cannot_be_stat_ed_does_not_sink_the_listing(tmp_path):
    """`captures.prune` documents and handles exactly this: a file listed by
    the directory scan can be gone by the time its mtime is read. `worlds()`
    sorts with `key=lambda p: p.stat().st_mtime`, so a world deleted from the
    game's menu between the glob and the stat - reproduced here with a
    dangling `.wld` link, which globs and cannot be stat'ed - raises
    FileNotFoundError out of `inventory`, and the players and mods it would
    also have listed are lost with it.
    """
    worlds = tmp_path / "Worlds"
    worlds.mkdir()
    (worlds / "Kept.wld").write_bytes(b"")

    # POSITIVE CONTROL: a readable world is listed.
    assert inventory.worlds(tmp_path) == [inventory.World("Kept", None)]

    (worlds / "Gone.wld").symlink_to(worlds / "deleted-target.wld")
    assert [w.name for w in inventory.worlds(tmp_path)] == ["Kept"]


# ---- api: the cached index --------------------------------------------------


def _index_cfg(tmp_path: Path, monkeypatch) -> config_mod.Config:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    cfg = _cfg(tmp_path)
    cfg.tml_dir.mkdir(parents=True)
    cfg.tml_dll.write_bytes(b"MZ-not-really-an-assembly")
    monkeypatch.setattr(api, "_dotnet", lambda: "dotnet")
    return cfg


def test_an_empty_cached_index_is_rebuilt_and_a_dead_runs_partial_ignored(
    tmp_path, monkeypatch
):
    """The cache is valid when `is_file and size > 0`. A zero-byte index (the
    file a killed in-place write leaves) must be rebuilt rather than served,
    a dead process's `.partial` must not be mistaken for the index, and an
    indexer that "succeeds" writing nothing must leave no cache behind.
    """
    cfg = _index_cfg(tmp_path, monkeypatch)
    cached = api.index_path_for(cfg)
    cached.parent.mkdir(parents=True)
    cached.write_bytes(b"")
    dead_partial = cached.with_name(f"{cached.name}.1.partial")
    dead_partial.write_text("Terraria.Main\ttype\tTerraria.Main\n")

    calls: list[list[str]] = []
    writes = {"body": ""}

    def fake_run(command: list[str], *, timeout: float, what: str) -> None:
        calls.append(command)
        if what == "indexing the API":
            Path(command[-1]).write_text(writes["body"], encoding="utf-8")

    monkeypatch.setattr(api, "_run", fake_run)

    # An indexer that writes nothing: refused, and nothing is cached.
    with pytest.raises(api.ApiError, match="wrote nothing"):
        api.ensure_index(cfg)
    assert cached.read_bytes() == b""
    assert sorted(p.name for p in cached.parent.iterdir()) == sorted(
        [cached.name, dead_partial.name]
    )

    # POSITIVE CONTROL: a real answer replaces the empty file and is served.
    body = (
        "Terraria.Main\ttype\tTerraria.Main\n"
        "Terraria.Main.raining\tfield\tSystem.Boolean\n"
    )
    writes["body"] = body
    assert api.ensure_index(cfg) == cached
    assert cached.read_text(encoding="utf-8") == body
    assert api.parse(cached.read_text(encoding="utf-8")) == [
        api.Member("Terraria.Main", "type", "Terraria.Main"),
        api.Member("Terraria.Main.raining", "field", "System.Boolean"),
    ]
    # The staging name is per process, so the dead run's file is untouched.
    assert dead_partial.exists()
    staged = [c[-1] for c in calls if c[-1].endswith(".partial")]
    assert staged and all(
        Path(s).name != dead_partial.name and not Path(s).exists() for s in staged
    )

    # Served from disk on the next call: nothing runs again.
    before = len(calls)
    assert api.ensure_index(cfg) == cached
    assert len(calls) == before
