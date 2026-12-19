"""Copy the save aside, and put it back.

WHY THIS EXISTS, stated more carefully than it first was. The claim this module
was built on — that ordinary runs quietly accumulate changes in the save — is
NOT TRUE as the harness stops a game today, and it was worth measuring rather
than assuming.

MEASURED 2026-08-17: a session launched, told to place tiles and to `give` an
item, then ended with `stop()`, wrote NEITHER the world file NOR the character
file. Both were byte-identical afterwards, and the world's mtime was six days
old. `stop` force-kills through taskkill, and a killed Terraria saves nothing.
So the ordinary short run is already safe, by accident rather than by design.

What is NOT safe, and is what this is for:

  - A LONG run. A dedicated server autosaves on its own schedule, so a session
    that outlives that interval writes the world without being asked.
  - A GRACEFUL exit, now or after any future change to how `stop` works. The
    safety above is a property of force-killing, which is an implementation
    detail nobody promised to keep.
  - Pointing the destructive verbs at a world somebody CARES about. `settile`
    and `cleartile` are the first verbs here that can ruin a build, and
    "probably nothing was saved" is not the assurance you want then.

The failure class is still the one worth naming: damage that is invisible when
it happens and only shows up as a later measurement nobody doubts. What changed
is the honest scope of it.

HARNESS-SIDE ON PURPOSE. The mod cannot do this. A running game holds the world
in memory and writes it out on its own schedule, so a save copied from inside
the process is a copy of something mid-flight. Copying files while nothing has
them open is the only version of this that is honest, which is why every entry
point here refuses while a tModLoader process exists.

WHAT IS COPIED: one world's `.wld` and `.twld` (the configured world unless
the caller names another; a restore acts on the world its snapshot holds), and
every `.plr` and `.tplr`. Not `.bak` files - those are the game's own safety
net and restoring a stale one alongside a fresh save is worse than leaving it.
Not the whole Worlds directory either: that measured 41MB here against 3MB for
one world, and a snapshot nobody can afford to take is a snapshot nobody takes.
"""

from __future__ import annotations

import contextlib
import fcntl
import filecmp
import json
import math
import os
import re
import shutil
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .config import Config

#: What a label may be. Deliberately narrow: a label becomes a DIRECTORY NAME,
#: so anything that could climb out of the snapshot root - a slash, a `..`, a
#: leading dot - is refused rather than sanitised. Sanitising silently maps two
#: labels onto one directory, and the second `take` would overwrite the first.
_LABEL = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")

#: Taken automatically by `restore` before it overwrites anything, so a restore
#: is itself reversible. Reserved: a caller may not take this name, or the
#: undo would be the thing that destroyed the state it was meant to undo.
BEFORE_RESTORE = "auto-before-restore"

MANIFEST = "snapshot.json"

#: What the last restore left on disk, in the snapshot root beside the
#: snapshots (a FILE, so `listing` never mistakes it for one). Written as
#: "mixed" before a restore touches the save and as "restored" once it has
#: finished, so a restore that dies partway - a /mnt/c lock, a kill - is on
#: record as having left half of one state and half of another.
RESTORE_STATE = "restore-state.json"

#: Names a label may not take, compared CASE-INSENSITIVELY: the save directory
#: is on NTFS, where `AUTO-BEFORE-RESTORE` opens the undo's own directory.
#: The undo may still be named to restore or forget it; the restore record is
#: a file in the snapshot root, so a snapshot of that name would take its path.
_RESERVED = (BEFORE_RESTORE,)
_NEVER = (RESTORE_STATE,)


class SaveError(RuntimeError):
    """A snapshot could not be taken or put back, and why."""


class NothingToSnapshot(SaveError):
    """The save directory holds no world or player files to copy.

    A SUBCLASS because one caller must tell it apart: `restore` swallows this
    when taking its automatic undo - an empty install has nothing to undo TO,
    and refusing the restore over that would be wrong - and used to swallow
    its parent instead, which also covered disk-full and an unwritable
    snapshot root. The restore then overwrote the live save with no backup
    while `undo: None` claimed there had been nothing to back up: the one
    situation where a caller most wants a refusal, answered with a silent
    loss of the safety copy.
    """


@dataclass(frozen=True)
class Snapshot:
    """One saved copy, and what is in it."""

    label: str
    #: Epoch seconds, from the machine that took it.
    taken: float
    #: Names relative to the snapshot directory, in the order they were copied.
    files: tuple[str, ...]
    size: int

    @property
    def age(self) -> float:
        return max(0.0, time.time() - self.taken)


@dataclass(frozen=True)
class Restored:
    """What a restore put back."""

    label: str
    files: tuple[str, ...]
    size: int
    #: The label of the automatic snapshot taken before overwriting, so the
    #: restore can itself be undone. None only when there was nothing to save.
    undo: str | None
    #: Files in the snapshot's SCOPE that existed on disk and not in the
    #: snapshot, deleted so the restored state is the recorded state - see
    #: `restore` for the mismatched-pair failure this closes. They are in the
    #: undo snapshot, so removal is as reversible as the overwrite beside it.
    removed: tuple[str, ...] = ()
    #: Why `undo` was KEPT rather than taken afresh: "mixed" (the last
    #: restore failed partway, so the save on disk was half-restored and the
    #: existing undo holds the original) or "unchanged" (the save was byte for
    #: byte the snapshot the last restore put back, so that snapshot is the
    #: undo). None when a fresh undo was taken.
    undo_kept: str | None = None


def snapshot_root(cfg: Config) -> Path:
    """Where snapshots live: beside the harness's own state, not in the game.

    NOT inside `save_dir`. tModLoader scans its own directories, and a folder
    full of `.wld` copies under `Worlds/` would show up in the game's world
    list as a pile of near-identical entries somebody then has to tell apart.
    """
    return cfg.save_dir.parent / ".tmodloader-mcp-snapshots"


def world_stem(world: str) -> str:
    """A world's name, with no extension and no directory.

    `world` is a WINDOWS path or a bare name, so the separator is a backslash
    and `Path(...).name` on Linux would return the whole string unchanged - the
    kind of quiet wrong answer that produces a snapshot of nothing.
    """
    name = world.replace("\\", "/").rsplit("/", 1)[-1]
    stem = name[: -len(".wld")] if name.casefold().endswith(".wld") else name
    if not stem:
        raise SaveError(f"{world!r} does not name a world")
    return stem


def _world_stem(cfg: Config, world: str | None = None) -> str:
    """The world to act on: `world` when the caller names one, else the
    configured world (TMODLOADER_WORLD_WIN)."""
    if world is None:
        if not cfg.world_win:
            raise SaveError(
                "no world is configured, so there is nothing to snapshot. Set "
                "TMODLOADER_WORLD_WIN to the world this session drives, or "
                "name the world."
            )
        world = cfg.world_win
    return world_stem(world)


def snapshot_world(held: Snapshot) -> str | None:
    """The name of the world `held` holds, or None if it holds no world file.

    Read from the file names, which `take` writes as `Worlds/<name>.wld` and
    `.twld`, so snapshots taken before the world was recorded answer too.
    """
    stems = set()
    for name in held.files:
        if not name.startswith("Worlds/"):
            continue
        rest = name[len("Worlds/") :]
        for suffix in (".twld", ".wld"):
            if rest.endswith(suffix):
                stems.add(rest[: -len(suffix)])
                break
    if len(stems) > 1:
        raise SaveError(
            f"the snapshot {held.label!r} holds more than one world "
            f"({', '.join(sorted(stems))}); `take` never writes that."
        )
    return stems.pop() if stems else None


def _sources(cfg: Config, world: str | None = None) -> list[tuple[Path, str]]:
    """Every file worth copying, as (path on disk, name inside the snapshot).

    Returned even when a file does not exist yet - the caller reports what it
    actually found, so a world that has never been saved is visible as an
    absence rather than as a snapshot that silently holds less than it claims.
    """
    stem = _world_stem(cfg, world)
    worlds = cfg.save_dir / "Worlds"
    players = cfg.save_dir / "Players"

    found: list[tuple[Path, str]] = []
    for suffix in (".wld", ".twld"):
        found.append((worlds / f"{stem}{suffix}", f"Worlds/{stem}{suffix}"))

    if players.is_dir():
        for path in sorted(players.iterdir()):
            if path.is_file() and path.suffix in (".plr", ".tplr"):
                found.append((path, f"Players/{path.name}"))

    return found


def _is_label(value: object) -> bool:
    """Whether `value` has the shape of a label `_check_label` would pass."""
    return isinstance(value, str) and _LABEL.match(value) is not None


def _check_label(label: str, *, reserved_ok: bool = False) -> str:
    """`label` if it is usable, spelled as this module spells a reserved name."""
    if not _LABEL.match(label or ""):
        raise SaveError(
            f"{label!r} is not a usable label. Letters, digits, dot, dash and "
            "underscore, starting with a letter or digit, up to 64 characters "
            "- a label becomes a directory name, so anything that could climb "
            "out of the snapshot folder is refused rather than rewritten."
        )

    folded = label.casefold()
    for name in _NEVER:
        if folded == name.casefold():
            raise SaveError(
                f"{label!r} is reserved: the restore record is kept under that "
                "name beside the snapshots."
            )
    for name in _RESERVED:
        if folded == name.casefold():
            if not reserved_ok:
                raise SaveError(
                    f"{label!r} is reserved: `restore` writes {name!r} "
                    "automatically so that a restore can be undone. Taking it "
                    "by hand would overwrite the one copy that undo depends on."
                )
            return name

    return label


def _check_idle(cfg: Config, doing: str, pids: Callable[[Config], set[int]]) -> None:
    """Refuse while a game is running, naming what is running.

    A running tModLoader holds the world in memory and writes it out on its
    own schedule. Copying then yields a file that is neither the state before
    nor the state after; restoring then is overwritten the next time the game
    saves, so it appears to work and then undoes itself - the same failure the
    mutating verbs refuse a client for.
    """
    live = pids(cfg)
    if live:
        raise SaveError(
            f"cannot {doing} while tModLoader is running (pids "
            f"{sorted(live)}). A running game owns these files: a copy taken "
            "now is mid-write, and a restore is overwritten by the next save. "
            "Stop the session first."
        )


def _default_pids(cfg: Config) -> set[int]:
    # Imported here rather than at module scope: session imports a good deal of
    # the package, and this module is also used by tests that want neither.
    from .session import _tml_pids

    return _tml_pids(cfg)


def _lock(fd: int) -> bool:
    """Take `fd`'s exclusive lock, or False if another holder has it.

    flock, not a marker file: the kernel drops it when its holder dies, so a
    leftover from a killed writer reads as free with nothing to clean up, and
    it is held per open file, so two threads of one server (or one call made
    from inside another) exclude each other as two processes do. Taken on a
    DIRECTORY here, which every Linux filesystem locks in the kernel itself.
    """
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _claim_staging(staging: Path, label: str) -> int:
    """Own `staging` for one take of `label`, emptied, and return the fd that
    holds it. Released by closing the fd.

    ONE TAKE OF A LABEL AT A TIME. Every take of a label stages under this one
    name, so a second take that cleared it while the first was between files
    removed the first's copies, and the first then published a manifest
    listing files its snapshot did not hold - the mismatched pair the staging
    exists to prevent. The name stays fixed so that a killed take's leftover
    is found and replaced by the next take; the lock is what tells that
    leftover from a take still running.
    """
    staging.mkdir(parents=True, exist_ok=True)
    fd = os.open(staging, os.O_RDONLY | os.O_DIRECTORY)
    try:
        # Still this name once locked: a take finishing in between renames
        # its staging into place, and the lock would then be on its snapshot.
        # A take failing in between removes it, which is the same answer.
        try:
            still = _lock(fd) and os.path.samestat(os.fstat(fd), os.stat(staging))
        except FileNotFoundError:
            still = False
        if not still:
            raise SaveError(
                f"another take of {label!r} is in progress, so this one was "
                "refused rather than mixed into it. Take it again once that "
                "one has finished."
            )
        for leftover in staging.iterdir():
            if leftover.is_dir() and not leftover.is_symlink():
                shutil.rmtree(leftover)
            else:
                leftover.unlink()
    except BaseException:
        os.close(fd)
        raise
    return fd


def take(
    cfg: Config,
    label: str,
    *,
    pids: Callable[[Config], set[int]] = _default_pids,
    reserved_ok: bool = False,
    world: str | None = None,
) -> Snapshot:
    """Copy the save aside under `label`, replacing any snapshot of that name.

    `world` names the world to copy (a Windows path or a bare name); the
    configured one when it is None.
    """
    label = _check_label(label, reserved_ok=reserved_ok)
    _check_idle(cfg, f"take the snapshot {label!r}", pids)

    into = snapshot_root(cfg) / label
    staging = snapshot_root(cfg) / f".{label}.partial"

    # Staged, then swapped. A snapshot half-written when something goes wrong
    # is worse than no snapshot: it restores cleanly and puts back a world
    # missing its tModLoader half.
    copied: list[str] = []
    size = 0
    try:
        # An unwritable or misplaced snapshot root is a failure to take the
        # snapshot like any other, not a bare OSError.
        held = _claim_staging(staging, label)
    except OSError as failed:
        raise SaveError(f"could not take the snapshot {label!r}: {failed}") from failed
    try:
        for source, name in _sources(cfg, world):
            if not source.is_file():
                continue
            target = staging / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            copied.append(name)
            size += target.stat().st_size

        if not copied:
            raise NothingToSnapshot(
                f"nothing to snapshot: no world or player files were found "
                f"under {cfg.save_dir}. Expected "
                f"Worlds/{_world_stem(cfg, world)}.wld."
            )

        taken = time.time()
        (staging / MANIFEST).write_text(
            json.dumps(
                {"label": label, "taken": taken, "files": copied, "size": size},
                indent=2,
            )
            + "\n"
        )

        # THE OLD SNAPSHOT IS MOVED ASIDE, NOT DELETED, until the new one is
        # in place. rmtree-then-replace had a hole exactly where this
        # directory lives: `replace` can fail on a transient /mnt/c lock (the
        # failure mode config.py documents as real here), and the error
        # handler below then also removed the staging copy - so re-taking a
        # snapshot destroyed BOTH the old one and the new one, and "take
        # `pre-test` again" ended with no `pre-test` at all. A rename is one
        # directory entry either way; the aside copy is restored on failure
        # and only deleted once the swap has actually happened.
        #
        # PUT BACK ON ANY EXCEPTION, not only OSError: an interrupt landing on
        # the swap skipped the put-back, leaving the old snapshot hidden under
        # its dotted name - unlisted, unrestorable, and deleted first thing by
        # the next take of the label.
        #
        # DECIDED FROM THE DISK, not from a flag set after the rename: an
        # interrupt between the rename returning and the flag's store skipped
        # the put-back with the old snapshot already aside. That is exact only
        # if nothing else can be at `aside`, so a leftover there (a killed
        # take's) is removed STRICTLY first - a failure refuses the take with
        # nothing moved, rather than leaving a stale copy to be put back.
        aside = snapshot_root(cfg) / f".{label}.replaced"
        with contextlib.suppress(FileNotFoundError):
            shutil.rmtree(aside)
        try:
            if into.is_dir():
                into.replace(aside)
            staging.replace(into)
        except BaseException:
            if aside.is_dir() and not into.exists():
                with contextlib.suppress(OSError):
                    aside.replace(into)
            raise

        shutil.rmtree(aside, ignore_errors=True)
    except BaseException as failed:
        # Removed while still held, so no other take's staging is touched.
        shutil.rmtree(staging, ignore_errors=True)
        if isinstance(failed, OSError):
            raise SaveError(
                f"could not take the snapshot {label!r}: {failed}"
            ) from failed
        raise
    finally:
        os.close(held)

    return Snapshot(label=label, taken=taken, files=tuple(copied), size=size)


def _name_is_contained(name: str) -> bool:
    """Whether a manifest file name stays inside the directories it is joined
    to. `take` only ever writes `Worlds/x` and `Players/x`, so anything that
    could climb - a leading separator, a drive letter, a `..` segment, a
    backslash that Windows would read as one - is a manifest somebody edited,
    not one this module wrote."""
    if not name or name.startswith(("/", "\\")) or "\\" in name:
        return False
    if re.match(r"^[A-Za-z]:", name):
        return False
    return ".." not in name.split("/")


def read(cfg: Config, label: str) -> Snapshot | None:
    """One snapshot as recorded, or None if there is no such label.

    The label is the DIRECTORY'S, not the one written in the manifest: every
    caller joins it back onto the snapshot root, so a snapshot copied or
    renamed by hand must answer to the name it is found under, or the latch
    compares the save with a directory that is not this snapshot.
    """
    manifest = snapshot_root(cfg) / label / MANIFEST
    if not manifest.is_file():
        return None

    try:
        held = json.loads(manifest.read_text(encoding="utf-8"))
        if "label" not in held:  # still required: `take` always writes it
            raise KeyError("label")
        found = Snapshot(
            label=label,
            taken=float(held["taken"]),
            files=tuple(str(name) for name in held["files"]),
            size=int(held["size"]),
        )
        # `take` writes a clock reading. NaN (`NaN` or "nan" in the JSON)
        # compares false with everything, so one such manifest stopped
        # `listing` from ordering the snapshots around it.
        if not math.isfinite(found.taken):
            raise ValueError(f"taken is {found.taken}")
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        # A manifest that cannot be read means a snapshot that cannot be
        # trusted. Reported as absent rather than as an empty one, so a
        # restore refuses instead of putting back nothing. OverflowError (a
        # number JSON holds and int/float do not) and RecursionError (nesting
        # deeper than the decoder recurses) are the same unreadability: let
        # through, one such manifest broke `listing` and so every restore.
        return None

    # A name that escapes its directory is the same untrustworthiness in a
    # sharper shape: `restore` joins these to save_dir and COPIES there, so a
    # tampered `../../x` would write outside the save. `captures` refuses this
    # class structurally, and a reader with a weaker rule than the writer
    # beside it is how that guarantee erodes.
    if not all(_name_is_contained(name) for name in found.files):
        return None

    return found


def listing(cfg: Config) -> tuple[Snapshot, ...]:
    """Every readable snapshot, newest first."""
    root = snapshot_root(cfg)
    if not root.is_dir():
        return ()

    held = []
    for path in root.iterdir():
        if path.is_dir() and not path.name.startswith("."):
            found = read(cfg, path.name)
            if found is not None:
                held.append(found)

    # Ties broken by label: two takes can land in one clock tick, and the
    # order (which `restore`'s refusal also names) must not be whatever order
    # the directory happens to enumerate in.
    return tuple(sorted(held, key=lambda s: (-s.taken, s.label)))


def restore_state(cfg: Config) -> dict | None:
    """What the last restore left on disk, or None if none has run.

    `{"state": "mixed" | "restored", "from": label, "undo": label | None}`,
    where `undo` names the snapshot holding a whole save from before that
    restore. An unreadable record RAISES: it is what decides whether the next
    restore may overwrite the undo, and guessing there is the bug it fixes.
    """
    record = _read_record(cfg)
    if record is None:
        return None
    return {key: record[key] for key in ("state", "from", "undo")}


def _read_record(cfg: Config) -> dict | None:
    """`restore_state` plus the `world` the record names, when it names one
    (records written before the world was recorded do not)."""
    path = snapshot_root(cfg) / RESTORE_STATE
    if not path.is_file():
        return None
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
        state = {"state": held["state"], "from": held["from"], "undo": held["undo"]}
        world = held.get("world")
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as failed:
        raise SaveError(
            f"the restore record {path} cannot be read ({failed}). It says "
            "whether the save on disk is half-restored, so nothing is restored "
            "until it is fixed or deleted by hand."
        ) from failed
    if state["state"] not in ("mixed", "restored"):
        raise SaveError(f"the restore record {path} holds an unknown state: {held!r}")
    # The labels are read back as snapshot directories (`read`, `_live_matches`),
    # so a record naming something `_record_restore` never writes - a number, a
    # null `from`, a `../` - is as unreadable as broken JSON: it crashed the
    # next restore with a TypeError, or read a manifest outside the root.
    if not _is_label(state["from"]) or not (
        state["undo"] is None or _is_label(state["undo"])
    ):
        raise SaveError(
            f"the restore record {path} names a snapshot no restore writes: "
            f"{held!r}. Nothing is restored until it is fixed or deleted by hand."
        )
    state["world"] = world if isinstance(world, str) and world else None
    return state


def _record_restore(
    cfg: Config, state: str, label: str, undo: str | None, world: str
) -> None:
    root = snapshot_root(cfg)
    # `world` is recorded rather than looked up later from `label`: a label
    # can be retaken under another world while this record still names it.
    record = {"state": state, "from": label, "undo": undo, "world": world}
    try:
        root.mkdir(parents=True, exist_ok=True)
        held = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            # ONE STAGING FILE PER WRITE IN FLIGHT. Every write staged under
            # one name, so a restore recording itself while another did lost
            # its staging file to the other's rename, and refused after it
            # had already re-taken the undo. The fixed name goes to whoever
            # holds the root's lock - so a killed writer's leftover is
            # overwritten and renamed away by the next - and a write that
            # overlaps it stages under a name of its own.
            if _lock(held):
                staging = root / f".{RESTORE_STATE}.partial"
            else:
                staging = root / f".{RESTORE_STATE}.{uuid.uuid4().hex[:12]}.partial"
            try:
                staging.write_text(json.dumps(record, indent=2) + "\n")
                staging.replace(root / RESTORE_STATE)
            except BaseException:
                # Only ever this write's own staging file: a directory in
                # the way is not one, and is left for whoever put it there.
                with contextlib.suppress(OSError):
                    staging.unlink()
                raise
        finally:
            os.close(held)
    except OSError as failed:
        raise SaveError(
            f"could not record the restore of {label!r} as {state} ({failed})."
        ) from failed


def _live_matches(cfg: Config, held: Snapshot, world: str | None) -> bool:
    """Whether the save on disk is byte for byte the snapshot `held` - the
    same files in `restore`'s scope, with the same contents."""
    live = {name: path for path, name in _sources(cfg, world) if path.is_file()}
    if set(live) != set(held.files):
        return False
    from_dir = snapshot_root(cfg) / held.label
    try:
        return all(
            filecmp.cmp(live[name], from_dir / name, shallow=False)
            for name in held.files
        )
    except OSError:
        return False


def _unheld(cfg: Config, world: str | None) -> list[str]:
    """The files in `restore`'s scope on disk now whose bytes no snapshot holds.

    Compared by content against the file of the same name in every readable
    snapshot. A restore that overwrites or removes one of these destroys the
    only copy, so this is checked against the DISK, never inferred from the
    restore record: the record says what the save was when it was written,
    and the game can have been played on since.
    """
    held = listing(cfg)
    root = snapshot_root(cfg)
    unheld = []
    for path, name in _sources(cfg, world):
        if not path.is_file():
            continue
        copies = [root / s.label / name for s in held if name in s.files]
        try:
            if any(
                copy.is_file() and filecmp.cmp(path, copy, shallow=False)
                for copy in copies
            ):
                continue
        except OSError as failed:
            raise SaveError(
                f"could not compare {name} with the snapshots ({failed}), so "
                "whether a restore would destroy the only copy of it is unknown."
            ) from failed
        unheld.append(name)
    return unheld


def _refuse_unheld(label: str, unheld: list[str], why: str) -> SaveError:
    return SaveError(
        f"refusing to restore {label!r}: the save on disk holds "
        f"{', '.join(unheld)} as no snapshot does, and {why} Take "
        "`save_snapshot` of it under a new label first, then restore again."
    )


def _record_world(cfg: Config, last: dict) -> str | None:
    """The world the recorded restore was of, or None if that is unknown.

    Written into the record since it was found that a snapshot label can be
    retaken under another world while a stuck restore still names it. A
    record from before that is read through its undo first (a reserved name
    nobody can retake by hand), then through the snapshot it restored.
    """
    if last["world"] is not None:
        return last["world"]
    for label in (last["undo"], last["from"]):
        held = read(cfg, label) if label is not None else None
        found = snapshot_world(held) if held is not None else None
        if found is not None:
            return found
    return None


def _kept_undo(
    cfg: Config, label: str, world: str | None
) -> tuple[str | None, str] | None:
    """The undo to keep instead of taking a new one, and why - or None.

    THE LATCH. `auto-before-restore` is one slot, and re-taking it is only
    right when what is on disk is the one copy of something. Two states are
    not: a save a failed restore left half-written (its parts are in the
    undo and in the snapshot being restored), and a save that is still
    exactly what the last restore put back (it is in that snapshot). Taking
    the undo from either overwrote the original - on the natural retry of a
    failed restore, and on any second restore after a first.

    BOTH ARE CHECKED ON DISK. "mixed" once trusted the record alone, and a
    save played on after the failed restore was overwritten while the undo
    kept only the older original. When the undo holds an original and the
    disk holds something no snapshot does, there are two only-copies and one
    slot, so the restore REFUSES rather than choosing which one to destroy.
    """
    last = _read_record(cfg)
    if last is None:
        return None
    if last["state"] == "mixed":
        original = last["undo"] is not None and read(cfg, last["undo"]) is not None
        stuck = _record_world(cfg, last)
        if stuck is not None and stuck.casefold() != _world_stem(cfg, world).casefold():
            # THE RECORD IS ABOUT ANOTHER WORLD. Its undo holds that world's
            # save from before the failed restore: re-taking the slot for this
            # world destroys it, and keeping it would report that world as
            # this restore's undo.
            if original:
                raise SaveError(
                    f"refusing to restore {label!r}: a restore of "
                    f"{last['from']!r} (world {stuck!r}) failed partway, and "
                    f"{last['undo']!r} holds that world's save from before it. "
                    f"Finish it first - restore {last['from']!r} again, or put "
                    f"{last['undo']!r} back - then restore {label!r}."
                )
            return None
        unheld = _unheld(cfg, world)
        if not unheld:
            return (last["undo"], "mixed") if original or last["undo"] is None else None
        if original:
            raise _refuse_unheld(
                label,
                unheld,
                f"a restore of {last['from']!r} failed partway since the last "
                f"good one, so {last['undo']!r} holds the save from before that "
                "and cannot be taken again without losing it.",
            )
        # The undo slot protects nothing (there was nothing to undo to, or it
        # is gone), so the save on disk is taken into it as usual.
        return None
    held = read(cfg, last["from"])
    if held is not None and _live_matches(cfg, held, world):
        return held.label, "unchanged"
    return None


def restore(
    cfg: Config,
    label: str,
    *,
    pids: Callable[[Config], set[int]] = _default_pids,
    world: str | None = None,
) -> Restored:
    """Put `label` back, after saving what is there now so this can be undone.

    Acts on the world the snapshot holds. `world`, when given, must be that
    world; it is never the configured one by default, because the configured
    world can have changed since the snapshot was taken.
    """
    label = _check_label(label, reserved_ok=True)
    _check_idle(cfg, f"restore the snapshot {label!r}", pids)

    held = read(cfg, label)
    if held is None:
        names = [s.label for s in listing(cfg)]
        raise SaveError(
            f"there is no snapshot called {label!r}. "
            + (f"There is: {', '.join(names)}." if names else "There are none yet.")
        )

    # THE SNAPSHOT'S WORLD, NOT THE CONFIGURED ONE. Restoring a snapshot of
    # world A while TMODLOADER_WORLD_WIN named B put A back and then REMOVED
    # B's files, which are in the restore's scope and not in the snapshot.
    held_world = snapshot_world(held)
    if (
        world is not None
        and held_world is not None
        and world_stem(world).casefold() != held_world.casefold()
    ):
        raise SaveError(
            f"the snapshot {label!r} holds the world {held_world!r}, not "
            f"{world_stem(world)!r}. Restoring it would put back one world "
            "and leave the other as it is."
        )
    # IN THE SNAPSHOT'S SPELLING, even when `world` names it in another case.
    # The files are copied under the snapshot's names, so the undo, the
    # comparisons and the removal must use those names too: in the caller's
    # spelling the undo missed the live world on a case-sensitive disk (it
    # was overwritten with no copy) and, on NTFS, the removal deleted the
    # world just put back as a file "the snapshot does not hold".
    if held_world is not None:
        world = held_world
    stem = _world_stem(cfg, world)

    # WHOLE OR NOT AT ALL, decided before anything is written. A listed file
    # missing from the snapshot was skipped, so a snapshot that had lost its
    # `.twld` put an old `.wld` back beside a newer `.twld` and reported
    # success - the mismatched pair the staging in `take` exists to prevent.
    from_dir = snapshot_root(cfg) / label
    if not held.files:
        raise SaveError(
            f"the snapshot {label!r} lists no files, so there is nothing to put "
            "back. The save on disk was not touched."
        )
    missing = [name for name in held.files if not (from_dir / name).is_file()]
    if missing:
        raise SaveError(
            f"the snapshot {label!r} lists {len(held.files)} file(s) and is "
            f"missing {', '.join(missing)}. Putting back the rest would leave "
            "the save half this snapshot and half what is there now, so "
            "nothing was restored and none of the save on disk was touched."
        )

    # UNDO FIRST. This is about to overwrite a real save, and the caller may
    # have meant a different label. Taking the current state under a reserved
    # name costs one copy and makes the mistake recoverable instead of final.
    undo: str | None = None
    kept = _kept_undo(cfg, label, world) if label != BEFORE_RESTORE else None
    if label == BEFORE_RESTORE:
        # Putting the undo back takes no undo of its own - it would overwrite
        # the slot it is reading - so it is safe only while every file on disk
        # is already held somewhere: what the last restore put back, or the
        # undo itself. A save played on since is not.
        unheld = _unheld(cfg, world)
        if unheld:
            raise _refuse_unheld(
                label,
                unheld,
                "putting the undo back takes no undo of its own.",
            )
    if kept is not None:
        undo = kept[0]
    elif label != BEFORE_RESTORE:
        try:
            undo = take(
                cfg, BEFORE_RESTORE, pids=pids, reserved_ok=True, world=world
            ).label
        except NothingToSnapshot:
            # Nothing on disk to save (a first run against an empty install) is
            # not a reason to refuse the restore - there is simply nothing to
            # undo to, and the caller is told so by `undo` staying None.
            #
            # ONLY that case. This caught every SaveError, which also covers
            # disk-full and an unwritable snapshot root - and swallowing those
            # overwrote the live save with no backup while `undo: None`
            # claimed there had been nothing to back up. A failed safety copy
            # refuses the restore; a genuinely absent one waves it through.
            undo = None

    # On record as mixed BEFORE the first byte moves, so a restore that dies
    # here for any reason - not only one that reaches the except below - is
    # seen by the next one. `keep` is the snapshot holding a whole save to go
    # back to: the undo, or, when undoing, the undo being put back.
    keep = BEFORE_RESTORE if label == BEFORE_RESTORE else undo
    _record_restore(cfg, "mixed", label, keep, stem)

    put: list[str] = []
    size = 0
    try:
        for name in held.files:
            # A file that vanished since the check above fails the copy, and
            # lands in the except below as the partway failure it is.
            target = cfg.save_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(from_dir / name, target)
            put.append(name)
            size += target.stat().st_size
    except OSError as failed:
        raise SaveError(
            f"the restore of {label!r} failed partway through ({failed}). "
            + (
                f"What was there before this started is in {undo!r}."
                if undo
                else "Nothing was saved beforehand."
            )
            + f" The save is recorded as mixed in {RESTORE_STATE}; retrying "
            "keeps that copy rather than saving the half-restored one over it."
        ) from failed

    # FILES THE SNAPSHOT DOES NOT HOLD ARE REMOVED - within its scope, which
    # is exactly the set `take` would copy today. Copy-only restore left
    # anything created SINCE the snapshot in place, so restoring a world
    # snapshotted before tModLoader wrote its `.twld` put the old `.wld` back
    # beside the newer `.twld` - precisely the mismatched-pair state the
    # staging comment above calls worse than no snapshot. Removal happens
    # AFTER the copies and only after `put` is known non-empty, and everything
    # deleted here is in the undo snapshot taken above, so it undoes with the
    # rest.
    removed: list[str] = []
    recorded = set(held.files)
    for source, name in _sources(cfg, world):
        if name in recorded or not source.is_file():
            continue
        try:
            source.unlink()
        except OSError as failed:
            raise SaveError(
                f"the restore of {label!r} put its files back but could not "
                f"remove {name}, which the snapshot does not hold ({failed}). "
                f"The save now mixes two states"
                + (f"; what was there before is in {undo!r}." if undo else ".")
            ) from failed
        removed.append(name)

    _record_restore(cfg, "restored", label, keep, stem)
    return Restored(
        label=label,
        files=tuple(put),
        size=size,
        undo=undo,
        removed=tuple(removed),
        undo_kept=kept[1] if kept is not None else None,
    )


def forget(cfg: Config, label: str) -> Snapshot | None:
    """Delete one snapshot. Returns what was deleted, or None if absent.

    Raises SaveError if it could not all be deleted. The manifest goes FIRST,
    so a deletion that fails partway leaves no snapshot that `read` accepts:
    errors were ignored here, the call reported success, and a /mnt/c lock
    left a snapshot behind with some of its files gone.
    """
    label = _check_label(label, reserved_ok=True)
    held = read(cfg, label)
    if held is None:
        return None

    where = snapshot_root(cfg) / label
    try:
        (where / MANIFEST).unlink()
        shutil.rmtree(where)
    except OSError as failed:
        raise SaveError(
            f"could not forget the snapshot {label!r} ({failed}). Its manifest "
            f"is {'still there' if (where / MANIFEST).is_file() else 'gone'}; "
            f"what is left in {where} can be deleted by hand."
        ) from failed
    return held
