"""Copying the save aside, and putting it back.

REAL FILES, in a tmp_path. The whole point of this module is what happens to
bytes on a disk, and a test that mocked the copying would assert that the code
calls the functions the code calls.

THE PROPERTY THAT MATTERS MOST IS THE REFUSAL. Every entry point refuses while
tModLoader is running, because a copy taken from under a live game is neither
the state before nor the state after, and a restore is overwritten by the next
autosave - it appears to work and then undoes itself. `pids` is injected so
that "a game is running" is a fact a test can state, rather than something
that needs a game.

Every refusal here is paired with a POSITIVE CONTROL in the same test: the same
call succeeding when the refused condition is absent. Without it, a snapshot
function that raised unconditionally would pass every refusal test in the file.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from tmodloader_mcp import config as config_mod
from tmodloader_mcp import saves

WORLD = "TestWorld"

IDLE: set[int] = set()
RUNNING = {4242, 99}


def _no_pids(_cfg: config_mod.Config) -> set[int]:
    return IDLE


def _busy_pids(_cfg: config_mod.Config) -> set[int]:
    return RUNNING


def _cfg(root: Path, *, world: str | None = rf"C:\Worlds\{WORLD}.wld"):
    save = root / "tModLoader"
    (save / "Worlds").mkdir(parents=True, exist_ok=True)
    (save / "Players").mkdir(parents=True, exist_ok=True)
    return config_mod.Config(
        tml_dir=root / "game",
        save_dir=save,
        mod_source=root / "src",
        mod_source_win=r"C:\src",
        mod_name="Yours",
        world_win=world,
        taskkill=Path("/taskkill"),
        tasklist=Path("/tasklist"),
        powershell=Path("/powershell"),
    )


def _populate(cfg: config_mod.Config, *, world_body: bytes = b"world-v1") -> None:
    (cfg.save_dir / "Worlds" / f"{WORLD}.wld").write_bytes(world_body)
    (cfg.save_dir / "Worlds" / f"{WORLD}.twld").write_bytes(b"tmod-v1")
    (cfg.save_dir / "Players" / "n43n.plr").write_bytes(b"player-v1")
    (cfg.save_dir / "Players" / "n43n.tplr").write_bytes(b"tplayer-v1")


# ---- what gets copied ------------------------------------------------------


def test_a_snapshot_holds_the_world_and_the_players(tmp_path):
    cfg = _cfg(tmp_path)
    _populate(cfg)

    held = saves.take(cfg, "first", pids=_no_pids)

    assert set(held.files) == {
        f"Worlds/{WORLD}.wld",
        f"Worlds/{WORLD}.twld",
        "Players/n43n.plr",
        "Players/n43n.tplr",
    }
    assert held.size > 0


def test_the_snapshot_is_a_real_copy_rather_than_a_note_about_one(tmp_path):
    cfg = _cfg(tmp_path)
    _populate(cfg)
    saves.take(cfg, "first", pids=_no_pids)

    copied = saves.snapshot_root(cfg) / "first" / "Worlds" / f"{WORLD}.wld"
    assert copied.read_bytes() == b"world-v1"


def test_backups_are_left_alone(tmp_path):
    """`.bak` is the game's own safety net.

    Restoring a stale one beside a fresh save is worse than leaving it: the
    game would then hold two disagreeing ideas of the same world, and the
    older one is the one it falls back to.
    """
    cfg = _cfg(tmp_path)
    _populate(cfg)
    (cfg.save_dir / "Worlds" / f"{WORLD}.wld.bak").write_bytes(b"stale")
    (cfg.save_dir / "Players" / "n43n.plr.bak").write_bytes(b"stale")

    held = saves.take(cfg, "first", pids=_no_pids)

    assert not any(name.endswith(".bak") for name in held.files), held.files


def test_other_worlds_are_left_alone(tmp_path):
    """One world, not the directory. Measured 41MB against 3MB on a real
    install, and a snapshot nobody can afford is a snapshot nobody takes."""
    cfg = _cfg(tmp_path)
    _populate(cfg)
    (cfg.save_dir / "Worlds" / "SomeoneElses.wld").write_bytes(b"not mine")

    held = saves.take(cfg, "first", pids=_no_pids)

    assert not any("SomeoneElses" in name for name in held.files), held.files


def test_snapshots_do_not_live_where_the_game_will_find_them(tmp_path):
    """tModLoader scans its own directories. A folder of `.wld` copies under
    `Worlds/` becomes a pile of near-identical entries in the world list."""
    cfg = _cfg(tmp_path)
    _populate(cfg)
    saves.take(cfg, "first", pids=_no_pids)

    root = saves.snapshot_root(cfg).resolve()
    assert cfg.save_dir.resolve() not in root.parents
    assert root != cfg.save_dir.resolve()


def test_the_windows_world_path_is_read_as_windows_spells_it(tmp_path):
    """A backslash path through `Path(...).name` on Linux comes back whole,
    which would look for a world named after the entire path."""
    cfg = _cfg(tmp_path, world=r"C:\Users\someone\Worlds\TestWorld.wld")
    _populate(cfg)

    held = saves.take(cfg, "first", pids=_no_pids)

    assert f"Worlds/{WORLD}.wld" in held.files


def test_a_world_that_was_never_configured_is_refused(tmp_path):
    cfg = _cfg(tmp_path, world=None)

    with pytest.raises(saves.SaveError, match="TMODLOADER_WORLD_WIN"):
        saves.take(cfg, "first", pids=_no_pids)


def test_a_save_with_nothing_in_it_is_refused_rather_than_snapshotted_empty(tmp_path):
    """An empty snapshot restores cleanly and puts back nothing, which is the
    worst of the available outcomes: it reports success."""
    cfg = _cfg(tmp_path)

    with pytest.raises(saves.SaveError, match="nothing to snapshot"):
        saves.take(cfg, "first", pids=_no_pids)

    # POSITIVE CONTROL: with files present the same call succeeds, so the
    # refusal above is about emptiness rather than about being broken.
    _populate(cfg)
    assert saves.take(cfg, "first", pids=_no_pids).files


# ---- the refusal while a game is running -----------------------------------


def test_a_snapshot_is_refused_while_the_game_is_running(tmp_path):
    cfg = _cfg(tmp_path)
    _populate(cfg)

    with pytest.raises(saves.SaveError) as refused:
        saves.take(cfg, "first", pids=_busy_pids)

    assert "4242" in str(refused.value), "the refusal does not name what is running"

    # POSITIVE CONTROL: the identical call with no game running works.
    assert saves.take(cfg, "first", pids=_no_pids).files


def test_a_restore_is_refused_while_the_game_is_running(tmp_path):
    cfg = _cfg(tmp_path)
    _populate(cfg)
    saves.take(cfg, "first", pids=_no_pids)

    with pytest.raises(saves.SaveError) as refused:
        saves.restore(cfg, "first", pids=_busy_pids)

    assert "4242" in str(refused.value)

    # POSITIVE CONTROL, in the same test.
    assert saves.restore(cfg, "first", pids=_no_pids).files


# ---- labels ----------------------------------------------------------------


@pytest.mark.parametrize(
    "label",
    [
        "../escape",
        "a/b",
        "",
        ".hidden",
        "..",
        "with space",
        "x" * 65,
        "/abs",
        "world\n",
    ],
)
def test_a_label_that_could_climb_out_of_the_folder_is_refused(tmp_path, label):
    cfg = _cfg(tmp_path)
    _populate(cfg)

    with pytest.raises(saves.SaveError):
        saves.take(cfg, label, pids=_no_pids)


def test_the_undo_label_cannot_be_taken_by_hand(tmp_path):
    """It is the one copy a restore's undo depends on."""
    cfg = _cfg(tmp_path)
    _populate(cfg)

    with pytest.raises(saves.SaveError, match="reserved"):
        saves.take(cfg, saves.BEFORE_RESTORE, pids=_no_pids)


@pytest.mark.parametrize(
    "label", ["AUTO-BEFORE-RESTORE", "Auto-Before-Restore", "restore-state.json"]
)
def test_a_reserved_name_is_refused_in_any_casing(tmp_path, label):
    """The reserved check compared case-sensitively, and the save directory is
    on NTFS, where `AUTO-BEFORE-RESTORE` IS the undo's directory. A snapshot
    named like the restore record took the record's path in the snapshot root,
    and every later restore refused because the record could not be read."""
    cfg = _cfg(tmp_path)
    _populate(cfg)

    with pytest.raises(saves.SaveError, match="reserved"):
        saves.take(cfg, label, pids=_no_pids)
    assert not (saves.snapshot_root(cfg) / label).exists()

    # POSITIVE CONTROL: an ordinary label still works, and a restore after it.
    saves.take(cfg, "auto-before-restore-2", pids=_no_pids)
    saves.restore(cfg, "auto-before-restore-2", pids=_no_pids)


def test_restoring_the_undo_by_another_casing_restores_the_undo(tmp_path):
    """On NTFS `Auto-Before-Restore` opens the undo's directory, and a restore
    under that spelling was not recognised as one: it took a fresh undo INTO
    the directory it was about to restore from."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-v1")
    saves.take(cfg, "before", pids=_no_pids)
    _populate(cfg, world_body=b"world-current")
    saves.restore(cfg, "before", pids=_no_pids)

    put = saves.restore(cfg, "Auto-Before-Restore", pids=_no_pids)

    assert put.label == saves.BEFORE_RESTORE
    assert _live_world(cfg) == b"world-current"


def test_a_second_snapshot_of_one_label_replaces_the_first(tmp_path):
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-v1")
    saves.take(cfg, "first", pids=_no_pids)

    _populate(cfg, world_body=b"world-v2")
    saves.take(cfg, "first", pids=_no_pids)

    copied = saves.snapshot_root(cfg) / "first" / "Worlds" / f"{WORLD}.wld"
    assert copied.read_bytes() == b"world-v2"


# ---- putting it back -------------------------------------------------------


def test_a_restore_puts_the_bytes_back(tmp_path):
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-v1")
    saves.take(cfg, "before", pids=_no_pids)

    _populate(cfg, world_body=b"world-RUINED")
    assert (cfg.save_dir / "Worlds" / f"{WORLD}.wld").read_bytes() == b"world-RUINED"

    saves.restore(cfg, "before", pids=_no_pids)

    assert (cfg.save_dir / "Worlds" / f"{WORLD}.wld").read_bytes() == b"world-v1"


def test_a_restore_saves_what_it_is_about_to_overwrite(tmp_path):
    """The caller may have named the wrong label. One copy makes that
    recoverable instead of final."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-v1")
    saves.take(cfg, "before", pids=_no_pids)

    _populate(cfg, world_body=b"world-current")
    put = saves.restore(cfg, "before", pids=_no_pids)

    assert put.undo == saves.BEFORE_RESTORE
    undone = saves.snapshot_root(cfg) / saves.BEFORE_RESTORE / "Worlds" / f"{WORLD}.wld"
    assert undone.read_bytes() == b"world-current"


def test_the_undo_can_actually_be_restored(tmp_path):
    """The undo snapshot is worth nothing if restoring it is refused."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-v1")
    saves.take(cfg, "before", pids=_no_pids)

    _populate(cfg, world_body=b"world-current")
    saves.restore(cfg, "before", pids=_no_pids)
    assert (cfg.save_dir / "Worlds" / f"{WORLD}.wld").read_bytes() == b"world-v1"

    saves.restore(cfg, saves.BEFORE_RESTORE, pids=_no_pids)
    assert (cfg.save_dir / "Worlds" / f"{WORLD}.wld").read_bytes() == b"world-current"


def test_restoring_a_label_that_does_not_exist_names_the_ones_that_do(tmp_path):
    cfg = _cfg(tmp_path)
    _populate(cfg)
    saves.take(cfg, "alpha", pids=_no_pids)
    saves.take(cfg, "beta", pids=_no_pids)

    with pytest.raises(saves.SaveError) as refused:
        saves.restore(cfg, "gamma", pids=_no_pids)

    assert "alpha" in str(refused.value) and "beta" in str(refused.value)


def test_a_snapshot_whose_manifest_is_unreadable_counts_as_absent(tmp_path):
    """Reported absent rather than empty, so a restore refuses instead of
    putting back nothing and reporting success."""
    cfg = _cfg(tmp_path)
    _populate(cfg)
    saves.take(cfg, "first", pids=_no_pids)
    (saves.snapshot_root(cfg) / "first" / saves.MANIFEST).write_text("{ not json")

    assert saves.read(cfg, "first") is None
    with pytest.raises(saves.SaveError):
        saves.restore(cfg, "first", pids=_no_pids)


def test_a_snapshot_emptied_behind_our_back_refuses_rather_than_reports_success(
    tmp_path,
):
    cfg = _cfg(tmp_path)
    _populate(cfg)
    saves.take(cfg, "first", pids=_no_pids)

    for stray in (saves.snapshot_root(cfg) / "first").rglob("*"):
        if stray.is_file() and stray.name != saves.MANIFEST:
            stray.unlink()

    with pytest.raises(saves.SaveError, match="none"):
        saves.restore(cfg, "first", pids=_no_pids)


# ---- listing and forgetting ------------------------------------------------


def test_snapshots_are_listed_newest_first(tmp_path):
    cfg = _cfg(tmp_path)
    _populate(cfg)

    saves.take(cfg, "older", pids=_no_pids)
    saves.take(cfg, "newer", pids=_no_pids)

    # Stamped rather than slept: the manifest is the record, and two copies of
    # a few KB can land inside one clock tick.
    manifest = saves.snapshot_root(cfg) / "older" / saves.MANIFEST
    held = json.loads(manifest.read_text())
    held["taken"] = held["taken"] - 3600
    manifest.write_text(json.dumps(held))

    assert [s.label for s in saves.listing(cfg)] == ["newer", "older"]


def test_a_partial_snapshot_is_never_listed(tmp_path):
    """Staged under a dotted name and swapped into place. A half-written
    snapshot restores cleanly and puts back a world missing its other half."""
    cfg = _cfg(tmp_path)
    _populate(cfg)
    saves.take(cfg, "first", pids=_no_pids)

    partial = saves.snapshot_root(cfg) / ".leftover.partial"
    partial.mkdir(parents=True, exist_ok=True)
    (partial / saves.MANIFEST).write_text(
        json.dumps({"label": "leftover", "taken": 0.0, "files": [], "size": 0})
    )

    assert [s.label for s in saves.listing(cfg)] == ["first"]


def test_forgetting_removes_it_and_says_what_went(tmp_path):
    cfg = _cfg(tmp_path)
    _populate(cfg)
    saves.take(cfg, "first", pids=_no_pids)

    gone = saves.forget(cfg, "first")

    assert gone is not None and gone.label == "first"
    assert saves.read(cfg, "first") is None
    assert saves.forget(cfg, "first") is None


# ---- re-taking cannot destroy both copies ----------------------------------


def test_a_failed_swap_keeps_the_old_snapshot(tmp_path, monkeypatch):
    """rmtree-then-replace had a hole exactly where this directory lives: a
    transient /mnt/c lock failing the replace AFTER the old copy was deleted,
    with the error handler then removing the staging copy too. "Take
    `pre-test` again" ended with no `pre-test` at all - old or new."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"old-state")
    saves.take(cfg, "pre-test", pids=_no_pids)

    _populate(cfg, world_body=b"new-state")

    real_replace = Path.replace
    failures = {"left": 1}

    def failing_swap(self, target):
        # The FIRST swap into the label's own directory fails and the lock
        # then clears - a momentary /mnt/c lock's actual shape. The put-back
        # of the aside copy is the beneficiary of the clearing, exactly as it
        # would be live; a lock that never clears leaves the old snapshot in
        # the aside directory, which is recoverable by hand and out of scope.
        if Path(target).name == "pre-test" and failures["left"] > 0:
            failures["left"] -= 1
            raise OSError("resource busy")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", failing_swap)
    with pytest.raises(saves.SaveError, match="pre-test"):
        saves.take(cfg, "pre-test", pids=_no_pids)
    monkeypatch.undo()

    held = saves.read(cfg, "pre-test")
    assert held is not None, "the failed re-take destroyed the old snapshot too"
    snapshot_world = saves.snapshot_root(cfg) / "pre-test" / "Worlds" / f"{WORLD}.wld"
    assert snapshot_world.read_bytes() == b"old-state", (
        "the surviving snapshot is not the one that existed before the failure"
    )


def test_retaking_a_label_replaces_it_cleanly(tmp_path):
    """POSITIVE CONTROL: the aside dance is invisible when nothing fails."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"first")
    saves.take(cfg, "again", pids=_no_pids)

    _populate(cfg, world_body=b"second")
    saves.take(cfg, "again", pids=_no_pids)

    snapshot_world = saves.snapshot_root(cfg) / "again" / "Worlds" / f"{WORLD}.wld"
    assert snapshot_world.read_bytes() == b"second"
    assert not (saves.snapshot_root(cfg) / ".again.replaced").exists()
    assert not (saves.snapshot_root(cfg) / ".again.partial").exists()


# ---- the undo swallow is narrow now -----------------------------------------


def test_a_failed_undo_refuses_the_restore_instead_of_proceeding_without_one(
    tmp_path, monkeypatch
):
    """The `except SaveError` around the automatic undo caught disk-full and
    an unwritable snapshot root along with "nothing to snapshot" - so the one
    situation where a caller most wants a refusal overwrote the live save
    with no backup, while `undo: None` claimed there was nothing to back up."""
    cfg = _cfg(tmp_path)
    _populate(cfg)
    saves.take(cfg, "known-good", pids=_no_pids)

    real_take = saves.take

    def disk_full(cfg_, label, **kwargs):
        if label == saves.BEFORE_RESTORE:
            raise saves.SaveError("could not take the snapshot: disk full")
        return real_take(cfg_, label, **kwargs)

    monkeypatch.setattr(saves, "take", disk_full)

    with pytest.raises(saves.SaveError, match="disk full"):
        saves.restore(cfg, "known-good", pids=_no_pids)


def test_an_empty_install_still_restores_with_undo_none(tmp_path):
    """POSITIVE CONTROL: the case the swallow exists for still works - a
    first restore against an empty save has nothing to undo TO, and that is
    not a reason to refuse."""
    cfg = _cfg(tmp_path)
    _populate(cfg)
    saves.take(cfg, "seed", pids=_no_pids)

    for path in (cfg.save_dir / "Worlds").iterdir():
        path.unlink()
    for path in (cfg.save_dir / "Players").iterdir():
        path.unlink()

    put = saves.restore(cfg, "seed", pids=_no_pids)

    assert put.undo is None
    assert (cfg.save_dir / "Worlds" / f"{WORLD}.wld").is_file()


# ---- restore removes what the snapshot does not hold ------------------------


def test_restore_removes_files_created_after_the_snapshot(tmp_path):
    """Copy-only restore left a `.twld` written after the snapshot beside the
    restored `.wld` - the mismatched-pair state this module's own staging
    comment calls worse than no snapshot."""
    cfg = _cfg(tmp_path)
    (cfg.save_dir / "Worlds" / f"{WORLD}.wld").write_bytes(b"world-only")
    saves.take(cfg, "before-twld", pids=_no_pids)

    (cfg.save_dir / "Worlds" / f"{WORLD}.twld").write_bytes(b"newer-tmod-half")

    put = saves.restore(cfg, "before-twld", pids=_no_pids)

    assert f"Worlds/{WORLD}.twld" in put.removed
    assert not (cfg.save_dir / "Worlds" / f"{WORLD}.twld").exists(), (
        "the restored world kept a tModLoader half from a different state"
    )
    # And the removal is as reversible as the overwrite: the undo holds it.
    undone = saves.restore(cfg, put.undo, pids=_no_pids)
    assert (cfg.save_dir / "Worlds" / f"{WORLD}.twld").read_bytes() == (
        b"newer-tmod-half"
    ), f"the undo {undone.label!r} did not bring the removed file back"


# ---- the manifest is not trusted with paths ---------------------------------


def test_a_manifest_naming_a_path_outside_the_save_is_not_a_snapshot(tmp_path):
    """`restore` joins manifest names to save_dir and COPIES there, so a
    tampered `../../x` would write outside the save directory. The same
    policy as an unreadable manifest: reported as absent, so a restore
    refuses rather than acting on it."""
    cfg = _cfg(tmp_path)
    _populate(cfg)
    saves.take(cfg, "tampered", pids=_no_pids)

    manifest = saves.snapshot_root(cfg) / "tampered" / saves.MANIFEST
    held = json.loads(manifest.read_text())
    for bad in ("../../escape.wld", "/etc/escape", "C:\\escape", "Worlds\\..\\..\\x"):
        held["files"] = [bad]
        manifest.write_text(json.dumps(held))
        assert saves.read(cfg, "tampered") is None, f"{bad!r} was trusted"

    # POSITIVE CONTROL: the untampered shape still reads.
    held["files"] = [f"Worlds/{WORLD}.wld"]
    manifest.write_text(json.dumps(held))
    assert saves.read(cfg, "tampered") is not None


# ---- the undo is latched across a failed or repeated restore ----------------


def _live_world(cfg: config_mod.Config) -> bytes:
    return (cfg.save_dir / "Worlds" / f"{WORLD}.wld").read_bytes()


def _undo_world(cfg: config_mod.Config) -> bytes:
    path = saves.snapshot_root(cfg) / saves.BEFORE_RESTORE / "Worlds" / f"{WORLD}.wld"
    return path.read_bytes()


def _fail_partway(cfg: config_mod.Config, label: str, monkeypatch) -> saves.SaveError:
    """Run `restore(label)` with the SECOND copy into the live save failing,
    the shape of a /mnt/c lock. Copies into the undo snapshot go the other way
    and succeed, as they would live."""
    real_copy2 = saves.shutil.copy2
    copies = {"into_save": 0}

    def locked_second_copy(src, dst, *args, **kwargs):
        if Path(dst).is_relative_to(cfg.save_dir):
            copies["into_save"] += 1
            if copies["into_save"] == 2:
                raise OSError("resource busy (simulated /mnt/c lock)")
        return real_copy2(src, dst, *args, **kwargs)

    monkeypatch.setattr(saves.shutil, "copy2", locked_second_copy)
    with pytest.raises(saves.SaveError, match="failed partway") as failed:
        saves.restore(cfg, label, pids=_no_pids)
    monkeypatch.undo()
    assert copies["into_save"] == 2, "the injected failure never fired"
    return failed.value


def test_retrying_a_failed_restore_keeps_the_original_in_the_undo(
    tmp_path, monkeypatch
):
    """A restore that failed partway told the caller the original was in
    `auto-before-restore` - and the natural retry re-took that slot from the
    HALF-RESTORED save, destroying the only copy of the original."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-snap")
    saves.take(cfg, "snap", pids=_no_pids)
    _populate(cfg, world_body=b"world-ORIGINAL")

    failed = _fail_partway(cfg, "snap", monkeypatch)
    assert saves.BEFORE_RESTORE in str(failed)
    # The save really is mixed: the first file came from the snapshot, the
    # rest are still the original's.
    assert _live_world(cfg) == b"world-snap"
    assert _undo_world(cfg) == b"world-ORIGINAL"

    # The retry. It must not snapshot the mixed save over the original.
    put = saves.restore(cfg, "snap", pids=_no_pids)

    assert _undo_world(cfg) == b"world-ORIGINAL", (
        "the retry overwrote the undo with the half-restored save"
    )
    assert put.undo == saves.BEFORE_RESTORE
    assert _live_world(cfg) == b"world-snap"

    # POSITIVE CONTROL: the kept undo really does put the original back.
    saves.restore(cfg, saves.BEFORE_RESTORE, pids=_no_pids)
    assert _live_world(cfg) == b"world-ORIGINAL"


def test_a_failed_restore_is_recorded_as_mixed_until_one_succeeds(
    tmp_path, monkeypatch
):
    """Nothing recorded that the live save was half one state and half
    another. The record is what the retry's latch reads, and what a caller
    listing snapshots is shown."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-snap")
    saves.take(cfg, "snap", pids=_no_pids)
    # POSITIVE CONTROL: no restore yet, no record.
    assert saves.restore_state(cfg) is None

    _fail_partway(cfg, "snap", monkeypatch)
    state = saves.restore_state(cfg)
    assert state == {"state": "mixed", "from": "snap", "undo": saves.BEFORE_RESTORE}

    saves.restore(cfg, "snap", pids=_no_pids)
    assert saves.restore_state(cfg)["state"] == "restored"


def test_a_second_restore_does_not_overwrite_the_undo_of_the_first(tmp_path):
    """Restore A then restore B: the second restore re-took the undo from A's
    state, so the save from before A was gone. A's state is still in A, byte
    for byte, so nothing on disk is unique and the existing undo is kept."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-A")
    saves.take(cfg, "A", pids=_no_pids)
    _populate(cfg, world_body=b"world-B")
    saves.take(cfg, "B", pids=_no_pids)
    _populate(cfg, world_body=b"world-ORIGINAL")

    first = saves.restore(cfg, "A", pids=_no_pids)
    assert first.undo == saves.BEFORE_RESTORE
    second = saves.restore(cfg, "B", pids=_no_pids)

    assert _live_world(cfg) == b"world-B"
    assert _undo_world(cfg) == b"world-ORIGINAL", (
        "the second restore overwrote the pre-A original in the undo"
    )
    # What B overwrote was A's state, and A holds it.
    assert second.undo == "A"
    saves.restore(cfg, second.undo, pids=_no_pids)
    assert _live_world(cfg) == b"world-A"
    saves.restore(cfg, saves.BEFORE_RESTORE, pids=_no_pids)
    assert _live_world(cfg) == b"world-ORIGINAL"


def test_a_save_changed_since_the_last_restore_gets_a_fresh_undo(tmp_path):
    """POSITIVE CONTROL for the latch: once the restored save has been played
    on it is unique, and the next restore must save it, as before."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-A")
    saves.take(cfg, "A", pids=_no_pids)
    _populate(cfg, world_body=b"world-ORIGINAL")
    saves.restore(cfg, "A", pids=_no_pids)

    _populate(cfg, world_body=b"world-PLAYED")
    put = saves.restore(cfg, "A", pids=_no_pids)

    assert put.undo == saves.BEFORE_RESTORE
    assert _undo_world(cfg) == b"world-PLAYED"


def _play(cfg: config_mod.Config) -> None:
    """What a game session leaves behind: a changed world and a NEW character,
    neither of which any snapshot holds."""
    (cfg.save_dir / "Worlds" / f"{WORLD}.wld").write_bytes(b"world-PLAYED")
    (cfg.save_dir / "Players" / "newchar.plr").write_bytes(b"NEW-CHARACTER")


def _everywhere(cfg: config_mod.Config, needle: bytes) -> list[Path]:
    """Every file under the save's parent - live save and snapshots alike -
    whose bytes contain `needle`."""
    return [
        path
        for path in cfg.save_dir.parent.rglob("*")
        if path.is_file() and needle in path.read_bytes()
    ]


def test_play_after_a_failed_restore_is_not_overwritten_with_no_copy(
    tmp_path, monkeypatch
):
    """The "mixed" record kept the old undo because the RECORD said the save
    was half-restored - nothing looked at the save. Played on in between, it
    held a world and a character that existed nowhere else, and the restore
    overwrote the one and deleted the other while reporting
    `undo_kept='mixed'`."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-snap")
    saves.take(cfg, "snap", pids=_no_pids)
    _populate(cfg, world_body=b"world-ORIGINAL")
    _fail_partway(cfg, "snap", monkeypatch)
    _play(cfg)

    with pytest.raises(saves.SaveError, match="save_snapshot") as refused:
        saves.restore(cfg, "snap", pids=_no_pids)

    assert "newchar.plr" in str(refused.value)
    assert _live_world(cfg) == b"world-PLAYED", "the played world was overwritten"
    assert (cfg.save_dir / "Players" / "newchar.plr").read_bytes() == b"NEW-CHARACTER"
    assert _undo_world(cfg) == b"world-ORIGINAL", "the original was overwritten"
    assert saves.restore_state(cfg)["state"] == "mixed"

    # POSITIVE CONTROL: once the played save is held somewhere, the restore
    # goes through, keeps the original in the undo, and the play is recoverable.
    saves.take(cfg, "played", pids=_no_pids)
    put = saves.restore(cfg, "snap", pids=_no_pids)
    assert put.undo == saves.BEFORE_RESTORE and put.undo_kept == "mixed"
    assert _live_world(cfg) == b"world-snap"
    assert _undo_world(cfg) == b"world-ORIGINAL"
    assert _everywhere(cfg, b"world-PLAYED") and _everywhere(cfg, b"NEW-CHARACTER")
    saves.restore(cfg, "played", pids=_no_pids)
    assert _live_world(cfg) == b"world-PLAYED"
    assert (cfg.save_dir / "Players" / "newchar.plr").read_bytes() == b"NEW-CHARACTER"


def test_play_after_a_failed_restore_with_nothing_to_undo_gets_a_fresh_undo(
    tmp_path, monkeypatch
):
    """When the failed restore had no undo (the install was empty), the undo
    slot protects nothing, so played-on bytes are saved into it rather than
    refused or lost."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-snap")
    saves.take(cfg, "snap", pids=_no_pids)
    for folder in ("Worlds", "Players"):
        for path in (cfg.save_dir / folder).iterdir():
            path.unlink()
    _fail_partway(cfg, "snap", monkeypatch)
    assert saves.restore_state(cfg)["undo"] is None
    _play(cfg)

    put = saves.restore(cfg, "snap", pids=_no_pids)

    assert put.undo == saves.BEFORE_RESTORE and put.undo_kept is None
    assert _undo_world(cfg) == b"world-PLAYED"
    held = saves.snapshot_root(cfg) / saves.BEFORE_RESTORE / "Players" / "newchar.plr"
    assert held.read_bytes() == b"NEW-CHARACTER"


def test_restoring_the_undo_over_a_played_save_refuses(tmp_path):
    """Putting the undo back takes no undo of its own (it cannot: it would
    overwrite the slot it reads from). That is safe while the save is what the
    last restore put back, and lost the play once the save had changed."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-A")
    saves.take(cfg, "A", pids=_no_pids)
    _populate(cfg, world_body=b"world-ORIGINAL")
    saves.restore(cfg, "A", pids=_no_pids)
    _play(cfg)

    with pytest.raises(saves.SaveError, match="save_snapshot"):
        saves.restore(cfg, saves.BEFORE_RESTORE, pids=_no_pids)

    assert _live_world(cfg) == b"world-PLAYED"
    assert (cfg.save_dir / "Players" / "newchar.plr").read_bytes() == b"NEW-CHARACTER"

    # POSITIVE CONTROL: with the play saved, undoing goes through.
    saves.take(cfg, "played", pids=_no_pids)
    saves.restore(cfg, saves.BEFORE_RESTORE, pids=_no_pids)
    assert _live_world(cfg) == b"world-ORIGINAL"
    assert not (cfg.save_dir / "Players" / "newchar.plr").exists()
    assert _everywhere(cfg, b"NEW-CHARACTER")


# ---- the world is the one named, not always the configured one --------------


def _two_worlds(cfg: config_mod.Config) -> None:
    worlds = cfg.save_dir / "Worlds"
    for stem in (WORLD, "Launched"):
        (worlds / f"{stem}.wld").write_bytes(f"{stem}-v1".encode())
        (worlds / f"{stem}.twld").write_bytes(f"{stem}-tmod-v1".encode())
    (cfg.save_dir / "Players" / "n43n.plr").write_bytes(b"player-v1")


def test_a_snapshot_and_restore_act_on_the_world_named(tmp_path):
    """`launch(world=...)` loads a world other than TMODLOADER_WORLD_WIN, and
    the save verbs only ever copied the configured one: the snapshot held the
    wrong world, and the restore "succeeded" with the launched world still
    changed by the run."""
    cfg = _cfg(tmp_path)
    _two_worlds(cfg)
    launched = cfg.save_dir / "Worlds" / "Launched.wld"

    snap = saves.take(cfg, "pre", pids=_no_pids, world=r"C:\Worlds\Launched.wld")
    assert "Worlds/Launched.wld" in snap.files
    assert f"Worlds/{WORLD}.wld" not in snap.files
    assert saves.snapshot_world(snap) == "Launched"

    launched.write_bytes(b"Launched-MUTATED-BY-THE-RUN")
    put = saves.restore(cfg, "pre", pids=_no_pids)

    assert launched.read_bytes() == b"Launched-v1"
    assert "Worlds/Launched.wld" in put.files
    # The undo is of the same world, so the restore can be undone.
    undo = saves.snapshot_root(cfg) / saves.BEFORE_RESTORE / "Worlds" / "Launched.wld"
    assert undo.read_bytes() == b"Launched-MUTATED-BY-THE-RUN"
    # POSITIVE CONTROL: the configured world was neither copied nor touched.
    assert (cfg.save_dir / "Worlds" / f"{WORLD}.wld").read_bytes() == (
        f"{WORLD}-v1".encode()
    )


def test_a_restore_leaves_a_world_its_snapshot_does_not_hold_alone(tmp_path):
    """A snapshot of world A, restored while the configuration named world B,
    put A back and then REMOVED B's `.wld` and `.twld` as files "created since
    the snapshot"."""
    cfg = _cfg(tmp_path)
    _two_worlds(cfg)
    saves.take(cfg, "of-launched", pids=_no_pids, world="Launched")

    put = saves.restore(cfg, "of-launched", pids=_no_pids)

    assert put.removed == ()
    for suffix in (".wld", ".twld"):
        assert (cfg.save_dir / "Worlds" / f"{WORLD}{suffix}").is_file(), (
            f"the configured world's {suffix} was deleted by a restore of another world"
        )

    # A restore told to act on a different world than the snapshot holds
    # refuses, and changes nothing.
    (cfg.save_dir / "Worlds" / f"{WORLD}.wld").write_bytes(b"configured-changed")
    with pytest.raises(saves.SaveError, match="holds the world 'Launched'"):
        saves.restore(cfg, "of-launched", pids=_no_pids, world=rf"C:\W\{WORLD}.wld")
    assert (cfg.save_dir / "Worlds" / f"{WORLD}.wld").read_bytes() == (
        b"configured-changed"
    )
    # POSITIVE CONTROL: naming the snapshot's own world, in any casing, works.
    saves.restore(cfg, "of-launched", pids=_no_pids, world=r"C:\W\launched.WLD")


def test_a_failed_restore_of_one_world_is_not_mistaken_for_another(
    tmp_path, monkeypatch
):
    """The "mixed" record names no world, and the undo it protects holds the
    original of the world whose restore failed. A restore of a DIFFERENT world
    read that record as its own: it either refused over the other world's
    failure, or kept the undo and reported another world's save as its undo."""
    cfg = _cfg(tmp_path)
    _two_worlds(cfg)
    saves.take(cfg, "snapA", pids=_no_pids)  # the configured world
    saves.take(cfg, "snapB", pids=_no_pids, world="Launched")
    (cfg.save_dir / "Worlds" / f"{WORLD}.wld").write_bytes(b"A-ORIGINAL")
    _fail_partway(cfg, "snapA", monkeypatch)
    (cfg.save_dir / "Worlds" / "Launched.wld").write_bytes(b"B-PLAYED")

    with pytest.raises(saves.SaveError, match="snapA") as refused:
        saves.restore(cfg, "snapB", pids=_no_pids)

    assert "TestWorld" in str(refused.value)
    assert (cfg.save_dir / "Worlds" / "Launched.wld").read_bytes() == b"B-PLAYED"
    assert _undo_world(cfg) == b"A-ORIGINAL"

    # POSITIVE CONTROL: once the failed restore of A is finished, B restores,
    # and its undo holds B, not A.
    saves.restore(cfg, "snapA", pids=_no_pids)
    put = saves.restore(cfg, "snapB", pids=_no_pids)
    assert put.undo == saves.BEFORE_RESTORE and put.undo_kept is None
    undo_b = saves.snapshot_root(cfg) / saves.BEFORE_RESTORE / "Worlds" / "Launched.wld"
    assert undo_b.read_bytes() == b"B-PLAYED"


def test_a_retaken_label_does_not_change_which_world_a_failed_restore_was_of(
    tmp_path, monkeypatch
):
    """The failed restore's world was read from the CURRENT contents of its
    snapshot label, and a label can be retaken. Retaking it under another
    world made the stuck restore look like that world's, so the undo holding
    the first world's original was kept and reported as the second's."""
    cfg = _cfg(tmp_path)
    _two_worlds(cfg)
    saves.take(cfg, "snapA", pids=_no_pids)  # the configured world
    (cfg.save_dir / "Worlds" / f"{WORLD}.wld").write_bytes(b"A-ORIGINAL")
    _fail_partway(cfg, "snapA", monkeypatch)
    saves.take(cfg, "snapA", pids=_no_pids, world="Launched")

    with pytest.raises(saves.SaveError, match="TestWorld"):
        saves.restore(cfg, "snapA", pids=_no_pids)
    assert _undo_world(cfg) == b"A-ORIGINAL"

    # POSITIVE CONTROL: put the stuck world's undo back (its half-restored
    # state saved first, since no snapshot holds it any more), and the
    # restore of the other world then goes through with an undo of its own.
    saves.take(cfg, "half", pids=_no_pids)
    saves.restore(cfg, saves.BEFORE_RESTORE, pids=_no_pids)
    assert _live_world(cfg) == b"A-ORIGINAL"
    put = saves.restore(cfg, "snapA", pids=_no_pids)
    assert put.undo == saves.BEFORE_RESTORE and put.undo_kept is None
    undo_b = saves.snapshot_root(cfg) / saves.BEFORE_RESTORE / "Worlds" / "Launched.wld"
    assert undo_b.read_bytes() == b"Launched-v1"


def test_a_snapshot_with_no_world_is_restored_in_the_configured_worlds_scope(
    tmp_path, monkeypatch
):
    """A snapshot taken before the world existed holds only characters. Its
    restore still acts on the configured world: the undo copies that world and
    the restore removes it as a file the snapshot does not hold. So the record
    names the configured world, and a failed restore of it guards that world's
    original against a restore of another world."""
    cfg = _cfg(tmp_path)
    (cfg.save_dir / "Players" / "n43n.plr").write_bytes(b"player-v1")
    (cfg.save_dir / "Players" / "n43n.tplr").write_bytes(b"tplayer-v1")
    held = saves.take(cfg, "players-only", pids=_no_pids)
    assert saves.snapshot_world(held) is None
    _two_worlds(cfg)
    (cfg.save_dir / "Worlds" / f"{WORLD}.wld").write_bytes(b"A-ORIGINAL")
    saves.take(cfg, "snapB", pids=_no_pids, world="Launched")

    _fail_partway(cfg, "players-only", monkeypatch)
    record = json.loads((saves.snapshot_root(cfg) / saves.RESTORE_STATE).read_text())
    assert record["world"] == WORLD
    assert _undo_world(cfg) == b"A-ORIGINAL"

    with pytest.raises(saves.SaveError, match=WORLD):
        saves.restore(cfg, "snapB", pids=_no_pids)
    assert _undo_world(cfg) == b"A-ORIGINAL"

    # POSITIVE CONTROL: the retry of the failed restore goes through, keeps
    # the original, and removes the world the snapshot does not hold.
    put = saves.restore(cfg, "players-only", pids=_no_pids)
    assert put.undo_kept == "mixed" and f"Worlds/{WORLD}.wld" in put.removed
    assert _undo_world(cfg) == b"A-ORIGINAL"


# ---- review of 2026-12-15: each of these failed on the code before it ------


def test_a_snapshot_root_that_cannot_be_created_is_a_save_error(tmp_path):
    """`take` wrapped every OSError in a SaveError except the one from making
    its staging directory, which ran before the `try`. A snapshot root that
    is a file (or unwritable) leaked a bare NotADirectoryError, which the
    server reports as a crash rather than as the refusal it is."""
    cfg = _cfg(tmp_path)
    _populate(cfg)
    root = saves.snapshot_root(cfg)
    root.write_bytes(b"not a directory")

    with pytest.raises(saves.SaveError, match="could not take the snapshot 'first'"):
        saves.take(cfg, "first", pids=_no_pids)
    # The same refusal reaches `restore`, whose undo is a `take`, before
    # anything on disk is overwritten.
    with pytest.raises(saves.SaveError, match="no snapshot called"):
        saves.restore(cfg, "first", pids=_no_pids)

    # POSITIVE CONTROL: with the root a directory again, the same take works.
    root.unlink()
    assert saves.take(cfg, "first", pids=_no_pids).label == "first"


def test_the_undo_holds_the_live_world_when_the_world_is_named_in_another_case(
    tmp_path,
):
    """`restore` accepts `world` in any casing (NTFS), then acted on the
    CALLER'S spelling: the undo copied `testworld.wld`, while the copy wrote
    `TestWorld.wld` from the snapshot's own file names. On a case-sensitive
    disk the undo held no world and the played world was overwritten with no
    copy; on NTFS the removal step then deleted the world it had just put
    back, as a `testworld.wld` the snapshot does not hold."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-snap")
    saves.take(cfg, "snap", pids=_no_pids)
    _populate(cfg, world_body=b"world-PLAYED")

    put = saves.restore(cfg, "snap", pids=_no_pids, world=r"C:\W\testworld.WLD")

    assert _live_world(cfg) == b"world-snap"
    undo = saves.snapshot_root(cfg) / saves.BEFORE_RESTORE / "Worlds" / f"{WORLD}.wld"
    assert undo.is_file() and undo.read_bytes() == b"world-PLAYED", (
        "the world the restore overwrote is in no snapshot"
    )
    assert put.removed == ()
    record = json.loads((saves.snapshot_root(cfg) / saves.RESTORE_STATE).read_text())
    assert record["world"] == WORLD

    # POSITIVE CONTROL: the undo puts the played world back.
    saves.restore(cfg, saves.BEFORE_RESTORE, pids=_no_pids)
    assert _live_world(cfg) == b"world-PLAYED"


def test_a_copied_snapshot_answers_to_its_own_directory_name(tmp_path):
    """`read` took the label from the manifest, not from the directory it was
    asked about. A snapshot copied or renamed by hand (`cp -r A copy-of-A`)
    was then listed under the old name, and the restore latch compared the
    save with the OLD directory: the second restore of the copy found nothing
    there, re-took the undo from what the first restore had put back, and
    the original save - in no other snapshot - was gone."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-A")
    saves.take(cfg, "A", pids=_no_pids)
    root = saves.snapshot_root(cfg)
    shutil.copytree(root / "A", root / "copy-of-A")
    saves.forget(cfg, "A")
    _populate(cfg, world_body=b"world-ORIGINAL")

    assert [s.label for s in saves.listing(cfg)] == ["copy-of-A"]
    assert saves.read(cfg, "copy-of-A").label == "copy-of-A"

    first = saves.restore(cfg, "copy-of-A", pids=_no_pids)
    assert first.undo == saves.BEFORE_RESTORE and first.undo_kept is None
    second = saves.restore(cfg, "copy-of-A", pids=_no_pids)

    assert second.undo_kept == "unchanged" and second.undo == "copy-of-A"
    assert _undo_world(cfg) == b"world-ORIGINAL", (
        "the second restore re-took the undo and destroyed the original"
    )
    # POSITIVE CONTROL: the kept undo is the original, and puts it back.
    saves.restore(cfg, saves.BEFORE_RESTORE, pids=_no_pids)
    assert _live_world(cfg) == b"world-ORIGINAL"


def _poison(cfg: config_mod.Config, label: str, manifest: str) -> None:
    held = saves.snapshot_root(cfg) / label
    held.mkdir(parents=True, exist_ok=True)
    (held / saves.MANIFEST).write_text(manifest)


_GOOD_FILES = json.dumps([f"Worlds/{WORLD}.wld"])

#: Manifests `take` never writes, each of which escaped `read`'s except
#: clause: a number JSON parses and `int`/`float` cannot hold
#: (OverflowError), or nesting deeper than the decoder recurses
#: (RecursionError).
POISONED_MANIFESTS = {
    "size-overflows-int": (
        f'{{"label": "x", "taken": 1.0, "files": {_GOOD_FILES}, "size": 1e400}}'
    ),
    "taken-overflows-float": (
        f'{{"label": "x", "taken": 1{"0" * 400}, "files": {_GOOD_FILES}, "size": 1}}'
    ),
    "nested-too-deep": "[" * 200_000 + "]" * 200_000,
}


@pytest.mark.parametrize("shape", sorted(POISONED_MANIFESTS))
def test_one_bad_manifest_does_not_break_the_listing_or_a_restore(tmp_path, shape):
    """One manifest that crashed `read` crashed `listing`, so `save_snapshots`
    failed whole - and so did EVERY restore, because the latch's `_unheld`
    lists all snapshots. The bad one now reads as absent, like any other
    manifest that cannot be trusted, and the rest are untouched."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-old")
    saves.take(cfg, "old", pids=_no_pids)
    _populate(cfg, world_body=b"world-new")
    saves.take(cfg, "new", pids=_no_pids)
    stamp = saves.snapshot_root(cfg) / "old" / saves.MANIFEST
    stamped = json.loads(stamp.read_text())
    stamped["taken"] -= 3600
    stamp.write_text(json.dumps(stamped))
    _poison(cfg, "bad", POISONED_MANIFESTS[shape])

    assert saves.read(cfg, "bad") is None
    assert [s.label for s in saves.listing(cfg)] == ["new", "old"]

    # POSITIVE CONTROL: the good snapshots still restore beside the bad one.
    saves.restore(cfg, "old", pids=_no_pids)
    assert _live_world(cfg) == b"world-old"
    with pytest.raises(saves.SaveError, match="no snapshot called 'bad'"):
        saves.restore(cfg, "bad", pids=_no_pids)


def _write_record(cfg: config_mod.Config, record: object) -> None:
    root = saves.snapshot_root(cfg)
    root.mkdir(parents=True, exist_ok=True)
    (root / saves.RESTORE_STATE).write_text(json.dumps(record))


#: Records `_record_restore` never writes. Each was returned by
#: `restore_state` as if readable, and the restore that read it next crashed
#: with a TypeError (`Path / int`) or read a manifest outside the snapshot
#: root (`../`), instead of refusing as the docstring says it does.
BAD_RECORDS = {
    "from-is-a-number": {"state": "restored", "from": 5, "undo": None},
    "from-is-null": {"state": "restored", "from": None, "undo": None},
    "undo-is-a-number": {"state": "mixed", "from": "snap", "undo": 7},
    "from-climbs-out": {"state": "restored", "from": "../../x", "undo": None},
    "undo-climbs-out": {"state": "mixed", "from": "snap", "undo": "../x"},
}


@pytest.mark.parametrize("shape", sorted(BAD_RECORDS))
def test_a_malformed_restore_record_is_refused_as_unreadable(tmp_path, shape):
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-snap")
    saves.take(cfg, "snap", pids=_no_pids)
    _populate(cfg, world_body=b"world-PLAYED")
    _write_record(cfg, BAD_RECORDS[shape])

    with pytest.raises(saves.SaveError, match="restore record"):
        saves.restore_state(cfg)
    with pytest.raises(saves.SaveError, match="restore record"):
        saves.restore(cfg, "snap", pids=_no_pids)
    assert _live_world(cfg) == b"world-PLAYED", "a refused restore wrote the save"

    # POSITIVE CONTROL: a well-formed record of the same shape is read, and
    # the restore then goes through.
    _write_record(cfg, {"state": "restored", "from": "snap", "undo": None})
    assert saves.restore_state(cfg) == {
        "state": "restored",
        "from": "snap",
        "undo": None,
    }
    saves.restore(cfg, "snap", pids=_no_pids)
    assert _live_world(cfg) == b"world-snap"


def test_a_snapshot_missing_a_file_it_lists_is_refused_untouched(tmp_path):
    """`restore` skipped a listed file that was not in the snapshot and
    reported success, so a snapshot that had lost its `.twld` put the old
    `.wld` back beside the NEWER `.twld` - the mismatched pair the module
    calls worse than no snapshot. It now refuses before anything moves."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-snap")
    saves.take(cfg, "snap", pids=_no_pids)
    (saves.snapshot_root(cfg) / "snap" / "Worlds" / f"{WORLD}.twld").unlink()
    (cfg.save_dir / "Worlds" / f"{WORLD}.wld").write_bytes(b"world-PLAYED")
    (cfg.save_dir / "Worlds" / f"{WORLD}.twld").write_bytes(b"tmod-PLAYED")

    with pytest.raises(saves.SaveError, match=rf"Worlds/{WORLD}\.twld"):
        saves.restore(cfg, "snap", pids=_no_pids)

    assert _live_world(cfg) == b"world-PLAYED"
    assert (cfg.save_dir / "Worlds" / f"{WORLD}.twld").read_bytes() == b"tmod-PLAYED"
    assert saves.restore_state(cfg) is None, "a refusal was recorded as a restore"
    assert saves.read(cfg, saves.BEFORE_RESTORE) is None

    # POSITIVE CONTROL: the same save restores from a whole snapshot.
    _populate(cfg, world_body=b"world-whole")
    saves.take(cfg, "whole", pids=_no_pids)
    (cfg.save_dir / "Worlds" / f"{WORLD}.wld").write_bytes(b"world-PLAYED")
    put = saves.restore(cfg, "whole", pids=_no_pids)
    assert len(put.files) == 4 and _live_world(cfg) == b"world-whole"


def test_a_manifest_listing_no_files_is_refused_before_the_save_is_touched(tmp_path):
    """POSITIVE PATH beside it: a snapshot of nothing cannot be restored, and
    the refusal comes before an undo is taken or the save recorded mixed."""
    cfg = _cfg(tmp_path)
    _populate(cfg)
    _poison(
        cfg,
        "empty",
        json.dumps({"label": "empty", "taken": 1.0, "files": [], "size": 0}),
    )

    with pytest.raises(saves.SaveError, match="'empty'"):
        saves.restore(cfg, "empty", pids=_no_pids)
    assert saves.restore_state(cfg) is None
    assert saves.read(cfg, saves.BEFORE_RESTORE) is None

    saves.take(cfg, "real", pids=_no_pids)
    assert saves.restore(cfg, "real", pids=_no_pids).label == "real"


def test_a_forget_that_fails_partway_says_so_and_leaves_nothing_restorable(
    tmp_path, monkeypatch
):
    """`forget` removed the directory with errors ignored and reported it
    deleted. A /mnt/c lock on one file left a snapshot behind that `read`
    still accepted - with some of its files gone, which is the half-copy a
    restore must never put back. The manifest goes first now, and a failure
    after it is a SaveError."""
    cfg = _cfg(tmp_path)
    _populate(cfg)
    saves.take(cfg, "first", pids=_no_pids)
    saves.take(cfg, "second", pids=_no_pids)

    real_unlink = os.unlink

    def locked(path, *args, **kwargs):
        if str(path).endswith(".twld"):
            raise PermissionError(13, "resource busy (simulated /mnt/c lock)")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", locked)
    with pytest.raises(saves.SaveError, match="'first'"):
        saves.forget(cfg, "first")
    monkeypatch.undo()

    assert saves.read(cfg, "first") is None, "a half-forgotten snapshot is readable"
    assert [s.label for s in saves.listing(cfg)] == ["second"]

    # POSITIVE CONTROL: an unobstructed forget removes all of it and says so.
    gone = saves.forget(cfg, "second")
    assert gone is not None and gone.label == "second"
    assert not (saves.snapshot_root(cfg) / "second").exists()


def test_a_restore_record_nested_too_deep_is_refused_as_unreadable(tmp_path):
    """The record's decode let a RecursionError through rather than the
    SaveError its docstring promises for an unreadable record."""
    cfg = _cfg(tmp_path)
    _populate(cfg)
    saves.take(cfg, "snap", pids=_no_pids)
    record = saves.snapshot_root(cfg) / saves.RESTORE_STATE
    record.write_text("[" * 200_000 + "]" * 200_000)

    with pytest.raises(saves.SaveError, match="cannot be read"):
        saves.restore_state(cfg)

    # POSITIVE CONTROL: with the record gone, the restore goes through.
    record.unlink()
    assert saves.restore(cfg, "snap", pids=_no_pids).label == "snap"


def test_a_manifest_without_a_label_is_still_not_a_snapshot(tmp_path):
    """The label is reported from the directory now, but a manifest `take`
    did not write - one with no `label` at all - is still untrustworthy."""
    cfg = _cfg(tmp_path)
    _poison(cfg, "nolabel", json.dumps({"taken": 1.0, "files": [], "size": 0}))
    assert saves.read(cfg, "nolabel") is None

    _poison(
        cfg,
        "labelled",
        json.dumps({"label": "other", "taken": 1.0, "files": [], "size": 0}),
    )
    assert saves.read(cfg, "labelled").label == "labelled"


# ---- branches the suite did not reach ---------------------------------------


def test_a_save_with_no_players_directory_snapshots_the_world_alone(tmp_path):
    cfg = _cfg(tmp_path)
    _populate(cfg)
    shutil.rmtree(cfg.save_dir / "Players")

    held = saves.take(cfg, "world-only", pids=_no_pids)

    assert set(held.files) == {f"Worlds/{WORLD}.wld", f"Worlds/{WORLD}.twld"}


def test_the_default_pid_probe_is_the_sessions(tmp_path, monkeypatch):
    """`pids` defaults to `session._tml_pids`: a running game found there
    refuses a snapshot, and none found lets it through."""
    from tmodloader_mcp import session

    cfg = _cfg(tmp_path)
    _populate(cfg)
    monkeypatch.setattr(session, "_tml_pids", lambda _cfg: {7})
    with pytest.raises(saves.SaveError, match=r"pids \[7\]"):
        saves.take(cfg, "first")

    monkeypatch.setattr(session, "_tml_pids", lambda _cfg: set())
    assert saves.take(cfg, "first").label == "first"


def test_a_failed_first_take_leaves_nothing_behind(tmp_path, monkeypatch):
    """With no earlier snapshot of the label there is nothing to put back,
    and neither the staging copy nor a half-snapshot is left."""
    cfg = _cfg(tmp_path)
    _populate(cfg)
    real_replace = Path.replace

    def failing_swap(self, target):
        if Path(target).name == "fresh":
            raise OSError("resource busy")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", failing_swap)
    with pytest.raises(saves.SaveError, match="could not take the snapshot 'fresh'"):
        saves.take(cfg, "fresh", pids=_no_pids)
    monkeypatch.undo()

    root = saves.snapshot_root(cfg)
    assert sorted(p.name for p in root.iterdir()) == []
    assert saves.take(cfg, "fresh", pids=_no_pids).label == "fresh"


def test_a_restore_record_with_an_unknown_state_is_refused(tmp_path):
    cfg = _cfg(tmp_path)
    _populate(cfg)
    saves.take(cfg, "snap", pids=_no_pids)
    _write_record(cfg, {"state": "halfway", "from": "snap", "undo": None})

    with pytest.raises(saves.SaveError, match="unknown state"):
        saves.restore(cfg, "snap", pids=_no_pids)

    _write_record(cfg, {"state": "restored", "from": "snap", "undo": None})
    assert saves.restore(cfg, "snap", pids=_no_pids).label == "snap"


def test_a_restore_that_cannot_record_itself_moves_nothing(tmp_path):
    """The "mixed" record is written before the first byte moves. If it
    cannot be written, the restore refuses there, with the save untouched."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-snap")
    saves.take(cfg, "snap", pids=_no_pids)
    _populate(cfg, world_body=b"world-PLAYED")
    blocker = saves.snapshot_root(cfg) / f".{saves.RESTORE_STATE}.partial"
    blocker.mkdir()

    with pytest.raises(saves.SaveError, match="could not record the restore"):
        saves.restore(cfg, "snap", pids=_no_pids)
    assert _live_world(cfg) == b"world-PLAYED"

    blocker.rmdir()
    saves.restore(cfg, "snap", pids=_no_pids)
    assert _live_world(cfg) == b"world-snap"


def test_a_last_restore_whose_snapshot_lost_a_file_does_not_latch(tmp_path):
    """The "unchanged" latch compares the save with the snapshot the last
    restore put back. If that snapshot can no longer be read whole, the save
    is not provably held there, so a fresh undo is taken of it."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-X")
    saves.take(cfg, "X", pids=_no_pids)
    _populate(cfg, world_body=b"world-Y")
    saves.take(cfg, "Y", pids=_no_pids)
    saves.restore(cfg, "X", pids=_no_pids)
    (saves.snapshot_root(cfg) / "X" / "Worlds" / f"{WORLD}.twld").unlink()

    put = saves.restore(cfg, "Y", pids=_no_pids)

    assert put.undo == saves.BEFORE_RESTORE and put.undo_kept is None
    assert _undo_world(cfg) == b"world-X"


def test_a_comparison_that_fails_refuses_rather_than_guesses(tmp_path, monkeypatch):
    """Restoring the undo is safe only if nothing on disk is lost by it. A
    comparison that cannot be made is not evidence either way."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-snap")
    saves.take(cfg, "snap", pids=_no_pids)
    _populate(cfg, world_body=b"world-ORIGINAL")
    saves.restore(cfg, "snap", pids=_no_pids)

    def unreadable(*_args, **_kwargs):
        raise PermissionError(13, "locked")

    monkeypatch.setattr(saves.filecmp, "cmp", unreadable)
    with pytest.raises(saves.SaveError, match="could not compare"):
        saves.restore(cfg, saves.BEFORE_RESTORE, pids=_no_pids)
    assert _live_world(cfg) == b"world-snap"
    monkeypatch.undo()

    saves.restore(cfg, saves.BEFORE_RESTORE, pids=_no_pids)
    assert _live_world(cfg) == b"world-ORIGINAL"


@pytest.mark.parametrize("through", ["undo", "from"])
def test_a_record_from_before_worlds_were_recorded_finds_its_world(
    tmp_path, monkeypatch, through
):
    """A "mixed" record with no `world` key reads the world from its undo,
    then from the snapshot it restored, and still guards that world's
    original against a restore of another world."""
    cfg = _cfg(tmp_path)
    _two_worlds(cfg)
    saves.take(cfg, "snapA", pids=_no_pids)
    saves.take(cfg, "snapB", pids=_no_pids, world="Launched")
    _fail_partway(cfg, "snapA", monkeypatch)
    record = saves.snapshot_root(cfg) / saves.RESTORE_STATE
    legacy = json.loads(record.read_text())
    del legacy["world"]
    if through == "from":
        # The undo is unreadable, so only the snapshot it restored is left
        # to say which world this was.
        (saves.snapshot_root(cfg) / saves.BEFORE_RESTORE / saves.MANIFEST).unlink()
        legacy["undo"] = None
    record.write_text(json.dumps(legacy))

    if through == "undo":
        with pytest.raises(saves.SaveError, match=WORLD):
            saves.restore(cfg, "snapB", pids=_no_pids)
    else:
        # No original to protect: the other world restores with its own undo.
        put = saves.restore(cfg, "snapB", pids=_no_pids)
        assert put.undo == saves.BEFORE_RESTORE and put.undo_kept is None

    # POSITIVE CONTROL: the stuck world's own retry goes through.
    put = saves.restore(cfg, "snapA", pids=_no_pids)
    assert put.label == "snapA"


def test_a_stuck_restore_of_another_world_with_no_undo_does_not_block(tmp_path):
    """The record is about another world but holds no original to protect,
    so this world's restore takes its own undo as usual."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-snap")
    saves.take(cfg, "snap", pids=_no_pids)
    _populate(cfg, world_body=b"world-PLAYED")
    _write_record(
        cfg, {"state": "mixed", "from": "gone", "undo": None, "world": "Elsewhere"}
    )

    put = saves.restore(cfg, "snap", pids=_no_pids)

    assert put.undo == saves.BEFORE_RESTORE and put.undo_kept is None
    assert _undo_world(cfg) == b"world-PLAYED"


def test_a_file_the_restore_cannot_remove_is_reported(tmp_path, monkeypatch):
    """The snapshot predates the `.twld`, so the restore removes it; a lock
    on it is a SaveError naming the file, and the retry finishes the job."""
    cfg = _cfg(tmp_path)
    (cfg.save_dir / "Worlds" / f"{WORLD}.wld").write_bytes(b"world-snap")
    saves.take(cfg, "vanilla", pids=_no_pids)
    _populate(cfg, world_body=b"world-PLAYED")
    twld = cfg.save_dir / "Worlds" / f"{WORLD}.twld"
    real_unlink = Path.unlink

    def locked(self, *args, **kwargs):
        if self == twld:
            raise PermissionError(13, "locked")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", locked)
    with pytest.raises(saves.SaveError, match=rf"could not\s+remove Worlds/{WORLD}"):
        saves.restore(cfg, "vanilla", pids=_no_pids)
    monkeypatch.undo()
    assert saves.restore_state(cfg)["state"] == "mixed"

    put = saves.restore(cfg, "vanilla", pids=_no_pids)
    assert f"Worlds/{WORLD}.twld" in put.removed and not twld.exists()


def test_a_record_naming_no_world_anywhere_is_taken_as_this_worlds(tmp_path):
    """A legacy record whose undo and snapshot are both gone says nothing of
    its world. It is then read as this world's, and with no original left to
    protect the restore takes its own undo."""
    cfg = _cfg(tmp_path)
    _populate(cfg, world_body=b"world-snap")
    saves.take(cfg, "snap", pids=_no_pids)
    _populate(cfg, world_body=b"world-PLAYED")
    _write_record(cfg, {"state": "mixed", "from": "gone", "undo": None})

    put = saves.restore(cfg, "snap", pids=_no_pids)

    assert put.undo == saves.BEFORE_RESTORE and put.undo_kept is None
    assert _undo_world(cfg) == b"world-PLAYED"
