"""Invariants of the command-list reader, over seeded generated tables.

`hypothesis` is not a dev dependency of this repo, so these are table driven:
each case is drawn from a fixed-seed `random.Random`, which keeps every run (and
every failure) reproducible from its id alone.

The writer below copies `DevCommandRegistry.Publish` line for line - the format
on the C# side is pinned by `DevCommandRegistryTests`, and the captured bytes in
`test_commands.PUBLISHED` are the real-artifact check that the two agree. What
this file adds is breadth: names, flags and summaries the one captured list does
not happen to contain, tabs and punctuation in summaries above all.
"""

from __future__ import annotations

import random
import string

import pytest

from tmodloader_mcp import commands as commands_mod

#: What `Register` lets through into a summary: anything but CR and LF, trimmed.
#: Tabs are in here on purpose - the mod keeps them, and the reader dropped every
#: field after the first one until the summary was split off whole.
_SUMMARY_ALPHABET = string.ascii_letters + string.digits + " \t.,:;()@#-|'\"é→"


def _publish(entries: list[tuple[str, bool, str]], *, tagged: bool = True) -> str:
    """`DevCommandRegistry.Publish`, transcribed."""
    out = ["# commands served by this responder, written at load\n"]
    if tagged:
        out.append("# replies: tagged\n")
    out.append("# name\targ|noarg\tsummary\n")
    for name, takes, summary in entries:
        out.append(f"{name}\t{'arg' if takes else 'noarg'}\t{summary}\n")
    return "".join(out)


def _name(rng: random.Random) -> str:
    # Register admits letters and digits only, lowercased before publishing.
    return "".join(
        rng.choice(string.ascii_lowercase + string.digits)
        for _ in range(rng.randint(1, 12))
    )


def _summary(rng: random.Random) -> str:
    raw = "".join(rng.choice(_SUMMARY_ALPHABET) for _ in range(rng.randint(0, 40)))
    return raw.strip()  # Register trims, so a published summary is never padded


def _entries(seed: int) -> list[tuple[str, bool, str]]:
    rng = random.Random(seed)
    names: dict[str, None] = {}
    for _ in range(rng.randint(1, 25)):
        names.setdefault(_name(rng))
    return [(n, rng.random() < 0.3, _summary(rng)) for n in names]


SEEDS = range(60)


@pytest.mark.parametrize("seed", SEEDS)
def test_what_the_mod_publishes_is_what_is_read_back(seed):
    """Round trip: every name, flag and summary, in registration order."""
    entries = _entries(seed)
    tagged = seed % 2 == 0

    served = commands_mod.parse_published(_publish(entries, tagged=tagged))

    assert [(c.name, c.takes_argument, c.summary) for c in served.commands] == entries
    assert served.tagged_replies is tagged
    assert served.names == tuple(n for n, _, _ in entries)
    assert served.taking_an_argument == tuple(n for n, t, _ in entries if t)
    assert len(served) == len(entries)


@pytest.mark.parametrize("seed", SEEDS)
def test_every_published_name_resolves_under_any_casing(seed):
    entries = _entries(seed)
    served = commands_mod.parse_published(_publish(entries))
    rng = random.Random(seed)

    for name, takes, summary in entries:
        shouted = "".join(c.upper() if rng.random() < 0.5 else c for c in name)
        assert shouted in served
        assert served.get(shouted) == commands_mod.Command(name, takes, summary)

    # Negative half: a name the list does not hold is not found under any
    # spelling, and a non-string is never "in" the set.
    absent = "x" * 13  # longer than any generated name
    assert absent not in served and served.get(absent.upper()) is None
    assert None not in served and 7 not in served


@pytest.mark.parametrize("seed", SEEDS)
def test_line_endings_comments_and_blank_lines_change_nothing(seed):
    """CRLF (a file passed through a Windows tool), blank lines and comments
    anywhere in the list read exactly as the plain LF list does."""
    entries = _entries(seed)
    plain = commands_mod.parse_published(_publish(entries))

    rng = random.Random(seed)
    noisy = []
    for line in _publish(entries).splitlines(keepends=True):
        if rng.random() < 0.3:
            noisy.append(rng.choice(["\n", "   \n", "# an aside\n", "\t# x\tnoarg\n"]))
        noisy.append(line)
    text = "".join(noisy)

    assert commands_mod.parse_published(text) == plain
    assert commands_mod.parse_published(text.replace("\n", "\r\n")) == plain


@pytest.mark.parametrize("seed", SEEDS)
def test_a_name_published_twice_under_any_casing_is_refused(seed):
    entries = _entries(seed)
    rng = random.Random(seed)
    name, _, _ = rng.choice(entries)
    again = (name.upper(), rng.random() < 0.5, "second handler")

    # Positive control: the list without the repeat reads.
    assert len(commands_mod.parse_published(_publish(entries))) == len(entries)

    with pytest.raises(commands_mod.CommandsError) as e:
        commands_mod.parse_published(_publish([*entries, again]))

    assert repr(name) in str(e.value)
    assert not isinstance(e.value, commands_mod.CommandsMissing)


_BROKEN_LINES = [
    "diag",  # no tab
    "diag noarg state",  # spaces, not tabs
    "\tnoarg\tstate",  # empty name
    "   \tnoarg\tstate",  # blank name
    "diag\t",  # empty flag
    "diag\tmaybe\tstate",  # unknown flag
    "diag\t\tnoarg\tstate",  # flag shifted a column right
]


@pytest.mark.parametrize("seed", range(20))
@pytest.mark.parametrize("broken", _BROKEN_LINES)
def test_one_unreadable_line_anywhere_is_an_error_naming_that_line(seed, broken):
    """Never a skip: wherever the bad line sits, the read fails and says which
    line it was, counting the header comments the mod writes above it."""
    entries = _entries(seed)
    lines = _publish(entries).splitlines(keepends=True)
    at = random.Random(seed).randint(0, len(lines))
    lines.insert(at, broken + "\n")

    # Positive control: without the inserted line the same list reads.
    assert len(commands_mod.parse_published(_publish(entries))) == len(entries)

    with pytest.raises(commands_mod.CommandsError) as e:
        commands_mod.parse_published("".join(lines))

    assert f"line {at + 1} " in str(e.value)
    assert not isinstance(e.value, commands_mod.CommandsMissing)


@pytest.mark.parametrize(
    ("line", "tagged"),
    [
        ("# replies: tagged", True),
        ("   # replies: tagged   ", True),  # padding is not part of the line
        ("# replies: tagged\r", True),  # a CRLF file
        ("#replies: tagged", False),  # the contract is the exact spelling
        ("# replies: TAGGED", False),
        ("# replies: tagged, maybe", False),
        ("# replies: plain", False),
    ],
)
def test_only_the_exact_capability_line_advertises_tagged_replies(line, tagged):
    served = commands_mod.parse_published(f"{line}\ndiag\tnoarg\tstate\n")

    assert served.tagged_replies is tagged
    assert served.names == ("diag",)  # the line is a comment either way


@pytest.mark.parametrize("seed", range(20))
def test_read_agrees_with_parse_published_for_a_file_on_disk(tmp_path, seed):
    """`read` is the parser behind a file read, nothing more, and decodes as
    the mod encodes: UTF-8, with summaries outside ASCII intact."""
    entries = _entries(seed)
    path = tmp_path / "biomancy-commands.txt"
    path.write_bytes(_publish(entries).encode("utf-8"))

    assert commands_mod.read(path) == commands_mod.parse_published(_publish(entries))


def test_a_directory_where_the_list_belongs_is_no_list(tmp_path):
    """Nothing can have published a directory, so it reads as absence."""
    path = tmp_path / "biomancy-commands.txt"
    path.mkdir()

    with pytest.raises(commands_mod.CommandsMissing):
        commands_mod.read(path)

    # Positive control: a file at the next path over reads.
    real = tmp_path / "other-commands.txt"
    real.write_text("diag\tnoarg\tstate\n", encoding="utf-8")
    assert commands_mod.read(real).names == ("diag",)
