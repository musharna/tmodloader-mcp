"""Seeded fuzzing of every parser and decoder of input this package does not write.

WHAT IS FUZZED, AND WHY THESE: each function below reads text or bytes that
arrive from outside this process - a file the game wrote (diag dumps,
heartbeats, the command list, `.plr` headers, logs, log archives, the mod
list), a file a previous run of this package wrote and anything may have
edited since (snapshot manifests, the restore record), or a value an MCP
client sent back (a log fingerprint, a trigger argument, a search limit).

SEEDED `random.Random`, NOT HYPOTHESIS. Hypothesis is not a dev dependency of
this repo (the nightly fuzz job installs it on the side), and adding it would
touch the lockfile. A fixed seed makes every case reproducible from the test
name alone: rerun the test and the same inputs come back.

Every test asserts EXACT values against an expectation built independently of
the code under test where one exists (`plr_fixture`'s own encryptor,
`hashlib`, a hand-written grammar), and carries a positive control: a
known-good input whose exact parse is pinned, so a parser that refused or
returned nothing for everything would fail here too.

The `xfail(strict=True)` tests at the bottom are defects found by this audit.
Each one fails today for the reason in its `reason=`, and `strict=True` turns
the fix into a visible XPASS so the marker has to be removed with it.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import struct
import zipfile
import zlib
from pathlib import Path

import pytest
from plr_fixture import plr_bytes

from tmodloader_mcp import (
    api,
    build,
    captures,
    commands,
    diag,
    heartbeat,
    inventory,
    logs,
    saves,
    triggers,
)
from tmodloader_mcp import config as config_mod
from tmodloader_mcp.session import Session

#: .NET's `Trim` and `ToLowerInvariant` as `triggers` models them for the mod.
#: That model is checked against the real runtime elsewhere (the .NET-derived
#: vectors in `tests/test_triggers.py` and
#: `DevCommandsTests.TheWhitespaceTheHarnessModelsIsExactlyCharIsWhiteSpace`);
#: here it is only the rule the invariants are stated in.
_dotnet_trim = triggers._dotnet_trim
_dotnet_lower = triggers._dotnet_lower

# ---- generators ------------------------------------------------------------

#: Characters that have broken parsers like these before: every delimiter the
#: grammars use, line endings in all three spellings, whitespace that only some
#: `strip`s know about, NUL, case-folding traps, non-ASCII digits, an astral
#: character and both halves of an unpaired surrogate (JSON from an MCP client
#: can carry one; see LESSONS.md 2026-12-08).
HOSTILE = (
    list("abcxyzABCXYZ0123456789")
    + list(" \t:@#-_./\\=,()[]{}\"'")
    + ["\r", "\n", "\r\n", "\x0b", "\x0c", "\x1c", "\x1f", "\x85", "\xa0"]
    + ["\u2028", "\u3000", "\x00", "é", "İ", "ß", "ẞ", "²", "٣", "１"]
    + ["\U0001f600", "\ud800", "\udfff", "NONE", "True", "false", "-0", "007"]
    + ["#r-0a1b", "9" * 25, "N/A (no local player)"]
)


def _text(rng: random.Random, n: int = 40, alphabet=HOSTILE) -> str:
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(0, n)))


def _word(rng: random.Random, lo: int = 1, hi: int = 8, alphabet: str = "") -> str:
    alphabet = alphabet or "abcdefghijklmnopqrstuvwxyz0123456789"
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(lo, hi)))


_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")


# ---- diag.parse / diag.sections -------------------------------------------


def test_diag_parse_is_total_and_every_key_obeys_the_line_grammar():
    rng = random.Random(0xD1A6)
    for _ in range(3000):
        text = _text(rng, 80)
        out = diag.parse(text)
        for key, value in out.items():
            assert _KEY.fullmatch(key), (text, key)
            assert value is None or isinstance(value, bool | int | str), (text, key)
            if isinstance(value, int) and not isinstance(value, bool):
                assert abs(value) < 10**20, (text, key, value)
        # Stable: parsing is a pure function of the text.
        assert diag.parse(text) == out
        assert isinstance(diag.sections(text), dict)

    # Positive control: one dump of every value shape, parsed exactly.
    assert diag.parse(
        "side: client netmode=1\r\n"
        "npcs: 6\n"
        "armed: False\n"
        "player: 43\n"
        "strain-readout: NONE\n"
        "path: C:\\a: b\n"
        "  idx=1 type=2\n"
        "padded: 007\n"
    ) == {
        "side": "client netmode=1",
        "npcs": 6,
        "armed": False,
        "player": "43",
        "strain-readout": None,
        "path": "C:\\a: b",
        "padded": "007",
    }


def _value_and_expectation(rng: random.Random, key: str):
    """A value of a random SHAPE, and what `diag.parse` must turn it into."""
    shape = rng.randrange(7)
    if shape == 0:
        n = rng.choice([0, rng.randint(1, 9), rng.randint(10**18, 10**20 - 1)])
        n = -n if rng.random() < 0.3 else n
        return str(n), n
    if shape == 1:  # zero-padded: an identifier, not a count
        digits = "0" + _word(rng, 1, 5, "0123456789")
        return digits, digits
    if shape == 2:  # 21+ digits: no C# integer prints that many
        digits = "1" + _word(rng, 20, 24, "0123456789")
        return digits, digits
    if shape == 3:
        word = rng.choice(["true", "false"])
        spelled = "".join(c.upper() if rng.random() < 0.5 else c for c in word)
        return spelled, word == "true"
    if shape == 4:
        # MOD_CONTRACT.md's spellings, not diag's own table: `NONE` and any
        # `N/A (<why>)`, including a reason this mod has never written.
        marker = rng.choice(
            [
                "NONE",
                "N/A (never sent to clients)",
                "N/A (no local player)",
                "N/A (not loaded)",
            ]
        )
        return marker, None
    if shape == 5:
        text = _word(rng, 1, 12, "abc xyz=:/\\")
        text = text.strip() or "x"
        return text, text
    return "", ""


def test_diag_values_are_typed_by_shape_whatever_the_line_endings():
    rng = random.Random(0x5A9E)
    for _ in range(400):
        keys = {
            _word(rng, 1, 6) + "-" + _word(rng, 1, 4) for _ in range(rng.randint(1, 9))
        }
        lines, expected = [], {}
        for key in sorted(keys):
            raw, want = _value_and_expectation(rng, key)
            lines.append(f"{key}:{rng.choice(['', ' '])}{raw}")
            expected[key] = want
        # A text field stays text however numeric it looks.
        lines.append("tmod-md5: 0123")
        expected["tmod-md5"] = "0123"
        for ending in ("\n", "\r\n", "\r"):
            got = diag.parse(ending.join(lines) + ending)
            assert got == expected, (ending, lines)


def test_diag_sections_round_trip_generated_record_lists():
    rng = random.Random(0x5EC7)
    for _ in range(400):
        expected: dict[str, list[str]] = {}
        lines = ["  orphan=1 before any header"]
        for _ in range(rng.randint(0, 5)):
            header = _word(rng)
            if header in expected:
                continue
            records = [
                f"idx={rng.randint(0, 999)} name={_word(rng)}"
                for _ in range(rng.randint(1, 4))
            ]
            lines.append(f"{header}: active={len(records)}")
            lines += [rng.choice(["  ", "\t", "    "]) + r for r in records]
            expected[header] = records
        lines.append("trailing: 1")
        text = rng.choice(["\n", "\r\n"]).join(lines)
        assert diag.sections(text) == expected, text


# ---- triggers.parse / compose / player_token / world_is_ready ---------------

_RID = re.compile(r"r-[0-9a-f]{4,32}")


def test_trigger_parse_is_total_and_returns_trimmed_nonempty_fields():
    rng = random.Random(0x7216)
    for _ in range(5000):
        payload = _text(rng, 30)
        got = triggers.parse(payload)
        if got is None:
            continue
        # .NET's ToLowerInvariant and Trim, which the mod applies (master
        # models them in `triggers`); Python's lower/strip differ on U+0130
        # and U+001C-U+001F.
        assert got.command == _dotnet_lower(got.command), payload
        for field in (got.command, got.target, got.argument):
            if field is not None and got.command != "capture":
                assert field and field == _dotnet_trim(field), (payload, got)
        assert "@" not in got.command and ":" not in got.command, (payload, got)
        if got.argument is not None:
            assert "@" not in got.argument, (payload, got)
        if got.request_id is not None:
            assert _RID.fullmatch(got.request_id), (payload, got)

    # Positive control, every rule at once.
    assert triggers.parse("  SHOT : top left @ Bob:2 #r-0a1b ") == triggers.Request(
        "shot", "Bob:2", "top left", "r-0a1b"
    )
    assert triggers.parse("") == triggers.Request("capture")
    assert triggers.parse("shot:@bob") is None
    # The mod's rules, not Python's: U+0130 stays one character when lowered,
    # and U+001F is not whitespace to `Trim`, so it stays on the argument.
    assert triggers.parse("\u0130X : arg\x1f @ Bob") == triggers.Request(
        "\u0130x", "Bob", "arg\x1f"
    )


_SERVED = commands.CommandSet(
    (
        commands.Command("diag", False),
        commands.Command("say", True, "speak"),
        commands.Command("shot", True),
    ),
    tagged_replies=True,
)


def test_compose_either_refuses_or_is_heard_exactly_as_meant():
    rng = random.Random(0xC0DE)
    composed = refused = 0
    for _ in range(5000):
        command = rng.choice(["diag", "say", "SAY", "Shot", "nope"])
        argument = rng.choice([None, _text(rng, 10)])
        target = rng.choice([None, _text(rng, 8)])
        rid = rng.choice(
            [None, "r-" + _word(rng, 4, 32, "0123456789abcdef"), _text(rng, 6)]
        )
        try:
            payload = triggers.compose(
                command, target, argument, commands=_SERVED, request_id=rid
            )
        except triggers.TriggerError:
            refused += 1
            continue
        composed += 1
        known = _SERVED.get(command)
        assert triggers.parse(payload) == triggers.Request(
            known.name, target, argument, rid
        ), payload
    # The generator reaches both outcomes, so neither branch is vacuous.
    assert composed > 200 and refused > 200, (composed, refused)

    # Positive control, exact payload.
    assert (
        triggers.compose(
            "SAY", "Bob", "hi there", commands=_SERVED, request_id="r-abcd"
        )
        == "say:hi there@Bob#r-abcd"
    )


def test_player_token_is_total_and_always_inside_the_capture_grammar():
    grammar = re.compile(rf"\A{triggers.PLAYER_TOKEN_GRAMMAR}\Z")
    rng = random.Random(0x70CE)
    for _ in range(3000):
        name = _text(rng, 20)
        token = triggers.player_token(name)
        if not _dotnet_trim(name):
            assert token is None, repr(name)
            continue
        assert grammar.match(token), (name, token)
        digest = hashlib.md5(triggers._dotnet_utf8(name), usedforsecurity=False)
        assert token.endswith("-" + digest.hexdigest()[:4]), (name, token)
        assert triggers.player_token(name) == token

    # Positive controls: the value MOD_CONTRACT and the triggers docstring
    # spell for this player, and a surrogate PAIR hashing as the character it
    # spells (as .NET's encoder joins it).
    assert triggers.player_token("n43n") == "n43n-003f"
    assert triggers.player_token("\ud83d\ude00x") == triggers.player_token(
        "\U0001f600x"
    )
    assert triggers.player_token("\U0001f600x") == "x-3875"


def test_world_is_ready_agrees_with_the_heartbeat_parser_on_well_formed_files():
    rng = random.Random(0x3EAD)
    agreed_true = 0
    for _ in range(2000):
        fields = {
            "armed": rng.choice(["True", "False"]),
            "dedServ": rng.choice(["True", "False"]),
            "count": str(rng.randint(0, 99)),
        }
        if rng.random() < 0.8:
            fields["world-ready"] = rng.choice(
                ["True", "False", "true", "FALSE", "yes", "", "1"]
            )
        order = list(fields)
        rng.shuffle(order)
        text = rng.choice(["\n", "\r\n"]).join(
            f"{k}:{rng.choice(['', ' '])}{fields[k]}" for k in order
        )
        legacy = triggers.world_is_ready(text)
        assert legacy is (diag.parse(text).get("world-ready") is True), text
        agreed_true += legacy
    assert agreed_true > 100

    assert triggers.world_is_ready("armed: True\r\nworld-ready: True\r\n") is True
    assert triggers.world_is_ready("world-ready: False\n") is False


# ---- heartbeat ---------------------------------------------------------------


def test_heartbeat_read_survives_any_bytes_and_reports_exact_age(tmp_path):
    rng = random.Random(0xBEA7)
    path = tmp_path / "x-hooks.txt"
    for _ in range(300):
        blob = bytes(rng.randrange(256) for _ in range(rng.randint(0, 120)))
        if rng.random() < 0.5:
            blob += b"\ndedServ: " + rng.choice([b"True", b"False", b"maybe"])
        path.write_bytes(blob)
        os.utime(path, (1_000_000.0, 1_000_000.0))
        hb = heartbeat.read(path, now=1_000_030.0, max_age=45.0)
        fields = diag.parse(blob.decode("utf-8", errors="replace"))
        assert hb.present is True
        assert hb.age == 30.0
        assert hb.live is True
        assert hb.fields == fields
        assert hb.side == {True: "server", False: "client"}.get(
            fields.get("dedServ"), "unknown"
        )
        assert isinstance(heartbeat.diagnose(hb), str)

    # Positive control: a stale, ready, armed server heartbeat, exactly.
    path.write_text("dedServ: True\nworld-ready: True\narmed: True\n")
    os.utime(path, (1_000_000.0, 1_000_000.0))
    hb = heartbeat.read(path, now=1_000_046.0, max_age=45.0)
    assert (hb.side, hb.live, hb.world_ready, hb.armed) == ("server", False, True, True)
    # Exactly max_age old is still live: the bound is inclusive.
    assert heartbeat.read(path, now=1_000_045.0, max_age=45.0).live is True
    assert heartbeat.read(tmp_path / "absent.txt").present is False


def test_client_files_finds_every_generated_token_and_never_the_server(tmp_path):
    rng = random.Random(0xC11E)
    names = {_text(rng, 12) for _ in range(60)}
    tokens = {triggers.player_token(n) for n in names} - {None}
    for token in tokens:
        (tmp_path / f"biomancy-hooks-{token}.txt").write_text("")
    (tmp_path / "biomancy-hooks.txt").write_text("")
    decoys = [
        "biomancy-hooks-server.txt",
        "biomancy-hooks-port7810-server.txt",
        "biomancy-hooks.txt.bak",
        "other-hooks.txt",
        "biomancy-hooks-ABC-1234.txt",
        "biomancy-hooks-abc-12345.txt",
    ]
    for decoy in decoys:
        (tmp_path / decoy).write_text("")

    found = heartbeat.client_files(tmp_path, "biomancy")

    assert [p.name for p in found] == sorted(
        [f"biomancy-hooks-{t}.txt" for t in tokens] + ["biomancy-hooks.txt"]
    )
    assert sorted(
        t for t in (heartbeat.player_of(p.name, "biomancy") for p in found) if t
    ) == sorted(tokens)
    assert heartbeat.player_of("biomancy-hooks.txt", "biomancy") is None
    assert len(tokens) > 40


# ---- commands.parse_published ------------------------------------------------


def test_parse_published_round_trips_a_generated_list():
    rng = random.Random(0xC3D5)
    for _ in range(500):
        found: list[commands.Command] = []
        lines = []
        tagged = rng.random() < 0.5
        if tagged:
            lines.append(commands.TAGGED_REPLIES)
        for _ in range(rng.randint(1, 8)):
            name = _word(rng, 1, 10, "abcdefghijklmnopqrstuvwxyzABCXYZ")
            if name.lower() in {c.name for c in found}:
                continue
            takes = rng.random() < 0.5
            flag = "arg" if takes else "noarg"
            flag = "".join(c.upper() if rng.random() < 0.3 else c for c in flag)
            # Summaries with a TAB inside are the xfail at the bottom.
            summary = rng.choice(["", "one summary", " padded "])
            line = f"{rng.choice(['', ' '])}{name}\t{flag}"
            if summary or rng.random() < 0.5:
                line += f"\t{summary}"
            lines.append(line)
            found.append(commands.Command(name.lower(), takes, summary.strip()))
            if rng.random() < 0.2:
                lines.append(rng.choice(["", "   ", "# a comment\twith a tab"]))
        text = rng.choice(["\n", "\r\n"]).join(lines)
        got = commands.parse_published(text)
        assert got.commands == tuple(found), text
        assert got.tagged_replies is tagged, text


def test_parse_published_refuses_garbage_only_with_commands_error():
    rng = random.Random(0xBAD1)
    parsed = refused = 0
    for _ in range(4000):
        text = _text(rng, 40)
        try:
            got = commands.parse_published(text)
        except commands.CommandsError:
            refused += 1
            continue
        parsed += 1
        names = [c.name for c in got.commands]
        assert len(set(names)) == len(names), text
        assert all(n and n == n.lower() for n in names), text
    assert parsed > 100 and refused > 100, (parsed, refused)

    # Positive control, and a name published twice in another casing refused.
    assert commands.parse_published("diag\tnoarg\tstate\nShot\tARG\n") == (
        commands.CommandSet(
            (commands.Command("diag", False, "state"), commands.Command("shot", True))
        )
    )
    with pytest.raises(commands.CommandsError, match="published twice"):
        commands.parse_published("diag\tnoarg\nDIAG\targ\n")


# ---- captures.contained ------------------------------------------------------


def test_contained_refuses_or_resolves_to_a_direct_child(tmp_path):
    root = tmp_path.resolve()
    token = triggers.player_token("n43n")
    rng = random.Random(0xCA97)
    accepted = 0
    for _ in range(3000):
        name = rng.choice(
            [
                _text(rng, 30),
                f"biomancy-shot-{token}-{rng.randint(0, 999):03d}-"
                + _word(rng, 1, 6, "abcxyz"),
                f"biomancy-shot-{token}-{rng.randint(1, 999):03d}-{_text(rng, 4)}.png",
                f"../biomancy-shot-{token}-001-full.png",
                f"{root}/biomancy-shot-{token}-001-full.png",
            ]
        )
        try:
            got = captures.contained(tmp_path, "Biomancy", name, missing_ok=True)
        except captures.CaptureError:
            continue
        accepted += 1
        assert got.parent == root, name
        assert got == root / name, name

    # Every index the harness writes in 001..999, accepted exactly.
    for index in range(1, 1000):
        name = f"biomancy-shot-{token}-{index:03d}-full.png"
        assert captures.contained(tmp_path, "Biomancy", name, missing_ok=True) == (
            root / name
        )
    assert accepted > 0

    # A capture-shaped name is no guarantee: a symlink with that name escapes,
    # which only the resolve-then-compare check can see.
    outside = tmp_path.parent / f"outside-{tmp_path.name}.png"
    outside.write_bytes(b"secret")
    link = tmp_path / f"biomancy-shot-{token}-001-full.png"
    link.symlink_to(outside)
    with pytest.raises(captures.CaptureError, match="outside"):
        captures.contained(tmp_path, "Biomancy", link.name)


# ---- inventory: the .plr header and enabled.json -----------------------------

#: Unicode a character name can hold, minus surrogates: .NET's BinaryWriter
#: cannot write a lone one as UTF-8 anyway (it writes U+FFFD).
_NAME_CHARS = "abcXYZ019 _-.'éßİ日本\U0001f600\x00\t"


def test_player_header_decodes_every_generated_character_exactly():
    rng = random.Random(0x91A7)
    for _ in range(60):
        name = _word(rng, 1, 40, _NAME_CHARS)
        difficulty = rng.choice([0, 1, 2, 3, rng.randint(4, 255)])
        blob = plr_bytes(name, difficulty)
        cut = rng.choice([512, len(blob), 512 + rng.randint(0, 15)])
        assert inventory.parse_player_header(blob[:cut]) == (
            name,
            {0: "classic", 1: "mediumcore", 2: "hardcore", 3: "journey"}.get(
                difficulty
            ),
        ), (name, difficulty, cut)


def test_player_header_corruption_is_only_ever_player_file_error():
    rng = random.Random(0xC0AA)
    good = plr_bytes("Betula_Calamity", 3)[:512]
    assert inventory.parse_player_header(good) == ("Betula_Calamity", "journey")
    outcomes = {"ok": 0, "refused": 0}
    for _ in range(300):
        mode = rng.randrange(3)
        if mode == 0:
            blob = bytes(rng.randrange(256) for _ in range(rng.randint(0, 600)))
        elif mode == 1:
            blob = good[: rng.randint(0, 511)]
        else:
            flipped = bytearray(good)
            at = rng.randrange(len(flipped))
            flipped[at] ^= 1 << rng.randrange(8)
            blob = bytes(flipped)
        try:
            got = inventory.parse_player_header(blob)
        except inventory.PlayerFileError:
            outcomes["refused"] += 1
            continue
        outcomes["ok"] += 1
        assert isinstance(got[0], str) and got[0], blob
        assert got[1] in (None, "classic", "mediumcore", "hardcore", "journey")
    # Short cuts and random bytes are refused; flips past the first block
    # (CBC confines the damage to two blocks) leave the header readable.
    assert outcomes["refused"] > 50 and outcomes["ok"] > 20, outcomes


def _mods_dir(tmp_path: Path, enabled: str | None, built=()) -> Path:
    save = tmp_path / "save"
    (save / "Mods").mkdir(parents=True, exist_ok=True)
    for stale in (save / "Mods").iterdir():
        stale.unlink()
    if enabled is not None:
        (save / "Mods" / "enabled.json").write_text(
            enabled, encoding="utf-8", errors="surrogatepass"
        )
    for name in built:
        (save / "Mods" / f"{name}.tmod").write_bytes(b"")
    return save


def test_mods_reads_any_string_list_exactly_and_refuses_the_rest(tmp_path):
    rng = random.Random(0x40D5)
    for _ in range(200):
        enabled = sorted(
            {_word(rng, 1, 8, "AbcXyz09") for _ in range(rng.randint(0, 5))}
        )
        built = sorted({_word(rng, 1, 8, "AbcXyz09") for _ in range(rng.randint(0, 3))})
        save = _mods_dir(tmp_path, json.dumps(enabled), built)
        assert inventory.mods(save) == [
            inventory.Mod(n, n in enabled, n in built)
            for n in sorted({*enabled, *built})
        ]

    refused = 0
    for _ in range(300):
        text = rng.choice(
            [_text(rng, 30), '{"a": 1}', '"Biomancy"', "[1, 2", "", "null", "3"]
        )
        save = _mods_dir(tmp_path, text)
        try:
            got = inventory.mods(save)
        except inventory.InventoryError:
            refused += 1
            continue
        assert isinstance(got, list), text
    assert refused > 200


# ---- build.interpret ---------------------------------------------------------


def test_build_interpret_counts_are_exact_and_garbage_never_raises():
    rng = random.Random(0xB1D)
    for _ in range(2000):
        out = _text(rng, 60)
        got = build.interpret(out)
        assert 0 <= got.errors < 10**10 and 0 <= got.warnings < 10**10, out
        assert got.game_was_open is ("TML003" in out)
    for _ in range(500):
        errors, warnings = rng.randint(0, 10**10 - 1), rng.randint(0, 10**10 - 1)
        noise = _text(rng, 20, list("abc :.\t")).replace(build.SUCCESS_MARKER, "")
        game_open = rng.random() < 0.2
        out = (
            f"{noise}\n"
            + ("Mod Build error TML003: game is open\n" if game_open else "")
            + f"Compilation finished with {errors} errors, {warnings} warnings\n"
        )
        got = build.interpret(out)
        assert (got.ok, got.errors, got.warnings, got.game_was_open) == (
            errors == 0 and not game_open,
            errors,
            warnings,
            game_open,
        ), out

    # Positive control, and counts the compiler cannot print (a superscript,
    # an Arabic-Indic digit that int() would accept) stay zero.
    for digits in ("²³", "٣"):
        got = build.interpret(f"Compilation finished with {digits} errors, 2 warnings")
        assert (got.errors, got.warnings, got.ok) == (0, 2, True)
    assert build.interpret("Compilation finished with 0 errors and 2 warnings").ok


# ---- api.parse / api.search --------------------------------------------------


def test_api_parse_keeps_exactly_the_three_field_lines():
    rng = random.Random(0xA91)
    for _ in range(2000):
        text = _text(rng, 60, HOSTILE + ["\t", "\t", "\t"])
        # A line ends at LF, with a CRLF's CR dropped, and nowhere else: what
        # the indexer writes. `splitlines` also breaks at U+2028 or U+0085.
        lines = [line.removesuffix("\r") for line in text.split("\n")]
        assert api.parse(text) == [
            api.Member(*line.split("\t")) for line in lines if line.count("\t") == 2
        ], text


def test_api_search_ranks_exact_then_name_then_path_then_type():
    rng = random.Random(0x5EA)
    for _ in range(300):
        members = [
            api.Member(
                f"{_word(rng, 1, 3, 'NSab')}.{_word(rng, 1, 5, 'abRAIN')}"
                + rng.choice(["", f"({_word(rng, 1, 4, 'rainint')})"]),
                rng.choice(api.KINDS),
                _word(rng, 1, 5, "Intrain"),
            )
            for _ in range(rng.randint(0, 30))
        ]
        query = _word(rng, 1, 3, "ainrRA")
        limit = rng.randint(1, 10)
        got = api.search(members, f"  {query} ", limit=limit)
        q = query.lower()

        def rank(m: api.Member, q: str = q) -> int | None:
            if m.name.lower() == q:
                return 0
            if q in m.name.lower():
                return 1
            if q in m.path.lower():
                return 2
            return 3 if q in m.type.lower() else None

        ranked = sorted(
            (rank(m), len(m.path), m.path) for m in members if rank(m) is not None
        )
        assert [(rank(m), len(m.path), m.path) for m in got] == ranked[:limit]

    # Positive control.
    main = api.Member("Terraria.Main.raining", "field", "bool")
    other = api.Member("Terraria.Main.slimeRainKillCount", "field", "int")
    assert api.search([other, main], "raining") == [main]
    with pytest.raises(ValueError, match="needs something to look for"):
        api.search([main], " \t")


# ---- config ------------------------------------------------------------------


def test_windows_path_for_is_exact_for_drive_mounts_and_none_otherwise():
    rng = random.Random(0xC0F)
    for _ in range(3000):
        head = rng.choice(["/mnt/", "/mnt", "/MNT/", "mnt/", "/", ""])
        drive = rng.choice(["c", "D", "z", "cc", "wsl", "1", ""])
        tail = rng.choice(["", "/", "//"]) + _text(rng, 12, list("ab/\\ .$:é"))
        text = head + drive + tail
        path = Path(text)
        got = config_mod.windows_path_for(path)
        s = str(path)
        m = re.fullmatch(r"/mnt/([A-Za-z])(/.*)?", s, flags=re.DOTALL)
        if m is None:
            assert got is None, (text, got)
        else:
            rest = (m.group(2) or "").lstrip("/").replace("/", "\\")
            assert got == f"{m.group(1).upper()}:\\{rest}", (text, got)

    assert (
        config_mod.windows_path_for(Path("/mnt/c/Users/x/Mod")) == "C:\\Users\\x\\Mod"
    )
    assert config_mod.windows_path_for(Path("/mnt/wsl/x")) is None


# ---- saves: names, labels and the manifest reader ----------------------------


def test_world_stem_and_label_rules_are_exact():
    rng = random.Random(0x5A7E)
    label = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
    for _ in range(4000):
        world = _text(rng, 20, HOSTILE + [".wld", ".WLD", "/", "\\"])
        name = re.split(r"[\\/]", world)[-1]
        stem = name[:-4] if name.casefold().endswith(".wld") else name
        if stem:
            assert saves.world_stem(world) == stem, world
        else:
            with pytest.raises(saves.SaveError, match="does not name a world"):
                saves.world_stem(world)

        candidate = _text(rng, 70, list("aZ09._-/ ")) or rng.choice(
            ["AUTO-BEFORE-RESTORE", "Restore-State.JSON", "ok"]
        )
        folded = candidate.casefold()
        if not label.fullmatch(candidate) or folded == "restore-state.json":
            with pytest.raises(saves.SaveError):
                saves._check_label(candidate)
        elif folded == saves.BEFORE_RESTORE:
            with pytest.raises(saves.SaveError, match="reserved"):
                saves._check_label(candidate)
            assert (
                saves._check_label(candidate, reserved_ok=True) == saves.BEFORE_RESTORE
            )
        else:
            assert saves._check_label(candidate) == candidate

    assert saves.world_stem(r"C:\Users\x\Worlds\Test.WLD") == "Test"
    assert saves._check_label("pre-test_1.v2") == "pre-test_1.v2"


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
        world_win=r"C:\Worlds\W.wld",
        taskkill=Path("/taskkill"),
        tasklist=Path("/tasklist"),
        powershell=Path("/powershell"),
    )


def _no_pids(_cfg) -> set[int]:
    return set()


def _json_value(rng: random.Random, depth: int = 0):
    kind = rng.randrange(8 if depth < 3 else 5)
    if kind == 0:
        return None
    if kind == 1:
        return rng.choice([True, False, 0, -1, 1.5, 10**30])
    if kind == 2:
        return rng.choice(["Worlds/W.wld", "../x", "/abs", "C:x", "a\\b", "", "x"])
    if kind == 3:
        return _text(rng, 6)
    if kind == 4:
        return rng.choice(["nan", "inf", "12", " 3 "])
    if kind in (5, 6):
        return [_json_value(rng, depth + 1) for _ in range(rng.randint(0, 3))]
    return {
        rng.choice(["label", "taken", "files", "size", "x"]): _json_value(
            rng, depth + 1
        )
        for _ in range(rng.randint(0, 5))
    }


def test_snapshot_manifest_reader_returns_a_contained_snapshot_or_none(tmp_path):
    cfg = _cfg(tmp_path)
    (cfg.save_dir / "Worlds" / "W.wld").write_bytes(b"w")
    taken = saves.take(cfg, "snap", pids=_no_pids)
    # Positive control: the manifest `take` wrote reads back exactly.
    assert saves.read(cfg, "snap") == taken

    manifest = saves.snapshot_root(cfg) / "snap" / saves.MANIFEST
    rng = random.Random(0x3A1F)
    readable = 0
    for _ in range(1500):
        held = {
            "label": rng.choice(["snap", _json_value(rng)]),
            "taken": rng.choice([1.0, "2", _json_value(rng)]),
            "files": rng.choice([["Worlds/W.wld"], _json_value(rng)]),
            "size": rng.choice([1, "3", _json_value(rng)]),
        }
        for key in list(held):
            if rng.random() < 0.1:
                del held[key]
        body = json.dumps(held) if rng.random() < 0.9 else _text(rng, 30)
        manifest.write_text(body, encoding="utf-8", errors="surrogatepass")
        got = saves.read(cfg, "snap")
        if got is None:
            continue
        readable += 1
        assert all(saves._name_is_contained(n) for n in got.files), body
        assert all(isinstance(n, str) for n in got.files), body
        assert isinstance(got.taken, float) and isinstance(got.size, int), body
    assert readable > 100


def test_name_is_contained_refuses_every_climbing_spelling():
    rng = random.Random(0xC1B)
    for _ in range(4000):
        name = _text(rng, 20, list("ab/\\.:C") + ["..", "../", "Worlds/"])
        segments = name.split("/")
        climbs = (
            not name
            or name[0] in "/\\"
            or "\\" in name
            or re.match(r"[A-Za-z]:", name) is not None
            or ".." in segments
        )
        assert saves._name_is_contained(name) is (not climbs), name
    assert saves._name_is_contained("Players/n43n.plr") is True
    assert saves._name_is_contained("Players/../../etc") is False


# ---- logs --------------------------------------------------------------------


def _log_dir(tmp_path: Path) -> Path:
    (tmp_path / logs.LOG_DIR).mkdir(parents=True, exist_ok=True)
    return tmp_path


def _random_lines(rng: random.Random, count: int) -> bytes:
    pieces = []
    for _ in range(count):
        line = _text(rng, 30, list("abc é日\U0001f600:[]\t")).encode("utf-8")
        pieces.append(line + rng.choice([b"\n", b"\r\n"]))
    return b"".join(pieces)


def test_read_since_reassembles_a_growing_log_exactly_at_line_boundaries(tmp_path):
    root = _log_dir(tmp_path)
    log = root / logs.LOG_DIR / "client.log"
    rng = random.Random(0x10C5)
    for _ in range(60):
        content = _random_lines(rng, rng.randint(0, 20))
        log.write_bytes(content)
        limit = rng.choice([None, rng.randint(1, 8), rng.randint(9, 200)])
        offset, fingerprint, polls = 0, None, 0
        while True:
            polls += 1
            assert polls < 10_000
            if polls <= 20 and rng.random() < 0.2:
                # Append only, as a log grows: finish any half-written line,
                # add whole ones, and maybe leave a new half-written one.
                if content and not content.endswith(b"\n"):
                    content += b" finished\n"
                content += _random_lines(rng, rng.randint(0, 3))
                content += rng.choice([b"", b"half-written \xc3"])
                log.write_bytes(content)
            got = logs.read_since(
                root, "client.log", offset=offset, fingerprint=fingerprint, limit=limit
            )
            assert got.restarted is False
            span = content[offset : got.next_offset]
            assert got.text == span.decode("utf-8", errors="replace")
            at_boundary = got.next_offset == offset or span.endswith(b"\n")
            assert at_boundary or (got.truncated and b"\n" not in span), (
                content,
                offset,
                got,
            )
            if got.next_offset == offset and not got.truncated:
                break
            offset, fingerprint = got.next_offset, got.fingerprint
        whole = content.rfind(b"\n") + 1
        if limit is None or len(content) - whole <= limit:
            # Every whole line consumed; the unterminated tail left waiting.
            assert offset == whole, content
        else:
            # The stated exception: a fragment longer than `limit` is passed
            # through mid-line so that a poll can make progress past it.
            assert whole <= offset <= len(content), content


def _expected_restart(content: bytes, fingerprint: str) -> bool:
    """The rotation rule, stated from `_same_log`'s docstring: anything
    `_fingerprint` could not have written - not `<ASCII digits>:<12 lowercase
    hex>`, or a head of 0 or more than the 4096 bytes it hashes - is no
    information, and no information is not a rotation."""
    shape = re.fullmatch(r"([0-9]{1,9}):([0-9a-f]{12})", fingerprint)
    if shape is None:
        return False
    covered, digest = int(shape.group(1)), shape.group(2)
    if not 0 < covered <= 4096:
        return False
    if covered > len(content):
        return True
    return (
        hashlib.md5(content[:covered], usedforsecurity=False).hexdigest()[:12] != digest
    )


def test_read_since_treats_a_mangled_fingerprint_as_no_information(tmp_path):
    root = _log_dir(tmp_path)
    log = root / logs.LOG_DIR / "client.log"
    content = b"first line\nsecond line\n"
    log.write_bytes(content)
    real = logs.read_since(root, "client.log", offset=0).fingerprint
    # Positive controls: the fingerprint the log itself handed out is the same
    # log; one taken from a different head of the same length is a rotation.
    assert (
        logs.read_since(root, "client.log", offset=0, fingerprint=real).restarted
        is False
    )
    forged = f"{len(content)}:{hashlib.md5(b'x' * len(content)).hexdigest()[:12]}"
    assert logs.read_since(root, "client.log", offset=0, fingerprint=forged).restarted

    rng = random.Random(0xF1E9)
    for _ in range(2000):
        covered = rng.choice(
            [str(rng.randint(-5, 40)), "", " 7", "+3", "1_0", "٣", "x", "1e3"]
        )
        digest = rng.choice(
            ["", real.partition(":")[2], _word(rng, 1, 12, "0123456789abcdef")]
        )
        fingerprint = rng.choice(
            [f"{covered}:{digest}", f"{covered}{digest}", _text(rng, 15)]
        )
        offset = rng.choice([0, 11, len(content), len(content) + 1])
        got = logs.read_since(
            root, "client.log", offset=offset, fingerprint=fingerprint
        )
        restarted = offset > len(content) or _expected_restart(content, fingerprint)
        assert got.restarted is restarted, (fingerprint, offset)
        start = 0 if restarted else offset
        assert got.next_offset == len(content), (fingerprint, offset)
        assert got.text == content[start:].decode()


def test_log_names_that_are_paths_are_refused_before_any_lookup(tmp_path):
    root = _log_dir(tmp_path)
    (root / logs.LOG_DIR / "client.log").write_text("hello\n", encoding="utf-8")
    rng = random.Random(0x1065)
    for _ in range(2000):
        name = _text(rng, 12, list("ab./\\") + [".log", "..", "/", "\x00"])
        is_name = name == Path(name).name and name.endswith(".log")
        for call in (
            lambda name=name: logs.read(root, name),
            lambda name=name: logs.read(root, name, previous=True),
            lambda name=name: logs.read_since(root, name, offset=0),
        ):
            try:
                call()
            except logs.LogMissing:
                assert is_name, name
            except logs.LogError:
                assert not is_name, name
    assert logs.read(root, "client.log") == "hello\n"


def test_tail_filters_before_it_tails_exactly():
    rng = random.Random(0x7A11)
    for _ in range(2000):
        text = _text(rng, 60)
        needle = rng.choice([None, "", "a", "A", "É", "true"])
        lines = rng.randint(0, 12)
        # A log line ends at LF, CRLF or CR and nowhere else, and `contains`
        # is caseless by casefold: `logs.tail`'s documented rules.
        kept = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if kept[-1] == "":
            kept.pop()
        if needle:
            kept = [line for line in kept if needle.casefold() in line.casefold()]
        expected = kept[max(0, len(kept) - lines) :] if lines else []
        assert logs.tail(text, contains=needle, lines=lines) == expected, (text, needle)
    with pytest.raises(ValueError, match="not a number of lines"):
        logs.tail("x", lines=-1)
    assert logs.tail("a\nB\nab\n", contains="A", lines=1) == ["ab"]


# =============================================================================
# DEFECTS FOUND BY THIS AUDIT. A test still marked xfail fails today for the
# reason given; remove the marker with the fix (strict=True turns a fixed bug
# into a failing XPASS). An unmarked one here was fixed on master and now pins
# the fix.
# =============================================================================


def _png() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data))
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\x00\x00"))
        + chunk(b"IEND", b"")
    )


class _FakeCfg:
    """The Config fields `Session.shot` touches (as in test_addressing)."""

    def __init__(self, root: Path):
        self.root = root
        self.mod_name = "Biomancy"
        self.artifacts = triggers.artifacts_for("Biomancy")

    def artifact(self, name: str, *, server: bool) -> Path:
        return self.root / (f"server-{name}" if server else name)


def test_the_thousandth_capture_is_still_a_capture(tmp_path, monkeypatch):
    cfg = _FakeCfg(tmp_path)
    names = triggers.artifacts_for("Biomancy", "n43n")

    def fake_ask(
        self, command, *, argument=None, target=None, server=False, timeout=60.0
    ):
        cfg.artifact(names.shot, server=False).write_bytes(_png())
        return triggers.Reply(command=command, text="ok")

    monkeypatch.setattr(Session, "ask", fake_ask)
    sess = Session(cfg=cfg, mode="server_client", port=1, player="n43n")
    stem = names.shot.removesuffix(".png")
    (tmp_path / f"{stem}-998-full.png").write_bytes(_png())

    # Positive control: capture 999 is named, listed and read back.
    kept = sess.shot("full", timeout=5.0)
    assert kept.name == f"{stem}-999-full.png"
    assert kept.name in captures.available(tmp_path, "Biomancy")
    assert captures.read(tmp_path, "Biomancy", kept.name) == _png()

    # The next one is the thousandth, which the same harness wrote.
    kept = sess.shot("full", timeout=5.0)
    assert kept.name == f"{stem}-1000-full.png"
    assert captures.read(tmp_path, "Biomancy", kept.name) == _png()
    assert kept.name in captures.available(tmp_path, "Biomancy")


def test_a_fingerprint_claiming_a_huge_head_is_no_information_not_a_crash(tmp_path):
    root = _log_dir(tmp_path)
    (root / logs.LOG_DIR / "client.log").write_bytes(b"one\ntwo\n")
    real = logs.read_since(root, "client.log", offset=4)
    # Positive control: a head longer than the file is a rotation, as the
    # docstring says ("the file cannot even hold the head it used to have").
    assert logs.read_since(
        root, "client.log", offset=4, fingerprint="9:" + "0" * 12
    ).restarted
    assert (
        logs.read_since(root, "client.log", offset=4, fingerprint=real.fingerprint).text
        == "two\n"
    )

    # A head no fingerprint can cover is one this server never wrote, so it
    # is NO INFORMATION (the docstring's rule for a mangled value): the read
    # resumes at the offset instead of crashing on a read of that size.
    got = logs.read_since(
        root, "client.log", offset=4, fingerprint="99999999999999999999:abcdef012345"
    )
    assert (got.restarted, got.text) == (False, "two\n")


def test_a_corrupt_newest_archive_is_a_log_error(tmp_path):
    root = _log_dir(tmp_path)
    old = root / logs.LOG_DIR / logs.ARCHIVE_DIR
    old.mkdir()
    with zipfile.ZipFile(old / "run1.zip", "w") as archive:
        archive.writestr("client.log", "previous run\n")
    os.utime(old / "run1.zip", (1_000, 1_000))
    # Positive control: the well-formed archive is read.
    assert logs.read(root, "client.log", previous=True) == "previous run\n"

    whole = (old / "run1.zip").read_bytes()
    (old / "run2.zip").write_bytes(whole[: len(whole) // 2])
    os.utime(old / "run2.zip", (2_000, 2_000))
    with pytest.raises(logs.LogError):
        logs.read(root, "client.log", previous=True)


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason="inventory.mods catches JSONDecodeError but not the plain ValueError "
    "json.loads raises for an integer over 4300 digits, so enabled.json leaks it "
    "instead of InventoryError naming the file",
)
def test_an_enabled_json_with_a_huge_number_is_an_inventory_error(tmp_path):
    save = _mods_dir(tmp_path, '["Biomancy"]')
    assert inventory.mods(save) == [inventory.Mod("Biomancy", True, False)]

    save = _mods_dir(tmp_path, "[" + "1" * 5000 + "]")
    with pytest.raises(inventory.InventoryError, match="enabled.json"):
        inventory.mods(save)


@pytest.mark.xfail(
    strict=True,
    raises=RecursionError,
    reason="inventory.mods lets json.loads' RecursionError on a deeply nested "
    "enabled.json escape instead of raising InventoryError naming the file",
)
def test_a_deeply_nested_enabled_json_is_an_inventory_error(tmp_path):
    # Positive controls: a list is read, and malformed JSON is refused by name.
    assert inventory.mods(_mods_dir(tmp_path, '["A"]')) == [
        inventory.Mod("A", True, False)
    ]
    with pytest.raises(inventory.InventoryError, match="enabled.json"):
        inventory.mods(_mods_dir(tmp_path, "[[1, 2"))

    save = _mods_dir(tmp_path, "[" * 100_000 + "]" * 100_000)
    with pytest.raises(inventory.InventoryError, match="enabled.json"):
        inventory.mods(save)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="inventory.mods str()s every enabled.json entry, so null, 1.5 and "
    "{...} are reported as enabled mods named 'None', '1.5' and \"{'a': 1}\"",
)
def test_enabled_json_entries_that_are_not_names_are_not_reported_as_mods(tmp_path):
    save = _mods_dir(tmp_path, '["Biomancy"]')
    assert [m.name for m in inventory.mods(save)] == ["Biomancy"]

    save = _mods_dir(tmp_path, '["Biomancy", null, 1.5, {"a": 1}]')
    try:
        names = [m.name for m in inventory.mods(save)]
    except inventory.InventoryError:
        return  # refusing the file is an acceptable fix too
    assert names == ["Biomancy"], names


def test_a_deeply_nested_manifest_is_an_absent_snapshot(tmp_path):
    cfg = _cfg(tmp_path)
    (cfg.save_dir / "Worlds" / "W.wld").write_bytes(b"w")
    good = saves.take(cfg, "good", pids=_no_pids)
    saves.take(cfg, "bad", pids=_no_pids)
    (saves.snapshot_root(cfg) / "bad" / saves.MANIFEST).write_text("{ not json")
    # Positive control: an unparseable manifest is absent, and listing goes on.
    assert saves.read(cfg, "bad") is None
    assert saves.listing(cfg) == (good,)

    (saves.snapshot_root(cfg) / "bad" / saves.MANIFEST).write_text(
        "[" * 100_000 + "]" * 100_000
    )
    assert saves.read(cfg, "bad") is None
    assert saves.listing(cfg) == (good,)


def test_a_restore_record_naming_a_non_label_is_a_save_error(tmp_path):
    cfg = _cfg(tmp_path)
    (cfg.save_dir / "Worlds" / "W.wld").write_bytes(b"w")
    saves.take(cfg, "first", pids=_no_pids)
    record = saves.snapshot_root(cfg) / saves.RESTORE_STATE

    # Positive control: a well-formed "mixed" record lets the retry through.
    record.write_text(json.dumps({"state": "mixed", "from": "first", "undo": None}))
    assert saves.restore(cfg, "first", pids=_no_pids).files == ("Worlds/W.wld",)

    record.write_text(json.dumps({"state": "mixed", "from": 5, "undo": None}))
    with pytest.raises(saves.SaveError, match="restore record"):
        saves.restore(cfg, "first", pids=_no_pids)


def test_a_negative_search_limit_is_refused():
    members = [api.Member(f"Terraria.Main.rain{i}", "field", "int") for i in range(5)]
    assert len(api.search(members, "rain", limit=5)) == 5
    assert api.search(members, "rain", limit=1) == [members[0]]

    with pytest.raises(ValueError):
        api.search(members, "rain", limit=-1)


def test_a_published_summary_with_a_tab_is_taken_whole():
    # What DevCommandRegistry.Publish writes for Register("say", true,
    # "say\tsomething", ...): name, TAB, arg, TAB, the summary as registered
    # (Register replaces only '\r' and '\n'), newline.
    published = (
        "# commands served by this responder, written at load\n"
        "# replies: tagged\n"
        "# name\targ|noarg\tsummary\n"
        "diag\tnoarg\tstate dump\n"
        "say\targ\tsay\tsomething\n"
    )
    got = commands.parse_published(published)
    # Positive control: the tab-free line and the capability read exactly.
    assert got.get("diag") == commands.Command("diag", False, "state dump")
    assert got.tagged_replies is True

    assert got.get("say") == commands.Command("say", True, "say\tsomething")
