"""Invariants of the trigger protocol's pure parts, over generated tables.

Table-driven rather than hypothesis: hypothesis is not a dev dependency here.
The rows come from a seeded `random.Random`, so a failure names its input and
reproduces exactly. The alphabet is the point: every delimiter the grammar
has, the whitespace Python and .NET disagree about, the casing exceptions, a
lone surrogate and an astral character - the inputs the hand-written tables
in test_triggers.py and test_player_token.py were missing when they passed.
"""

from __future__ import annotations

import hashlib
import random
import re

import pytest

from tmodloader_mcp import commands as commands_mod
from tmodloader_mcp import triggers

#: The .NET whitespace list, written out again rather than imported, so the
#: properties below do not pass by checking the module against itself. The
#: same list is asserted against `char.IsWhiteSpace` in
#: responder/tests/DevCommandsTests.cs.
DOTNET_WS = (
    "\t\n\v\f\r \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)

#: Characters that are whitespace to Python and not to .NET.
PYTHON_ONLY_WS = "\x1c\x1d\x1e\x1f"

ALPHABET = (
    list("aZ0f9-_.:@#r/")
    + [" ", "\t", "\n", "\r", "\u3000", "\xa0", "\u2028"]
    + list(PYTHON_ONLY_WS)
    + ["\u0130", "\u03a3", "\u212a", "\ud800", "\U0001f600", "\u00e9"]
)

#: Hand-picked rows the generator would find only by luck.
FIXED = [
    "",
    " ",
    "#r-abcd",
    "#r-abc",
    "diag#r-" + "a" * 32,
    "diag#r-" + "a" * 33,
    "diag#R-abcd",
    "diag#r-ABCD",
    "diag@#r-abcd",
    "diag@bob#r-abcd",
    "shot:a:b@c@d#r-0000",
    "@",
    ":",
    "#",
    "diag@bob\x1f",
    "\x1f",
    "\u0130",
    "\u03a3\u0391\u03a3",
    "a" * 5000,
]


def _random_strings(seed: int, count: int, max_len: int) -> list[str]:
    rng = random.Random(seed)
    return [
        "".join(rng.choice(ALPHABET) for _ in range(rng.randint(0, max_len)))
        for _ in range(count)
    ]


PAYLOADS = FIXED + _random_strings(seed=20261215, count=600, max_len=14)

SERVED = commands_mod.CommandSet(
    commands=(
        commands_mod.Command("diag", False, "state dump"),
        commands_mod.Command("shot", True, "one region"),
    )
)


def _failures(rows, check):
    """Every row `check` rejects, as (row, reason) - all of them, not the
    first, so one run shows the whole shape of a regression."""
    bad = []
    for row in rows:
        reason = check(row)
        if reason:
            bad.append((row, reason))
    return bad


def test_parse_is_total_and_its_fields_are_what_the_game_would_hold():
    """Never raises; a parsed request has a non-empty command already in its
    lowered form, fields with no .NET whitespace at either end, and an id only
    of the published shape."""

    def check(payload):
        try:
            request = triggers.parse(payload)
        except Exception as e:  # noqa: BLE001 - the property is that nothing escapes
            return f"raised {e!r}"
        if request is None:
            return None
        if not request.command:
            return "empty command"
        if request.command != triggers._dotnet_lower(request.command):
            return f"command {request.command!r} is not lowercased"
        for field in (request.target, request.argument):
            if field is not None and (not field or field != field.strip(DOTNET_WS)):
                return f"field {field!r} is empty or untrimmed"
        if request.request_id is not None and not re.fullmatch(
            r"r-[0-9a-f]{4,32}", request.request_id
        ):
            return f"id {request.request_id!r} is not an id"
        return None

    assert _failures(PAYLOADS, check) == []
    # Positive control: the table is not all malformed, so the field checks
    # above were reached.
    parsed = [triggers.parse(p) for p in PAYLOADS]
    assert sum(r is not None and r.target is not None for r in parsed) > 20
    assert sum(r is not None and r.argument is not None for r in parsed) > 20
    assert sum(r is not None and r.request_id is not None for r in parsed) >= 3


@pytest.mark.parametrize("pad", [" ", "\r\n", "\u3000", "\xa0\t"])
def test_parse_ignores_dotnet_whitespace_around_the_payload(pad):
    def check(payload):
        if triggers.parse(pad + payload + pad) != triggers.parse(payload):
            return "padding changed the reading"
        return None

    assert _failures(PAYLOADS, check) == []


def test_parse_keeps_what_dotnet_does_not_trim():
    """The other half of the padding property: Python-only whitespace is part
    of the payload, so it changes the reading of a field it touches."""
    for sep in PYTHON_ONLY_WS:
        assert triggers.parse(f"diag@bob{sep}").target == f"bob{sep}"
        assert triggers.parse(f"shot:top{sep}").argument == f"top{sep}"
    # Positive control: the same position with .NET whitespace is trimmed.
    assert triggers.parse("diag@bob\u3000").target == "bob"


#: Fields compose is offered: generated ones, which often cannot survive, and
#: clean ones, which must.
FIELDS = [None, ""] + _random_strings(seed=7, count=120, max_len=8)
CLEAN = ["n43n", "Big Bird", "a.b_c-d", "x" * 40, "bob\x1f", "\x1cbob", "\u0130lker"]


def test_compose_either_refuses_or_writes_what_the_game_reads_back():
    """THE round-trip property: whatever `compose` returns, `parse` hears as
    the request that was meant. And it refuses only with TriggerError."""
    rows = [
        (command, target, argument, request_id)
        for command in ("diag", "shot")
        for target in FIELDS[:40] + CLEAN
        for argument in (None, *FIELDS[40:70], *CLEAN)
        for request_id in (None, "r-abcd")
    ]

    def check(row):
        command, target, argument, request_id = row
        try:
            payload = triggers.compose(
                command,
                target=target,
                argument=argument,
                commands=SERVED,
                request_id=request_id,
            )
        except triggers.TriggerError:
            return None
        except Exception as e:  # noqa: BLE001 - only TriggerError may
            return f"raised {e!r}"
        meant = triggers.Request(command, target, argument, request_id)
        heard = triggers.parse(payload)
        return None if heard == meant else f"{payload!r} heard as {heard}"

    assert _failures(rows, check) == []


def test_compose_accepts_every_field_the_game_would_hear_intact():
    """Positive control for the round trip: it is not satisfied by refusing.
    Fields with no delimiter and no .NET whitespace at either end always go
    through - including ones ending in Python-only whitespace."""
    for field in CLEAN:
        assert triggers.compose("diag", target=field, commands=SERVED) == (
            f"diag@{field}"
        )
        assert triggers.compose("shot", argument=field, commands=SERVED) == (
            f"shot:{field}"
        )
        assert triggers.compose(
            "shot", target=field, argument=field, commands=SERVED, request_id="r-0a1b"
        ) == (f"shot:{field}@{field}#r-0a1b")


NAMES = [None] + PAYLOADS + CLEAN


def test_player_token_is_none_exactly_for_a_name_dotnet_calls_blank():
    def check(name):
        blank = not name or not name.strip(DOTNET_WS)
        token = triggers.player_token(name)
        return None if (token is None) == blank else f"token {token!r}, blank={blank}"

    assert _failures(NAMES, check) == []


def test_every_token_is_one_the_discovery_grammar_matches():
    """A token outside PLAYER_TOKEN_GRAMMAR names a file `captures` and
    heartbeat discovery cannot see - a silent disappearance. Its last four are
    the MD5 of the name as .NET encodes it, so two sides agree on the hash."""
    grammar = re.compile(rf"\A{triggers.PLAYER_TOKEN_GRAMMAR}\Z")

    def check(name):
        token = triggers.player_token(name)
        if token is None:
            return None
        if not grammar.match(token):
            return f"{token!r} is outside the grammar"
        digest = hashlib.md5(triggers._dotnet_utf8(name), usedforsecurity=False)
        if token[-4:] != digest.hexdigest()[:4]:
            return f"{token!r} does not end in the name's digest"
        if triggers.player_token(name) != token:
            return "not deterministic"
        return None

    assert _failures(NAMES, check) == []
    assert sum(triggers.player_token(n) is not None for n in NAMES) > 400


def test_artifact_names_share_the_prefix_and_only_the_answers_carry_a_token():
    shared = triggers.artifacts_for("Biomancy")

    def check(name):
        artifacts = triggers.artifacts_for("Biomancy", name)
        names = artifacts.all
        if len(set(names)) != len(names):
            return f"duplicate names {names}"
        if not all(n.startswith("biomancy-") for n in names):
            return "a name lost the prefix"
        for attr in ("trigger", "capture_lock", "capture_stamp", "commands"):
            if getattr(artifacts, attr) != getattr(shared, attr):
                return f"{attr} picked up a token"
        token = artifacts.token
        for attr in ("result", "diag", "heartbeat", "shot"):
            value = getattr(artifacts, attr)
            if token is not None and f"-{token}." not in value:
                return f"{attr} {value!r} lacks the token"
            if token is None and value != getattr(shared, attr):
                return f"{attr} differs with no token"
        return None

    assert _failures(NAMES, check) == []


@pytest.mark.parametrize("port", [1, 80, 1000, 7777, 7810, 9999, 10000, 65535])
def test_a_server_heartbeat_is_never_read_as_a_clients(port):
    """`heartbeat.client_files` tells clients from servers by the token
    grammar; `port<digits>` must never match it, whatever the digits."""
    client = re.compile(rf"\Abiomancy-hooks-{triggers.PLAYER_TOKEN_GRAMMAR}\.txt\Z")
    assert not client.match(triggers.artifacts_for_server("Biomancy", port).heartbeat)
    # Positive control: a client's heartbeat does match.
    assert client.match(triggers.artifacts_for("Biomancy", "n43n").heartbeat)


@pytest.mark.parametrize(
    ("text", "ready"),
    [
        ("world-ready: True", True),
        ("world-ready: TRUE\r\n", True),
        ("  World-Ready:   true  ", True),
        ("polls: 1\r\nworld-ready: True\r\n", True),
        ("world-ready: True\nworld-ready: False\n", True),  # the first line decides
        ("world-ready: False\nworld-ready: True\n", False),
        ("world-ready:", False),
        ("world-ready: yes", False),
        ("world-ready True", False),
        ("not-world-ready: True", False),
        ("", False),
    ],
)
def test_world_is_ready_table(text, ready):
    assert triggers.world_is_ready(text) is ready


def test_world_is_ready_is_total():
    for text in PAYLOADS:
        assert triggers.world_is_ready(text) in (True, False)


def test_heartbeat_age_boundary_is_inclusive(tmp_path):
    hb = tmp_path / "biomancy-hooks.txt"
    hb.write_text("world-ready: True\n")
    mtime = hb.stat().st_mtime

    assert triggers.heartbeat_is_live(hb, now=mtime + 10.0, max_age=10.0)
    assert not triggers.heartbeat_is_live(hb, now=mtime + 10.5, max_age=10.0)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "ok",
        "error: lowercase",
        " ERROR leading space",
        "ERRORS",
        "REFUSED",
        "IGNORED",
    ],
)
def test_reply_refused_implies_not_ok_and_ok_is_the_prefix_rule(text):
    reply = triggers.Reply("diag", text)
    assert reply.ok is not text.startswith(("ERROR", "REFUSED", "IGNORED"))
    assert not (reply.refused and reply.ok)


@pytest.mark.parametrize(
    "bad",
    ["", "abcd", "r-abc", "r-" + "a" * 33, "R-abcd", "r-ABCD", "r-abcd\n", "r-abcg"],
)
def test_a_request_id_outside_the_grammar_is_refused_as_an_id(bad):
    """Refused by name, before the round trip would refuse it as a payload
    mismatch: the message says what an id is, not that delimiters misparse."""
    with pytest.raises(triggers.TriggerError, match="is not a request id"):
        triggers.compose("diag", commands=SERVED, request_id=bad)

    # Positive control: both ends of the length range go through.
    for good in ("r-abcd", "r-" + "0" * 32):
        assert triggers.compose("diag", commands=SERVED, request_id=good) == (
            f"diag#{good}"
        )
