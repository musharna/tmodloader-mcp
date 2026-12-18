"""The capture module's invariants, checked over tables rather than examples.

`hypothesis` is not a dev dependency here, so these are table-driven: each
table is chosen to sit on the boundaries the module's rules are about - the
index's digit count, names the token grammar has to survive, every way a name
can fail to be a capture, and every `keep` from zero past the end.

The names `shot` writes are composed by the REAL functions that compose them
(`artifacts_for(...).shot` and `session._next_capture_index`), not retyped, so
the listing is checked against what the harness actually produces. The region
slug is the one expression restated, because it lives inline in `Session.shot`.
"""

from __future__ import annotations

import os
import random
import re
import time
from pathlib import Path

import pytest

from tmodloader_mcp import captures
from tmodloader_mcp.session import _next_capture_index
from tmodloader_mcp.triggers import artifacts_for

MOD = "Biomancy"
PNG = b"\x89PNG\r\n\x1a\n"

PLAYERS = [
    "n43n",
    "N43N",
    "Big Bird",
    "!!!",  # slugs to nothing, so the token is `player-<hex>`
    "Ünïcødé",
    "名前",
    "\ud800",  # an unpaired surrogate, which JSON can carry
    "x-1234",  # a name whose slug already ends in four hex digits
    "a" * 40,
]

# Every digit-count boundary `{index:03d}` crosses.
INDICES = [1, 9, 10, 99, 100, 999, 1000, 9999, 10000, 123456]

REGIONS = ["full", "topleft", "TOP LEFT", "top-left", "123"]


def _slug(region: str) -> str:
    """`Session.shot`'s region slug, restated because it is inline there."""
    return re.sub(r"[^a-z]+", "", region.lower()) or "region"


def _write_as_shot_would(save: Path, player: str, index: int, region: str) -> Path:
    """Name a capture the way `Session.shot` does, starting from the drop box.

    The directory is seeded with capture `index - 1` so that the REAL
    `_next_capture_index` is what hands out `index`.
    """
    drop = save / artifacts_for(MOD, player).shot
    if index > 1:
        seed = drop.with_name(f"{drop.stem}-{index - 1:03d}-full{drop.suffix}")
        seed.write_bytes(PNG)
    assert _next_capture_index(drop) == index

    kept = drop.with_name(f"{drop.stem}-{index:03d}-{_slug(region)}{drop.suffix}")
    kept.write_bytes(PNG + kept.name.encode())
    return kept


@pytest.mark.parametrize("index", INDICES)
@pytest.mark.parametrize("player", PLAYERS)
def test_every_capture_shot_writes_is_listed_and_read_back(tmp_path, player, index):
    """INVARIANT: whatever `shot` names a capture, `captures` lists it and
    `read_capture` serves exactly its bytes. A name `shot` can write and the
    reader cannot see is a capture taken, reported, and lost."""
    for region in REGIONS:
        save = tmp_path / f"r-{_slug(region)}-{REGIONS.index(region)}"
        save.mkdir()
        kept = _write_as_shot_would(save, player, index, region)

        assert kept.name in captures.available(save, MOD)
        assert captures.read(save, MOD, kept.name) == PNG + kept.name.encode()


def _decoys(save: Path) -> dict[Path, bytes]:
    """Things a prune must never touch, each a different reason not to."""
    decoys = {
        save / "biomancy-diag.txt": b"diag",
        save / "biomancy-hooks-n43n-003f.txt": b"heartbeat",
        save / "biomancy-shot-n43n-003f.png": b"the drop box itself",
        save / "biomancy-shot-n43n-003f-01-full.png": b"two-digit index",
        save / "biomancy-shot-n43n-003f-001-full.PNG": b"upper-case extension",
        save / "othermod-shot-n43n-003f-001-full.png": b"another mod's",
        save / "screenshot.png": b"not ours",
    }
    for path, data in decoys.items():
        path.write_bytes(data)
    world = save / "Worlds"
    world.mkdir()
    (world / "biomancy-shot-n43n-003f-001-full.png").write_bytes(b"in a subdir")
    decoys[world / "biomancy-shot-n43n-003f-001-full.png"] = b"in a subdir"
    return decoys


@pytest.mark.parametrize("seed", range(6))
@pytest.mark.parametrize("count", [0, 1, 2, 5])
def test_prune_partitions_the_captures_into_newest_kept_and_the_rest_removed(
    tmp_path, seed, count
):
    """INVARIANT, for every `keep` from 0 to past the end, over shuffled ages:

    - removed and remaining are disjoint and together are exactly what was there;
    - remaining is the `keep` NEWEST by mtime (all of them when keep >= count);
    - nothing that is not this mod's capture is touched;
    - a second prune with the same `keep` has nothing left to do.
    """
    rng = random.Random(seed)
    now = time.time()
    for keep in range(count + 3):
        save = tmp_path / f"keep{keep}"
        save.mkdir()
        decoys = _decoys(save)

        ages = rng.sample(range(10, 10_000, 7), count)
        by_age = {}
        shot_order = []
        for i, age in enumerate(ages, start=1):
            path = save / f"biomancy-shot-n43n-003f-{i * 499:03d}-full.png"
            path.write_bytes(PNG)
            os.utime(path, (now - age, now - age))
            by_age[path.name] = age
            shot_order.append(path.name)
        before = set(by_age)

        removed = captures.prune(save, MOD, keep=keep)
        remaining = captures.available(save, MOD)

        # Listed in the order `shot` numbered them, which past 999 is not the
        # text order (`-1497-` before `-499-`).
        assert removed == [name for name in shot_order if name in removed]
        assert remaining == [name for name in shot_order if name in remaining]
        assert set(removed).isdisjoint(remaining)
        assert set(removed) | set(remaining) == before
        newest = sorted(before, key=lambda n: by_age[n])[: min(keep, count)]
        assert set(remaining) == set(newest)
        for path, data in decoys.items():
            assert path.read_bytes() == data, f"prune touched {path.name}"

        assert captures.prune(save, MOD, keep=keep) == []


HOSTILE = [
    "",
    ".",
    "..",
    "/",
    "/etc/passwd",
    "../biomancy-shot-n43n-003f-001-full.png",
    "./biomancy-shot-n43n-003f-001-full.png",
    "Worlds/biomancy-shot-n43n-003f-001-full.png",
    "biomancy-shot-n43n-003f-001-full.png/",
    "biomancy-shot-n43n-003f-001-full.png\x00",
    "biomancy-shot-n43n-003f-001-full.png\n",
    "\nbiomancy-shot-n43n-003f-001-full.png",
    " biomancy-shot-n43n-003f-001-full.png",
    "BIOMANCY-shot-n43n-003f-001-full.png",
    "biomancy-shot-N43N-003f-001-full.png",
    "biomancy-shot-n43n-003f-001-full.PNG",
    "biomancy-shot-n43n-003f-01-full.png",
    "biomancy-shot-n43n-003f-001-.png",
    "biomancy-shot-n43n-003f-001-full1.png",
    "biomancy-shot-n43n-003f-001-full.png.exe",
    "biomancy-shot-n43n-003f-００１-full.png",  # fullwidth digits
    "biomancy-shot-n43n-003f.png",
    "biomancy-shot-001-full.png",
    "biomancy-diag.txt",
    "othermod-shot-n43n-003f-001-full.png",
    "biomancy-shot-" + "a" * 300 + "-003f-001-full.png",
]


@pytest.mark.parametrize("name", HOSTILE)
def test_a_name_that_is_not_a_servable_capture_is_always_a_capture_error(
    tmp_path, name
):
    """INVARIANT: for any name, `read` either returns a capture's bytes or
    raises `CaptureError` - never another exception type (the server shows
    those as a crash, not a refusal), and never the bytes of anything else.

    Every lookalike that CAN be a file in the directory is made one, so a
    refusal here is the rule talking, not the file being absent."""
    real = tmp_path / "biomancy-shot-n43n-003f-001-full.png"
    real.write_bytes(PNG)
    (tmp_path / "Worlds").mkdir()
    (tmp_path / "Worlds" / real.name).write_bytes(b"in a subdir")
    one_component = (
        name not in ("", ".", "..")
        and "/" not in name
        and "\x00" not in name
        and len(name.encode()) < 255
    )
    if one_component:
        (tmp_path / name).write_bytes(b"lookalike")

    with pytest.raises(captures.CaptureError):
        captures.read(tmp_path, MOD, name)

    # Positive control, in the same directory: the real capture is served.
    assert captures.read(tmp_path, MOD, real.name) == PNG


@pytest.mark.parametrize(
    ("mod", "name", "ours"),
    [
        ("Biomancy", "biomancy-shot-n43n-003f-001-full.png", True),
        ("BIOMANCY", "biomancy-shot-n43n-003f-001-full.png", True),
        ("Bio", "biomancy-shot-n43n-003f-001-full.png", False),
        ("Biomancy", "bio-shot-n43n-003f-001-full.png", False),
        ("Bio", "bio-shot-n43n-003f-001-full.png", True),
        ("Mod2", "mod2-shot-n43n-003f-001-full.png", True),
        ("Mod2", "mod-shot-n43n-003f-001-full.png", False),
    ],
)
def test_one_mods_pattern_never_admits_another_mods_capture(mod, name, ours):
    """INVARIANT: two mods sharing a save directory never see each other's
    captures, including when one name is a prefix of the other."""
    assert bool(captures.capture_pattern(mod).match(name)) is ours


def test_the_listing_and_the_reader_agree(tmp_path):
    """INVARIANT: every name `available` lists is one `contained` accepts, and
    every capture-shaped regular file `contained` accepts is listed. Listing and
    reading through different rules is how one of them ends up looser."""
    names = [
        "biomancy-shot-n43n-003f-001-full.png",
        "biomancy-shot-big-bird-44a3-1000-topleft.png",
        "biomancy-shot-player-9f1c-123456-region.png",
    ]
    for name in names:
        (tmp_path / name).write_bytes(PNG)
    (tmp_path / "biomancy-shot-n43n-003f-002-full.png").mkdir()
    (tmp_path / "biomancy-diag.txt").write_text("diag")

    listed = captures.available(tmp_path, MOD)

    assert listed == sorted(names)
    for name in listed:
        assert captures.contained(tmp_path, MOD, name) == (tmp_path / name).resolve()


def test_an_absent_or_empty_directory_lists_nothing(tmp_path):
    assert captures.available(tmp_path / "missing", MOD) == []
    assert captures.available(tmp_path, MOD) == []
    # Positive control: the same directory with one capture lists it.
    (tmp_path / "biomancy-shot-n43n-003f-001-full.png").write_bytes(PNG)
    assert captures.available(tmp_path, MOD) == ["biomancy-shot-n43n-003f-001-full.png"]
