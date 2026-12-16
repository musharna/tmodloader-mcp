"""Table-driven invariants of `inventory`: what must hold for EVERY input.

hypothesis is not a dev dependency of this repo, so the inputs are tables:
hand-picked boundaries (the one- to two-byte length prefix, the largest name a
512-byte prefix holds, multi-byte UTF-8) plus seeded random tables, which are
the same bytes on every run so a failure reproduces. Character files are
encrypted by `plr_fixture`, which shares no code with the reader.
"""

from __future__ import annotations

import json
import os
import random
import struct

import pytest
from plr_fixture import PLR_KEY, cbc_encrypt, plr_bytes

from tmodloader_mcp import inventory

DIFFICULTY = {0: "classic", 1: "mediumcore", 2: "hardcore", 3: "journey"}

# The reader sees the first 512 bytes. 24 bytes of version and metadata, a
# two-byte length for anything over 127 bytes, the name, one difficulty byte.
LARGEST_NAME = 512 - 24 - 2 - 1

NAMES = [
    "a",
    "n" * 127,  # the largest length that fits one 7-bit byte
    "n" * 128,  # the smallest that needs two
    "Betula-瑟银withDarkrai",  # three-byte UTF-8, from a real install
    "🐉🐉🐉",  # four-byte UTF-8: a surrogate pair on the .NET side
    "Ünïcödé Ñame",
    "with space and.dot",
    "x" * LARGEST_NAME,
]


@pytest.mark.parametrize("index", range(len(NAMES)))
def test_every_name_and_difficulty_round_trips_through_the_listing(tmp_path, index):
    """Name and difficulty out of `players()` are the ones written in.

    Through `players()`, not `parse_player_header`, so the 512-byte prefix
    the listing reads is part of what is tested: the last name in the table
    ends on byte 512 exactly.
    """
    name = NAMES[index]
    byte = (0, 1, 2, 3, 4, 255)[index % 6]
    (tmp_path / "Players").mkdir()
    (tmp_path / "Players" / "c.plr").write_bytes(plr_bytes(name, byte))

    [got] = inventory.players(tmp_path)

    assert (got.file, got.name, got.difficulty, got.error) == (
        "c",
        name,
        DIFFICULTY.get(byte),
        None,
    )


def test_one_byte_past_the_prefix_is_an_error_on_that_character_only(tmp_path):
    """A name ending past byte 512 is reported on its own row, not raised.

    POSITIVE CONTROL in the same directory: the largest name that does fit,
    and an ordinary one, both read, so the error is about that one file.
    """
    players = tmp_path / "Players"
    players.mkdir()
    (players / "over.plr").write_bytes(plr_bytes("x" * (LARGEST_NAME + 1)))
    (players / "edge.plr").write_bytes(plr_bytes("y" * LARGEST_NAME))
    (players / "plain.plr").write_bytes(plr_bytes("Plain"))

    got = {p.file: p for p in inventory.players(tmp_path)}

    assert got["over"].name is None
    assert "does not fit" in got["over"].error
    assert got["edge"].name == "y" * LARGEST_NAME
    assert (got["plain"].name, got["plain"].error) == ("Plain", None)


def _random_bytes(seed: int) -> bytes:
    rng = random.Random(seed)
    return bytes(rng.getrandbits(8) for _ in range(rng.choice((0, 5, 16, 31, 48, 512))))


@pytest.mark.parametrize("seed", range(40))
def test_arbitrary_bytes_raise_only_player_file_error(seed):
    """Whatever is in a `.plr`, the reader answers or raises PlayerFileError.

    `_read_player` catches exactly that type to list a file with `error`, so
    any other exception would escape and fail the whole listing.
    """
    try:
        name, difficulty = inventory.parse_player_header(_random_bytes(seed))
    except inventory.PlayerFileError:
        return
    assert isinstance(name, str) and name
    assert difficulty is None or difficulty in DIFFICULTY.values()


@pytest.mark.parametrize("cut", [0, 1, 15, 16, 17, 31, 32, 47, 48, 63, 64, 512])
def test_a_truncated_file_reads_the_same_or_raises_player_file_error(cut):
    """Truncation never yields a DIFFERENT name: the right one, or an error.

    The cut points straddle each block boundary. A 20-byte name with its
    difficulty ends at byte 46, so every cut from 48 up must read in full.
    """
    whole = plr_bytes("Twenty_byte_name_xyz", 2)
    try:
        got = inventory.parse_player_header(whole[:cut])
    except inventory.PlayerFileError:
        assert cut < 48, f"{cut} bytes hold the whole name and still failed"
        return
    assert got == ("Twenty_byte_name_xyz", "hardcore")
    assert cut >= 48


def _header(after_metadata: bytes) -> bytes:
    """An encrypted player header whose bytes from 24 on are exactly these."""
    plain = (
        struct.pack("<i", 279)
        + b"relogic"
        + bytes([3])
        + struct.pack("<I", 7)
        + struct.pack("<Q", 0)
        + after_metadata
    )
    plain += b"\0" * (-len(plain) % 16)
    return cbc_encrypt(PLR_KEY, PLR_KEY, plain[:512])


@pytest.mark.parametrize(
    ("after_metadata", "message"),
    [
        (b"\xff" * 5, "does not terminate"),
        (b"\xff\xff\xff\xff\x0f", "does not fit"),  # 2**32 - 1, five bytes
        (b"\x00\x00", "does not fit"),  # an empty name is not a character
        (b"\x02\xc3\x28\x00", "not UTF-8"),  # a lead byte with no continuation
        (b"\x02\xed\xa0\x00", "not UTF-8"),  # half of a UTF-8 surrogate
    ],
    ids=["unterminated", "four-gigabytes", "empty", "lone-lead", "surrogate"],
)
def test_a_malformed_name_field_is_a_player_file_error(after_metadata, message):
    """Each way the length or the name can be wrong is named, never a crash.

    POSITIVE CONTROL, same builder: a well-formed field after the same 24
    bytes reads, so these fail on the field and not on the header around it.
    """
    with pytest.raises(inventory.PlayerFileError, match=message):
        inventory.parse_player_header(_header(after_metadata))

    assert inventory.parse_player_header(_header(b"\x02ok\x03")) == ("ok", "journey")
    # A two-byte length, 0x80 0x01 = 128, decodes as one length, not two.
    assert inventory.parse_player_header(
        _header(b"\x80\x01" + b"L" * 128 + b"\x01")
    ) == (
        "L" * 128,
        "mediumcore",
    )


@pytest.mark.parametrize("seed", range(6))
def test_decryption_inverts_an_independent_encryptor(seed):
    """`aes128_cbc_decrypt(k, iv, cbc_encrypt(k, iv, p)) == p` for any k, iv, p.

    Random keys, IVs and lengths (including no blocks at all); the encryptor
    is the test-side one, pinned to FIPS-197 in `test_inventory.py`.
    """
    rng = random.Random(seed)
    key, iv = rng.randbytes(16), rng.randbytes(16)
    plain = rng.randbytes(16 * rng.choice((0, 1, 3, 32)))

    assert inventory.aes128_cbc_decrypt(key, iv, cbc_encrypt(key, iv, plain)) == plain


@pytest.mark.parametrize(
    ("key", "iv", "data"),
    [
        (bytes(15), bytes(16), bytes(16)),
        (bytes(17), bytes(16), bytes(16)),
        (bytes(16), bytes(15), bytes(16)),
        (bytes(16), bytes(16), bytes(17)),
        (bytes(16), bytes(16), bytes(1)),
    ],
    ids=["key-15", "key-17", "iv-15", "data-17", "data-1"],
)
def test_decryption_refuses_anything_but_aes128_whole_blocks(key, iv, data):
    with pytest.raises(ValueError, match="16-byte key and IV and whole blocks"):
        inventory.aes128_cbc_decrypt(key, iv, data)
    # POSITIVE CONTROL: the right sizes, same call.
    assert len(inventory.aes128_cbc_decrypt(bytes(16), bytes(16), bytes(32))) == 32


def test_players_lists_one_row_per_plr_sorted_by_name_then_file(tmp_path):
    """Sorted case-blind by the name `launch` takes, the file stem breaking ties.

    An unreadable file sorts by its stem, since it has no name. Two files
    holding the same character both appear: a duplicate is a real state (a
    copied save), and which one tModLoader picks is not this module's call.
    """
    players = tmp_path / "Players"
    players.mkdir()
    written = {
        "zz": "alpha",
        "aa": "Bravo",
        "b2": "bravo",
        "b1": "bravo",
        "mm": None,  # unreadable
        "ch": "Charlie",
    }
    for stem, name in written.items():
        body = plr_bytes(name) if name else b"not a player"
        (players / f"{stem}.plr").write_bytes(body)

    got = [(p.file, p.name) for p in inventory.players(tmp_path)]

    assert got == [
        ("zz", "alpha"),
        ("aa", "Bravo"),
        ("b1", "bravo"),
        ("b2", "bravo"),
        ("ch", "Charlie"),
        ("mm", None),
    ]


MOD_CASES = [
    ([], []),
    (["A"], []),
    ([], ["A"]),
    (["A", "A", "B"], ["B", "C"]),
    (["Ünï", "Zeta", "alpha"], ["alpha"]),
    ([str(i) for i in range(50)], [str(i) for i in range(25, 75)]),
]


@pytest.mark.parametrize(("enabled", "built"), MOD_CASES)
def test_mods_is_the_union_with_each_flag_meaning_membership(tmp_path, enabled, built):
    """Every name once, sorted; `enabled` iff listed, `built_here` iff a `.tmod`."""
    folder = tmp_path / "Mods"
    folder.mkdir()
    (folder / "enabled.json").write_text(json.dumps(enabled), encoding="utf-8")
    for name in built:
        (folder / f"{name}.tmod").write_bytes(b"")

    got = inventory.mods(tmp_path)

    assert [m.name for m in got] == sorted(set(enabled) | set(built))
    for mod in got:
        assert mod.enabled is (mod.name in enabled)
        assert mod.built_here is (mod.name in built)


def test_an_empty_manifest_and_an_absent_one_answer_the_same(tmp_path):
    """`[]` and no file are both "nothing enabled"; neither is an error."""
    folder = tmp_path / "Mods"
    folder.mkdir()
    (folder / "Built.tmod").write_bytes(b"")
    absent = inventory.mods(tmp_path)
    (folder / "enabled.json").write_text("[]")

    assert inventory.mods(tmp_path) == absent == [inventory.Mod("Built", False, True)]


@pytest.mark.parametrize("seed", range(5))
def test_worlds_are_newest_first_with_ties_by_name(tmp_path, seed):
    """Strictly by modification time, newest first; equal times by name.

    Equal times are common (a copied save directory, a coarse-grained mount),
    and a listing that reorders between two calls reads as a change.
    """
    rng = random.Random(seed)
    folder = tmp_path / "Worlds"
    folder.mkdir()
    stamps = {}
    for i in range(8):
        name = f"w{rng.randrange(1000):03d}_{i}"
        stamps[name] = 1_700_000_000 + rng.choice((0, 0, 60, 3600))
        path = folder / f"{name}.wld"
        path.write_bytes(b"")
        os.utime(path, (stamps[name], stamps[name]))
    (folder / "decoy.wld.bak").write_bytes(b"")

    got = [w.name for w in inventory.worlds(tmp_path)]

    assert got == sorted(stamps, key=lambda n: (-stamps[n], n))
