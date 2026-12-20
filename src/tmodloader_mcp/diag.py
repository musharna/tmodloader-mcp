"""Turn a DevCapture diag dump into structured fields.

WHY THIS IS THE POINT OF THE SERVER

A diag is a flat text file. Driving it from a shell means a `sed` per field,
every time, and every one is a chance to misread. Two real mistakes came from
exactly that: a harness whose control demanded `ambient-motes` be 0 when the
counter is CUMULATIVE and could never return to zero, and a capture that passed
while the thing it photographed had never drawn, because "a file appeared" was
the only thing being checked.

Structured output does not prevent a wrong assertion. It does remove the class
where the assertion was right and the parse was wrong.

Terraria-free and process-free on purpose: everything here is pure text in,
dict out, so it is testable without a game.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Diag:
    """Both halves of a dump: the scalars, and the record lists under them.

    Named fields rather than a tuple. `(fields, records)` reads identically to
    `(records, fields)` at every call site, and this codebase has already paid
    for a positional seam once.

    They are separate because they answer different questions. `fields` says
    `npcs: active=6 mutated=1`; `records` says WHICH six. Returning only the
    first is what this server did until now — it parsed the per-NPC lines and
    dropped them, so a caller could see that something was there and never what.
    """

    fields: dict[str, Any]
    records: dict[str, list[str]]


#: `key: value`, one per line. Values may contain colons (paths do), so the
#: split is on the FIRST colon only.
#:
#: The key class accepts UPPERCASE because this grammar serves two artifacts,
#: not one. It was `[a-z0-9][a-z0-9-]*`, which is every key the diag dump has
#: ever had — and neither `gameMenu` nor `dedServ`, which the heartbeat writes.
#: Those two matched nothing and were dropped in silence, so the field naming
#: the side that wrote the file was invisible to everything downstream. A key
#: pattern is a claim about naming conventions, and this one had learned only
#: one file's.
_LINE = re.compile(r"^(?P<key>[A-Za-z0-9][A-Za-z0-9-]*): ?(?P<value>.*)\Z")

#: Lines the mod emits as "this side has none", which must not be mistaken for
#: a real value. `NONE` is an empty readout; the N/A forms are a side that is
#: structurally unable to answer, which is different from an empty answer.
#:
#: The N/A form is a FAMILY, `N/A (<why>)`, because that is what MOD_CONTRACT.md
#: promises a mod author. It was a set of the two reasons this mod happened to
#: write until 2026-12-19, so `N/A (not loaded)` came back as a string - truthy,
#: and readable as a real value - the moment a mod wrote a third reason. The
#: same drift `_COUNTER` was rewritten to escape: match the documented shape,
#: not the examples seen so far. A bare `N/A` has no reason and is not the form.
_ABSENT = re.compile(r"NONE|N/A \(.+\)")

#: A counter, recognised by the SHAPE OF ITS VALUE rather than by its name.
#: Parsed to int so a caller can compare rather than string-match, which is
#: where `"10" < "9"` bugs come from.
#:
#: This was a list of known counter NAMES until 2026-08-05, and that list drifted
#: the moment the mod renamed one: `creep-drawn` became `creep-converted` plus
#: `creep-census` in 0.8.0, nothing here was told, and both new counters parsed
#: as strings for a whole release. Silent in the worst way — `"0"` is truthy, so
#: a harness control asserting "creep exists" would pass on an empty world.
#:
#: Naming the counters put the burden on this file to keep pace with a mod that
#: gains diag lines faster than it can. The `parse` docstring already refuses
#: that bargain for DROPPING unknown keys; typing by shape refuses it here too.
#:
#: No redundant leading zero: a count is never written `007`, so a zero-padded
#: value is an identifier, and `int()` would silently renumber it.
#:
#: At most 20 digits: no C# integer type prints more (ulong.MaxValue), so a
#: longer run is not a count the mod wrote - and `int()` refuses past 4300.
_COUNTER = re.compile(r"^-?(?:0|[1-9][0-9]{0,19})\Z")

#: A boolean, recognised by shape for the same reason a counter is.
#:
#: The heartbeat is six-elevenths booleans — `armed`, `world-ready`,
#: `capture-ready`, `trigger-exists`, `gameMenu`, `dedServ` — and every one of
#: them arrives as C#'s `bool.ToString()`. Left as text they are all TRUTHY,
#: including `"False"`, so `if hb["armed"]` and `if hb["world-ready"]` both pass
#: on a game that is neither. That is the `"0"` bug above wearing a different
#: artifact: the value is right there, the type makes it unreadable, and nothing
#: fails.
#:
#: Matched case-insensitively to agree with `triggers.world_is_ready`, which has
#: read this same field out of this same file since before there was a parser
#: for it. Two spellings of one rule is how they drift apart.
_BOOLEAN = {"true": True, "false": False}

#: Fields that stay text however numeric they look, because they NAME something
#: rather than count it. `int()` on an identifier is lossy and irreversible: an
#: all-decimal md5 would stop matching the file it names, and a player called
#: "43" would stop matching their own character.
#:
#: This list can drift too — but forgetting an identifier is LOUD (the value
#: changes shape, comparisons against the real string fail) where forgetting a
#: counter was silent. The residual failure mode is the visible one.
#:
#: `world` drifted exactly that way: the shipped template and the
#: `responder/README.md` snippet both write `world: <Main.worldName>`, and a
#: world named `2024` or `True` came back as an int or a bool.
_TEXT_FIELDS = frozenset(
    {
        "version",
        "tmod-md5",
        "player",
        "world",
        "strain-readout",
        "directive",
        "shot-path",
        "world-path",
    }
)


def parse(text: str) -> dict[str, Any]:
    """Parse a diag dump into a dict.

    Unknown keys are kept as strings rather than dropped. The mod gains diag
    lines faster than this server can learn about them, and a parser that
    silently discards what it does not recognise would make a new counter
    invisible to every tool here — which is the same failure as not emitting it.

    Absent markers become None, so `result["strain-readout"] is None` means
    "nothing showing" and cannot be confused with the literal string "NONE".
    """
    out: dict[str, Any] = {}

    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.rstrip()
        if not line or line.startswith(" "):
            # Indented lines are continuations of a list section (npcs, items,
            # strains). Those are handled by `sections`, not here.
            continue

        m = _LINE.match(line)
        if m is None:
            continue

        key = m.group("key")
        value = m.group("value").strip()

        if _ABSENT.fullmatch(value):
            out[key] = None
            continue

        if key not in _TEXT_FIELDS and value.lower() in _BOOLEAN:
            out[key] = _BOOLEAN[value.lower()]
            continue

        if key not in _TEXT_FIELDS and _COUNTER.match(value):
            out[key] = int(value)
            continue

        # Anything else stays exactly as written. A counter reading `unavailable`
        # is a real signal, not something to coerce to 0 — that would read as
        # "nothing happened" — and a composite like `creep-residue` carries its
        # meaning in the whole string.
        out[key] = value

    return out


def sections(text: str) -> dict[str, list[str]]:
    """The indented list bodies, keyed by the header line that introduced them.

    `npcs: active=6 mutated=1` followed by indented `idx=...` lines becomes
    `{"npcs": ["idx=...", ...]}`. Kept separate from `parse` because these are
    lists of records rather than scalars, and a caller usually wants one or the
    other, not both flattened together.
    """
    out: dict[str, list[str]] = {}
    current: str | None = None

    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not raw.strip():
            continue

        if raw.startswith((" ", "\t")):
            if current is not None:
                out.setdefault(current, []).append(raw.strip())
            continue

        m = _LINE.match(raw.rstrip())
        current = m.group("key") if m else None

    return out


def side_of(parsed: dict[str, Any]) -> str:
    """Which side produced this diag: "server", "client" or "singleplayer".

    Precisely: the first word of the `side` line, whatever it is, or "unknown"
    when there is no text `side` line to read (missing, empty, absent marker,
    or typed as a number or a boolean). The three names above are the ones the
    mod writes; this does not check the word against them.

    Read from the `side` line rather than inferred from netmode, because the mod
    writes both and they are the mod's own account of itself. Inferring would
    put this server in the business of duplicating a rule it does not own.
    """
    raw = parsed.get("side")
    if not isinstance(raw, str):
        return "unknown"

    # The line is "singleplayer netmode=0" / "client netmode=1" / "server ...".
    return raw.split()[0] if raw.split() else "unknown"
