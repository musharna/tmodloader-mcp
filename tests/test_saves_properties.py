"""The invariants `saves` rests on, checked over tables of inputs.

TABLE-DRIVEN rather than hypothesis: hypothesis is not a dev dependency here,
and adding one touches the lockfile. Each table is built to hold the edges a
generator would be pointed at - empty, unicode, boundary lengths, duplicate
stamps, every casing of a suffix - so a reader can see which cases are in.

REAL FILES in a tmp_path, as in `test_saves.py`, whose helpers these share.
Every refusal sits beside the same call succeeding.
"""

from __future__ import annotations

import itertools
import json
import os
import time

import pytest
from test_saves import WORLD, _cfg, _no_pids, _populate

from tmodloader_mcp import saves

# ---- world_stem: the name, whatever path and casing it came in -------------

STEMS = ["W", "TestWorld", "my world", "Wörld_ß", "世界", "a.b", "x" * 200, ".."]
PREFIXES = ["", "C:\\Worlds\\", "C:/Worlds/", "\\\\server\\share\\", "/home/x/"]
SUFFIXES = ["", ".wld", ".WLD", ".Wld"]


@pytest.mark.parametrize(
    ("stem", "prefix", "suffix"), list(itertools.product(STEMS, PREFIXES, SUFFIXES))
)
def test_world_stem_recovers_the_name_from_any_path_and_casing(stem, prefix, suffix):
    assert saves.world_stem(prefix + stem + suffix) == stem


@pytest.mark.parametrize(
    "world", ["", ".wld", ".WLD", "C:\\Worlds\\", "C:\\Worlds\\.wld", "a/", "a\\"]
)
def test_world_stem_refuses_a_path_that_names_no_world(world):
    with pytest.raises(saves.SaveError, match="does not name a world"):
        saves.world_stem(world)
    # POSITIVE CONTROL: the same path with a name in it is a world.
    assert saves.world_stem(world.removesuffix(".wld").removesuffix(".WLD") + "W") == (
        "W"
    )


# ---- labels: whatever passes is one directory inside the root --------------

GOOD_LABELS = [
    "a",
    "0",
    "pre-test",
    "a.b_c-d",
    "A" * 64,
    "9..9",
    "auto-before-restore-2",
]
BAD_LABELS = [
    "",
    ".",
    "..",
    ".hidden",
    "-dash",
    "_under",
    "a/b",
    "a\\b",
    "../x",
    "A" * 65,
    "café",
    "１２３",  # fullwidth digits: str.isdigit, not [0-9]
    "a b",
    "a\n",
    "a\x00",
    "C:",
]


@pytest.mark.parametrize("label", GOOD_LABELS)
def test_an_accepted_label_is_one_directory_inside_the_root(tmp_path, label):
    assert saves._check_label(label) == label
    assert saves._is_label(label)
    root = (tmp_path / "root").resolve()
    assert (root / label).resolve().parent == root
    assert not label.startswith("."), "a dotted label would be hidden by listing"


@pytest.mark.parametrize("label", BAD_LABELS)
def test_a_refused_label_is_refused_by_both_checks(label):
    with pytest.raises(saves.SaveError, match="not a usable label"):
        saves._check_label(label)
    assert not saves._is_label(label)
    # POSITIVE CONTROL: the checks accept a plain label in the same breath.
    assert saves._check_label("plain") == "plain" and saves._is_label("plain")


@pytest.mark.parametrize("value", [None, 5, 1.5, ["a"], {"a": 1}, b"a"])
def test_a_label_that_is_not_a_string_is_not_a_label(value):
    assert not saves._is_label(value)


@pytest.mark.parametrize(
    "spelling", ["auto-before-restore", "AUTO-BEFORE-RESTORE", "Auto-Before-Restore"]
)
def test_the_undo_is_returned_in_one_spelling_whichever_was_given(spelling):
    assert saves._check_label(spelling, reserved_ok=True) == saves.BEFORE_RESTORE
    with pytest.raises(saves.SaveError, match="reserved"):
        saves._check_label(spelling)


# ---- manifest names: whatever passes stays inside the save -----------------

CONTAINED = ["Worlds/a.wld", "Players/b.plr", "a", "Worlds/./a.wld", "Worlds/..a"]
ESCAPING = [
    "",
    "/etc/passwd",
    "\\x",
    "Worlds\\a.wld",
    "C:x",
    "c:/x",
    "../x",
    "Worlds/../../x",
    "..",
]


@pytest.mark.parametrize("name", CONTAINED)
def test_a_contained_name_resolves_inside_the_directory_it_is_joined_to(tmp_path, name):
    assert saves._name_is_contained(name)
    root = tmp_path.resolve()
    assert (root / name).resolve().is_relative_to(root)


@pytest.mark.parametrize("name", ESCAPING)
def test_an_escaping_name_is_refused(name):
    assert not saves._name_is_contained(name)


# ---- take, then read: the manifest is what was copied ----------------------

#: Saves to snapshot, as {relative path: bytes}. Each holds an edge: no
#: tModLoader half, zero-byte files, unicode names, several characters, a
#: larger file, files that are out of scope beside ones that are in it.
SAVES = {
    "whole": {
        f"Worlds/{WORLD}.wld": b"w",
        f"Worlds/{WORLD}.twld": b"t",
        "Players/p.plr": b"p",
        "Players/p.tplr": b"pt",
    },
    "vanilla-only": {f"Worlds/{WORLD}.wld": b"w"},
    "empty-files": {f"Worlds/{WORLD}.wld": b"", "Players/p.plr": b""},
    "unicode-characters": {
        f"Worlds/{WORLD}.wld": b"w",
        "Players/Ölaf.plr": b"o",
        "Players/勇者.plr": b"y",
        "Players/勇者.tplr": b"yt",
    },
    "large": {f"Worlds/{WORLD}.wld": os.urandom(3 * 1024 * 1024)},
    "out-of-scope-beside": {
        f"Worlds/{WORLD}.wld": b"w",
        f"Worlds/{WORLD}.wld.bak": b"bak",
        "Worlds/Other.wld": b"other",
        "Players/p.plr": b"p",
        "Players/p.plr.bak": b"bak",
        "Players/notes.txt": b"n",
    },
    "players-only": {"Players/p.plr": b"p"},
}

IN_SCOPE = (f"Worlds/{WORLD}.wld", f"Worlds/{WORLD}.twld")


def _in_scope(name: str) -> bool:
    return name in IN_SCOPE or (
        name.startswith("Players/") and name.endswith((".plr", ".tplr"))
    )


def _write(cfg, files: dict[str, bytes]) -> None:
    for name, body in files.items():
        path = cfg.save_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)


def _live(cfg) -> dict[str, bytes]:
    return {
        p.relative_to(cfg.save_dir).as_posix(): p.read_bytes()
        for p in cfg.save_dir.rglob("*")
        if p.is_file()
    }


@pytest.mark.parametrize("shape", sorted(SAVES))
def test_take_copies_exactly_the_files_in_scope_and_read_agrees(tmp_path, shape):
    cfg = _cfg(tmp_path)
    _write(cfg, SAVES[shape])

    held = saves.take(cfg, "snap", pids=_no_pids)

    expected = {n for n in SAVES[shape] if _in_scope(n)}
    assert set(held.files) == expected
    assert len(held.files) == len(set(held.files)), "a file was copied twice"
    assert held.size == sum(len(SAVES[shape][n]) for n in expected)
    for name in held.files:
        copy = saves.snapshot_root(cfg) / "snap" / name
        assert copy.read_bytes() == SAVES[shape][name]
    assert saves.read(cfg, "snap") == held
    assert saves.snapshot_world(held) == (
        WORLD if f"Worlds/{WORLD}.wld" in expected else None
    )


# ---- take, change, restore: the snapshot comes back, and so can the change --

#: How the run changed the save between the snapshot and the restore.
CHANGES = {
    "rewrote-every-file": lambda files: {n: b + b"-changed" for n, b in files.items()},
    "deleted-a-file": lambda files: dict(list(files.items())[1:]),
    "added-a-character": lambda files: {**files, "Players/new.plr": b"new"},
    "added-the-twld": lambda files: {**files, f"Worlds/{WORLD}.twld": b"late"},
    "nothing": lambda files: dict(files),
}


#: How the caller names the world. NTFS does not care, so neither may a
#: restore of a snapshot that holds the world: it acts on the snapshot's own
#: spelling. A snapshot holding NO world has no spelling of its own, and on a
#: case-sensitive disk `testworld` is then another world, so those are
#: restored by the exact name only.
WORLD_SPELLINGS = [WORLD, WORLD.lower(), rf"C:\Worlds\{WORLD.upper()}.WLD"]

RESTORE_CASES = [
    (shape, change, spelling)
    for shape, change, spelling in itertools.product(
        sorted(set(SAVES) - {"large"}), sorted(CHANGES), WORLD_SPELLINGS
    )
    if spelling == WORLD or f"Worlds/{WORLD}.wld" in SAVES[shape]
]


@pytest.mark.parametrize(("shape", "change", "spelling"), RESTORE_CASES)
def test_restore_puts_the_snapshot_back_and_the_undo_puts_the_change_back(
    tmp_path, shape, change, spelling
):
    """THE MODULE'S PROMISE, over every save shape and every kind of change:
    after `restore`, the files in scope are byte for byte the snapshot; files
    out of scope are untouched; and restoring the undo gives back exactly
    what the restore overwrote."""
    cfg = _cfg(tmp_path)
    before = SAVES[shape]
    _write(cfg, before)
    saves.take(cfg, "snap", pids=_no_pids)

    for path in list(cfg.save_dir.rglob("*")):
        if path.is_file():
            path.unlink()
    after = CHANGES[change](before)
    _write(cfg, after)
    changed = _live(cfg)

    put = saves.restore(cfg, "snap", pids=_no_pids, world=spelling)

    live = _live(cfg)
    in_scope = {n: b for n, b in before.items() if _in_scope(n)}
    assert {n: b for n, b in live.items() if _in_scope(n)} == in_scope
    assert {n: b for n, b in live.items() if not _in_scope(n)} == {
        n: b for n, b in changed.items() if not _in_scope(n)
    }
    assert set(put.files) == set(in_scope)
    assert set(put.removed) == {
        n for n in changed if _in_scope(n) and n not in in_scope
    }
    assert put.size == sum(len(b) for b in in_scope.values())
    assert saves.restore_state(cfg)["state"] == "restored"

    if put.undo == saves.BEFORE_RESTORE:
        # By its default world, as `save_restore` passes it.
        saves.restore(cfg, saves.BEFORE_RESTORE, pids=_no_pids)
        assert _live(cfg) == changed
    else:
        # No undo: nothing in scope existed to save, so the restore changed
        # only by adding the snapshot's files.
        assert not any(_in_scope(n) for n in changed)


# ---- listing: newest first, whatever the stamps ----------------------------

STAMP_SETS = {
    "ascending": [1.0, 2.0, 3.0],
    "descending": [3.0, 2.0, 1.0],
    "shuffled": [2.0, 5.0, 1.0, 4.0, 3.0],
    "negative-and-zero": [-5.0, 0.0, 5.0],
    "one": [42.0],
    "huge": [1e300, 1.0, 1e-300],
}


@pytest.mark.parametrize("stamps", sorted(STAMP_SETS))
def test_listing_is_newest_first_and_holds_every_readable_snapshot(tmp_path, stamps):
    cfg = _cfg(tmp_path)
    _populate(cfg)
    for index, taken in enumerate(STAMP_SETS[stamps]):
        label = f"s{index}"
        saves.take(cfg, label, pids=_no_pids)
        manifest = saves.snapshot_root(cfg) / label / saves.MANIFEST
        held = json.loads(manifest.read_text())
        held["taken"] = taken
        manifest.write_text(json.dumps(held))

    listed = saves.listing(cfg)

    assert sorted(s.label for s in listed) == sorted(
        f"s{i}" for i in range(len(STAMP_SETS[stamps]))
    )
    assert [s.taken for s in listed] == sorted(STAMP_SETS[stamps], reverse=True)
    assert all(s == saves.read(cfg, s.label) for s in listed)


def test_listing_keeps_snapshots_with_equal_stamps(tmp_path):
    cfg = _cfg(tmp_path)
    _populate(cfg)
    for label in ("a", "b", "c"):
        saves.take(cfg, label, pids=_no_pids)
        manifest = saves.snapshot_root(cfg) / label / saves.MANIFEST
        held = json.loads(manifest.read_text())
        held["taken"] = 7.0
        manifest.write_text(json.dumps(held))

    assert sorted(s.label for s in saves.listing(cfg)) == ["a", "b", "c"]


# ---- the age of a snapshot -------------------------------------------------


@pytest.mark.parametrize("offset", [-3600.0, -1.0, 0.0, 1.0, 3600.0])
def test_a_snapshots_age_is_never_negative(offset):
    held = saves.Snapshot(label="a", taken=time.time() + offset, files=(), size=0)
    assert held.age >= 0.0
    if offset < 0:
        assert held.age >= -offset - 1.0


def test_the_snapshot_root_is_beside_the_save_not_in_it(tmp_path):
    cfg = _cfg(tmp_path)
    root = saves.snapshot_root(cfg)
    assert root.parent == cfg.save_dir.parent
    assert not root.is_relative_to(cfg.save_dir)
    assert root.name.startswith(".")


# ---- snapshot_world: read from the names `take` writes ---------------------

SNAPSHOT_WORLDS = [
    ((), None),
    (("Players/p.plr",), None),
    ((f"Worlds/{WORLD}.wld",), WORLD),
    ((f"Worlds/{WORLD}.twld",), WORLD),
    ((f"Worlds/{WORLD}.wld", f"Worlds/{WORLD}.twld", "Players/p.plr"), WORLD),
    (("Worlds/a.b.wld",), "a.b"),
    (("Worlds/notes.txt", "Worlds/W.wld"), "W"),
    (("Worlds/W.wld.bak",), None),
    (("Worldsx/W.wld",), None),
]


@pytest.mark.parametrize(("files", "world"), SNAPSHOT_WORLDS)
def test_snapshot_world_is_the_one_world_in_the_file_names(files, world):
    held = saves.Snapshot(label="s", taken=0.0, files=files, size=0)
    assert saves.snapshot_world(held) == world


@pytest.mark.parametrize(
    "files",
    [
        ("Worlds/A.wld", "Worlds/B.wld"),
        ("Worlds/A.wld", "Worlds/B.twld"),
        ("Worlds/A.wld", "Worlds/a.twld"),
    ],
)
def test_a_snapshot_naming_two_worlds_is_refused(files):
    held = saves.Snapshot(label="s", taken=0.0, files=files, size=0)
    with pytest.raises(saves.SaveError, match="more than one world"):
        saves.snapshot_world(held)
    # POSITIVE CONTROL: either world alone is answered.
    one = saves.Snapshot(label="s", taken=0.0, files=files[:1], size=0)
    assert saves.snapshot_world(one) == "A"
