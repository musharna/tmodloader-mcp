"""Invariants of `diag.parse`, `diag.sections` and `diag.side_of`, table-driven.

`tests/test_diag.py` pins individual shapes against real captures. This file
states what must hold for EVERY input: the type each value can take, that
typing a value never loses its text, that line endings and indented records do
not change the scalars, and that one malformed line cannot cost the dump its
other fields.

Table-driven rather than hypothesis because hypothesis is not a dev
dependency here; the generated tables come from a seeded `random.Random`, so
every run checks the same inputs and a failure reproduces exactly.
"""

from __future__ import annotations

import random

import pytest

from tmodloader_mcp import diag

# Every value shape the module distinguishes, with what it must parse to.
# (value as written, expected parse, why)
VALUE_TABLE = [
    ("0", 0, "zero is a measurement"),
    ("7", 7, "a plain count"),
    ("-3", -3, "a negative count"),
    ("18446744073709551615", 18446744073709551615, "ulong.MaxValue"),
    ("-9223372036854775808", -9223372036854775808, "long.MinValue"),
    ("1" * 21, "1" * 21, "wider than any C# integer"),
    ("007", "007", "zero-padded is an identifier"),
    ("00", "00", "zero-padded zero"),
    ("+5", "+5", "C# never writes a plus sign"),
    ("1_000", "1_000", "Python's int() accepts this; C# never writes it"),
    (" 1 2", "1 2", "two numbers is a composite"),
    ("1.5", "1.5", "a float is not a count"),
    ("1e3", "1e3", "neither is an exponent"),
    ("\u0661\u0662", "\u0661\u0662", "Arabic-Indic digits are not ASCII digits"),
    ("\u00b2", "\u00b2", "superscript two is not a count"),
    ("True", True, "C#'s bool.ToString()"),
    ("False", False, "C#'s bool.ToString()"),
    ("TRUE", True, "matched case-insensitively"),
    ("fAlSe", False, "matched case-insensitively"),
    ("Truth", "Truth", "a prefix of a boolean is not one"),
    ("yes", "yes", "only true/false are booleans"),
    ("NONE", None, "the empty readout"),
    ("N/A (never sent to clients)", None, "structurally unable to answer"),
    ("N/A (no local player)", None, "structurally unable to answer"),
    ("N/A (not loaded)", None, "any N/A (<why>) the contract allows"),
    ("none", "none", "absence markers are exact-case"),
    ("N/A", "N/A", "a bare N/A gives no reason and is not the form"),
    ("N/A ()", "N/A ()", "an empty reason is not the form either"),
    ("", "", "an empty value is an empty string, not an absence"),
    ("0=35 2=12", "0=35 2=12", "composite tallies stay whole"),
    ("C:\\a: b", "C:\\a: b", "colons after the first are value"),
    ("Zombie in Surface", "Zombie in Surface", "prose"),
]


@pytest.mark.parametrize(
    ("written", "expected"),
    [(w, e) for w, e, _ in VALUE_TABLE],
    ids=[why for _, _, why in VALUE_TABLE],
)
def test_every_value_shape_parses_to_its_documented_type(written, expected):
    got = diag.parse(f"some-key: {written}\n")["some-key"]
    assert got == expected
    # `==` alone cannot tell True from 1 or 0 from False.
    assert type(got) is type(expected)


def test_the_value_table_covers_every_result_type():
    """A table that never produced one of the types would test nothing about it."""
    kinds = {type(expected) for _, expected, _ in VALUE_TABLE}
    assert kinds == {int, bool, str, type(None)}


# --- Seeded generated inputs --------------------------------------------------

_RNG_SEED = 20261215
_ALPHABET = (
    "abcXYZ019-_.: \t=,/\\"  # grammar characters
    "\r\n"  # line breaks in every spelling
    "\u00b2\u0661\u00e9\u4e16\U0001f600"  # non-ASCII digits, letters, astral
    "\ufeff\u2028\x00\x0b\x0c\x1c\x85"  # separators Python treats specially
)


def _random_texts(count: int, length: int) -> list[str]:
    rng = random.Random(_RNG_SEED)
    return ["".join(rng.choice(_ALPHABET) for _ in range(length)) for _ in range(count)]


def _random_dumps(count: int) -> list[str]:
    """Dumps made of plausible lines, so the grammar is actually exercised.

    Pure noise almost never forms a `key: value` line; these are built from
    keys, values and record lines so most inputs carry fields and records.
    """
    rng = random.Random(_RNG_SEED + 1)
    keys = ["side", "npcs", "player", "world", "ambient-motes", "gameMenu", "x"]
    values = [w for w, _, _ in VALUE_TABLE] + ["client netmode=1", "server x"]
    out = []
    for _ in range(count):
        lines = []
        for _ in range(rng.randint(0, 12)):
            roll = rng.random()
            if roll < 0.55:
                lines.append(f"{rng.choice(keys)}: {rng.choice(values)}")
            elif roll < 0.8:
                indent = rng.choice(["  ", "\t", " \t", "    "])
                lines.append(
                    f"{indent}idx={rng.randint(0, 99)} name={rng.choice(values)}"
                )
            elif roll < 0.9:
                lines.append(
                    rng.choice(["", "   ", "garbage line", "key without colon"])
                )
            else:
                lines.append("".join(rng.choice(_ALPHABET) for _ in range(8)))
        out.append(rng.choice(["\n", "\r\n", "\r"]).join(lines))
    return out


NOISE = _random_texts(300, 40)
DUMPS = _random_dumps(300)


def _ids(prefix: str, count: int) -> list[str]:
    """Short ids: the generated texts hold NULs and separators."""
    return [f"{prefix}{i}" for i in range(count)]


def test_the_generated_dumps_exercise_the_grammar():
    """Control for the tables below: they must contain fields AND records.

    A generator whose output never parsed to anything would make every
    invariant here vacuously true.
    """
    assert sum(1 for t in DUMPS if diag.parse(t)) > 200
    assert sum(1 for t in DUMPS if diag.sections(t)) > 100
    assert any(isinstance(v, bool) for t in DUMPS for v in diag.parse(t).values())
    assert any(type(v) is int for t in DUMPS for v in diag.parse(t).values())
    assert any(v is None for t in DUMPS for v in diag.parse(t).values())


@pytest.mark.parametrize(
    "text", NOISE + DUMPS, ids=_ids("noise", len(NOISE)) + _ids("dump", len(DUMPS))
)
def test_parse_and_sections_never_raise_and_return_only_documented_types(text):
    fields = diag.parse(text)
    for key, value in fields.items():
        assert isinstance(key, str) and key
        assert value is None or isinstance(value, (bool, int, str))

    records = diag.sections(text)
    for key, body in records.items():
        assert isinstance(key, str) and key
        assert body, "a section exists only because it has at least one record"
        for record in body:
            assert isinstance(record, str)
            assert record == record.strip() and record

    assert isinstance(diag.side_of(fields), str)


@pytest.mark.parametrize("text", DUMPS, ids=_ids("dump", len(DUMPS)))
def test_every_int_renders_back_to_exactly_the_text_written(text):
    """Typing a counter must not renumber it.

    This is the property behind the leading-zero and 20-digit rules: an int is
    only returned when `str()` of it reproduces what the mod wrote, so nothing
    about the reading is lost by typing it. `-0` is the one written form that
    does not survive (it reads as 0); see the owner-decision note in the PR
    that added this file, and `test_negative_zero_reads_as_zero_for_now`.
    """
    written = {}
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line[:1] not in ("", " ", "\t") and ": " in line:
            key, _, value = line.partition(": ")
            written[key] = value.strip()

    for key, value in diag.parse(text).items():
        if type(value) is int and key in written:
            assert str(value) == written[key]


def test_negative_zero_reads_as_zero_for_now():
    """Pins current behaviour, the single exception to the round-trip above.

    .NET writes `(-0.0).ToString()` as `-0`, so a float field can produce it.
    Whether it should stay text (like `007`) or keep reading as 0 is a public
    behaviour change left to the owner.
    """
    assert diag.parse("x: -0\n")["x"] == 0
    assert diag.parse("x: -1\n")["x"] == -1


@pytest.mark.parametrize("text", DUMPS, ids=_ids("dump", len(DUMPS)))
def test_line_endings_do_not_change_the_result(text):
    """Windows writes these files and WSL reads them; LF, CRLF and CR agree."""
    lf = text.replace("\r\n", "\n").replace("\r", "\n")
    for variant in (lf, lf.replace("\n", "\r\n"), lf.replace("\n", "\r")):
        assert diag.parse(variant) == diag.parse(lf)
        assert diag.sections(variant) == diag.sections(lf)


@pytest.mark.parametrize("text", DUMPS, ids=_ids("dump", len(DUMPS)))
def test_indented_records_never_become_fields(text):
    """`parse` is the scalars only: deleting every record line changes nothing."""
    lf = text.replace("\r\n", "\n").replace("\r", "\n")
    scalars_only = "\n".join(
        line for line in lf.split("\n") if not line.startswith((" ", "\t"))
    )
    assert diag.parse(text) == diag.parse(scalars_only)


@pytest.mark.parametrize("text", DUMPS, ids=_ids("dump", len(DUMPS)))
def test_every_section_key_is_a_field_key(text):
    """A record list always hangs off a header `parse` also reports.

    If the two disagreed on what a header is, a caller would get records under
    a key that `fields` has never heard of.
    """
    assert set(diag.sections(text)) <= set(diag.parse(text))


BAD_LINES = [
    "garbage line",
    "key without colon",
    "spaced key: 1",
    ": no key",
    "-leading-dash: 1",
    "\u00e9t\u00e9: 1",
    "\ufeffbom-key: 1",
    "\x00: 1",
    "key_with_underscore: 1",
]


@pytest.mark.parametrize("bad", BAD_LINES)
def test_one_malformed_line_costs_only_itself(bad):
    """Scoped failure: a line that is not `key: value` is dropped ALONE.

    The fields and records on either side of it must arrive exactly as they
    would have without it. Positive control in the same test: the surrounding
    dump parses fully.
    """
    before = "side: client netmode=1\nnpcs: active=1\n  idx=0 name=Guide\n"
    after = "ambient-motes: 5\nitems: active=1\n  idx=3 name=Torch\n"
    clean = before + after
    dirty = before + bad + "\n" + after

    assert diag.parse(clean) == {
        "side": "client netmode=1",
        "npcs": "active=1",
        "ambient-motes": 5,
        "items": "active=1",
    }
    assert diag.parse(dirty) == diag.parse(clean)
    assert diag.sections(dirty) == diag.sections(clean)


def test_a_malformed_header_drops_its_records_rather_than_misfiling_them():
    """Records under a line that is not a header belong to no section.

    The alternative - attaching them to the previous good header - would list
    an item under `npcs`. Both halves are pinned: the orphaned record is
    dropped, and the records under the good header are untouched.
    """
    text = "npcs: active=1\n  idx=0 name=Guide\nnot a header\n  idx=3 name=Torch\n"
    assert diag.sections(text) == {"npcs": ["idx=0 name=Guide"]}


def test_records_before_any_header_are_dropped_not_misfiled():
    text = "  orphan record\n\tanother\nnpcs: active=1\n  idx=0 name=Guide\n"
    assert diag.sections(text) == {"npcs": ["idx=0 name=Guide"]}


def test_blank_lines_inside_a_section_do_not_end_it():
    text = "npcs: active=2\n  idx=0\n\n   \n\tidx=1\n"
    assert diag.sections(text) == {"npcs": ["idx=0", "idx=1"]}


# --- Identifier fields ----------------------------------------------------------

#: Values every non-identifier key WOULD type (int or bool). Zero-padded ids
#: are left out because they stay text under any key; test_diag.py has them.
IDENTIFIER_VALUES = ["43", "True", "false", "-1", "0", "18446744073709551615"]


@pytest.mark.parametrize("field", sorted(diag._TEXT_FIELDS))
@pytest.mark.parametrize("value", IDENTIFIER_VALUES)
def test_an_identifier_field_is_never_typed(field, value):
    """Whatever an identifier looks like, it comes back as the text written."""
    got = diag.parse(f"{field}: {value}\nplain-count: {value}\n")
    assert got[field] == value
    assert type(got[field]) is str
    # Positive control: the same value under a key that is NOT an identifier
    # IS typed, so the exemption is doing the work, not a broken typer.
    assert type(got["plain-count"]) in (int, bool)


@pytest.mark.parametrize("field", sorted(diag._TEXT_FIELDS))
def test_an_identifier_field_still_reads_absence(field):
    """The exemption is from TYPING, not from the absence markers."""
    assert diag.parse(f"{field}: NONE\n")[field] is None


# --- side_of ----------------------------------------------------------------------

SIDE_TABLE = [
    ("side: client netmode=1", "client"),
    ("side: server netmode=2", "server"),
    ("side: singleplayer netmode=0", "singleplayer"),
    ("side: client", "client"),
    ("side: client\tnetmode=1", "client"),
    ("side:    server", "server"),
    ("side: ", "unknown"),
    ("side: NONE", "unknown"),
    ("side: 2", "unknown"),
    ("side: True", "unknown"),
    ("version: 1", "unknown"),
    ("", "unknown"),
]


@pytest.mark.parametrize(("text", "expected"), SIDE_TABLE)
def test_side_is_the_first_word_or_unknown(text, expected):
    assert diag.side_of(diag.parse(text + "\n")) == expected


def test_the_last_side_line_wins_like_every_other_field():
    assert diag.side_of(diag.parse("side: client\nside: server\n")) == "server"
