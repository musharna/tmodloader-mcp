"""Serialization audit: every format this harness writes and reads back.

Covers the trigger payload (Python `compose`/`parse` against the C# parser),
the player token both sides derive independently, the published command list,
the heartbeat body, the capture lock and stamp, the snapshot manifest and the
restore record (JSON), the log resume offset and fingerprint, the `.plr` name
and `enabled.json`.

THE C# VECTORS ARE MEASURED, NOT ASSUMED. Every expected value attributed to
the mod below was printed by the responder's own `DevArtifacts.PlayerToken`,
`DevCommands.Parse` and `DevCommandRegistry.Publish`, compiled from
`responder/*.cs` into a console app and run on .NET 8.0.134 (ICU 74, the same
globalization stack tModLoader's runtime uses on Windows 10+). A fixture
written from belief could not fail on the belief; these were read off the real
encoder.

Tests marked `xfail(strict=True)` reproduce a real bug: they fail on the
current code for the reason in `reason=`, and will turn into an unexpected
pass, which fails the suite, the day the bug is fixed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from plr_fixture import plr_bytes

from tmodloader_mcp import commands as commands_mod
from tmodloader_mcp import config as config_mod
from tmodloader_mcp import heartbeat, inventory, logs, saves, session, triggers
from tmodloader_mcp.triggers import Request

# ---- shared fixtures -------------------------------------------------------

#: What `DevCommandRegistry.Publish` wrote for
#:   Register("spawn", true,  "Spawn an NPC.\tUsage: spawn:<type>", ...)
#:   Register("diag",  false, "line one\nline two", ...)
#: byte for byte, as printed by the real C# (see the module docstring). The
#: registry flattens the newline in a summary; it does NOT touch a tab.
PUBLISHED_BY_CSHARP = (
    "# commands served by this responder, written at load\n"
    "# replies: tagged\n"
    "# name\targ|noarg\tsummary\n"
    "spawn\targ\tSpawn an NPC.\tUsage: spawn:<type>\n"
    "diag\tnoarg\tline one line two\n"
)

#: A command list with the verbs the trigger tests compose.
SERVED = commands_mod.parse_published(
    "# replies: tagged\n"
    "capture\tnoarg\tTake a picture.\n"
    "diag\tnoarg\tDump the diag.\n"
    "say\targ\tSay something.\n"
    "shot\targ\tPhotograph a region.\n"
)

WORLD = "TestWorld"


def _no_pids(_cfg: config_mod.Config) -> set[int]:
    return set()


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
        world_win=rf"C:\Worlds\{WORLD}.wld",
        taskkill=Path("/taskkill"),
        tasklist=Path("/tasklist"),
        powershell=Path("/powershell"),
    )


def _populate(cfg: config_mod.Config, players: dict[str, bytes]) -> None:
    (cfg.save_dir / "Worlds" / f"{WORLD}.wld").write_bytes(b"world-v1")
    (cfg.save_dir / "Worlds" / f"{WORLD}.twld").write_bytes(b"tmod-v1")
    for name, body in players.items():
        (cfg.save_dir / "Players" / name).write_bytes(body)


# ---- the trigger payload: Python's model against the C# parser -------------

#: payload -> (verb, target, argument, id) exactly as `DevCommands.Parse`
#: returned it on .NET 8. `None` verb is the C# `Malformed`, which the Python
#: model reports as `parse(...) is None`.
CSHARP_PARSE = [
    ("say:a:b@Bob", ("say", "Bob", "a:b", None)),
    ("diag@\u0130rem", ("diag", "\u0130rem", None, None)),
    ("shot:top#r-abcd", ("shot", None, "top", "r-abcd")),
    ("  diag  ", ("diag", None, None, None)),
    ("diag#r-ABCD", ("diag#r-abcd", None, None, None)),
    ("say:x #r-beef@y", ("say", "y", "x #r-beef", None)),
    ("say:hi@Bob #r-0123", ("say", "Bob", "hi", "r-0123")),
    ("#r-beef", ("capture", None, None, "r-beef")),
    ("say:\u00e9t\u00e9@Zo\u00eb", ("say", "Zo\u00eb", "\u00e9t\u00e9", None)),
    ("DIAG@Bob", ("diag", "Bob", None, None)),
]


@pytest.mark.parametrize("payload,heard", CSHARP_PARSE)
def test_the_python_parser_hears_what_the_csharp_parser_heard(payload, heard):
    verb, target, argument, request_id = heard
    assert triggers.parse(payload) == Request(verb, target, argument, request_id)


def test_an_unaddressed_payload_is_malformed_on_both_sides():
    # C# returned Malformed (verb null) for "diag@"; the model says None.
    assert triggers.parse("diag@") is None
    # Positive control: the same verb addressed to somebody parses.
    assert triggers.parse("diag@Bob") == Request("diag", "Bob", None, None)


def test_a_unicode_payload_composes_reads_back_and_lands_as_utf8(tmp_path):
    payload = triggers.compose(
        "say",
        target="Zo\u00eb",
        argument="\u00e9t\u00e9 \U0001f600",
        commands=SERVED,
        request_id="r-0123abcd",
    )
    assert payload == "say:\u00e9t\u00e9 \U0001f600@Zo\u00eb#r-0123abcd"
    assert triggers.parse(payload) == Request(
        "say", "Zo\u00eb", "\u00e9t\u00e9 \U0001f600", "r-0123abcd"
    )

    # The bytes on disk are UTF-8 with no BOM, which is what `File.ReadAllText`
    # reads without guessing.
    trigger = tmp_path / "yours-capture.trigger"
    session._claim_atomically(trigger, payload)
    assert trigger.read_bytes() == payload.encode("utf-8")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["yours-capture.trigger"]

    # Negative, same slot: an occupied trigger is refused, not overwritten.
    with pytest.raises(session.SlotBusy):
        session._claim_atomically(trigger, "diag")
    assert trigger.read_bytes() == payload.encode("utf-8")


@pytest.mark.parametrize(
    "argument",
    [
        "top@left",  # `@` would steal the target
        " top",  # the mod trims every field
        "top\u3000",  # .NET's Trim removes U+3000 too, so the mod hears "top"
    ],
)
def test_an_argument_that_would_not_read_back_is_refused(argument):
    with pytest.raises(triggers.TriggerError, match="would not be read back"):
        triggers.compose(
            "shot", argument=argument, commands=SERVED, request_id="r-beef"
        )
    # Positive control: the plain argument composes under the same id.
    assert (
        triggers.compose("shot", argument="top", commands=SERVED, request_id="r-beef")
        == "shot:top#r-beef"
    )


def test_an_information_separator_is_not_whitespace_to_the_mod():
    """U+001F is whitespace to Python's `str.strip` but not to .NET's `Trim`,
    which is what the mod parses with (`DevCommandsTests` asserts the real
    runtime keeps `hi\\u001f` as the argument). The model trims as the mod does,
    so the argument reads back whole and is composed, not refused."""
    payload = triggers.compose(
        "shot", argument="top\x1f", commands=SERVED, request_id="r-beef"
    )
    assert payload == "shot:top\x1f#r-beef"
    assert triggers.parse(payload) == Request("shot", None, "top\x1f", "r-beef")
    # Negative control, same field: whitespace the mod does trim is refused.
    with pytest.raises(triggers.TriggerError, match="would not be read back"):
        triggers.compose(
            "shot", argument="top\u3000", commands=SERVED, request_id="r-beef"
        )


# ---- the player token: one name, two encoders ------------------------------

#: name -> token, as printed by the real `DevArtifacts.PlayerToken`.
DOTNET_TOKENS_THAT_AGREE = [
    ("n43n", "n43n-003f"),
    ("Big Bird", "big-bird-44a3"),
    ("Kelvin\u212a", "kelvink-864c"),  # KELVIN SIGN lowers to ASCII k on both
    ("caf\u00e9", "caf-0711"),
    ("\u03a3\u03a3", "player-386a"),
    ("Bob\x1f", "bob-b17d"),
    ("\x85", None),  # NEL is whitespace to both
]


@pytest.mark.parametrize("name,token", DOTNET_TOKENS_THAT_AGREE)
def test_the_token_matches_the_mods_own_encoder(name, token):
    assert triggers.player_token(name) == token


def test_a_token_names_a_heartbeat_that_reads_back_as_that_token(tmp_path):
    for name, token in DOTNET_TOKENS_THAT_AGREE:
        if token is None:
            continue
        written = triggers.artifacts_for("Yours", name).heartbeat
        assert written == f"yours-hooks-{token}.txt"
        (tmp_path / written).write_text("dedServ: False\n", encoding="utf-8")

    # The dedicated server's heartbeat sits beside them and is NOT a client.
    (tmp_path / "yours-hooks-server.txt").write_text("dedServ: True\n")
    found = heartbeat.client_files(tmp_path, "yours")
    assert [heartbeat.player_of(p.name, "yours") for p in found] == sorted(
        t for _, t in DOTNET_TOKENS_THAT_AGREE if t is not None
    )


def test_a_turkish_dotted_capital_i_tokenises_as_the_mod_does():
    # Positive control: the undotted spelling already agrees.
    assert triggers.player_token("Irem") == "irem-68e8"
    # .NET 8 / ICU: "\u0130rem".ToLowerInvariant() == "\u0130rem", and U+0130
    # is not [a-z0-9], so the slug is "rem". Python's "\u0130".lower() is
    # "i\u0307", which slugs to "i-rem".
    assert triggers.player_token("\u0130rem") == "rem-f8f4"
    assert triggers.player_token("\u0130") == "player-1a31"


def test_a_name_of_information_separators_is_not_blank_to_the_mod():
    # Positive control: a name both sides call blank.
    assert triggers.player_token("\x85") is None
    # .NET 8: DevArtifacts.PlayerToken("\x1c") == "player-0398".
    assert triggers.player_token("\x1c") == "player-0398"


# ---- the published command list --------------------------------------------


def test_the_list_the_csharp_registry_publishes_reads_back():
    published = commands_mod.parse_published(PUBLISHED_BY_CSHARP)
    assert published.tagged_replies is True
    assert published.names == ("spawn", "diag")
    assert published.get("DIAG") == commands_mod.Command(
        name="diag", takes_argument=False, summary="line one line two"
    )
    assert published.taking_an_argument == ("spawn",)

    # Negative: a line the registry could never write is refused, not skipped.
    with pytest.raises(commands_mod.CommandsError, match="neither 'arg' nor"):
        commands_mod.parse_published("diag\tmaybe\tx\n")


def test_a_summary_holding_a_tab_is_taken_whole():
    spawn = commands_mod.parse_published(PUBLISHED_BY_CSHARP).get("spawn")
    # Positive control: the name and flag survive.
    assert spawn is not None
    assert (spawn.name, spawn.takes_argument) == ("spawn", True)
    assert spawn.summary == "Spawn an NPC.\tUsage: spawn:<type>"


def test_the_list_on_disk_reads_back_through_crlf_and_bad_bytes(tmp_path):
    path = tmp_path / "yours-commands.txt"
    path.write_bytes(
        PUBLISHED_BY_CSHARP.replace("\n", "\r\n").encode("utf-8")
        + b"say\targ\tsay \xff it\r\n"
    )
    read = commands_mod.read(path)
    assert read.names == ("spawn", "diag", "say")
    assert read.get("say").summary == "say \ufffd it"
    assert read.get("diag").summary == "line one line two"

    # Negative: an absent list is the specific "no responder" error.
    with pytest.raises(commands_mod.CommandsMissing):
        commands_mod.read(tmp_path / "nothing.txt")


# ---- the heartbeat body ----------------------------------------------------

#: `DevResponder.WriteHeartbeatIfStale`'s body, with C#'s `bool.ToString()`.
HEARTBEAT_BODY = (
    "hooks-seen: PostUpdateEverything,PostDrawTiles\n"
    "gameMenu: False\n"
    "dedServ: False\n"
    "savepath: C:\\Users\\me\\Documents\\My Games\\Terraria\\tModLoader\n"
    "trigger-path: C:\\Users\\me\\Documents\\My Games\\Terraria\\tModLoader"
    "\\yours-capture.trigger\n"
    "trigger-exists: False\n"
    "world-ready: True\n"
    "capture-ready: True\n"
    "armed: True\n"
    "polls: 18446744073709551615\n"
    "written: 12:34:56Z\n"
)

HEARTBEAT_FIELDS = {
    "hooks-seen": "PostUpdateEverything,PostDrawTiles",
    "gameMenu": False,
    "dedServ": False,
    "savepath": "C:\\Users\\me\\Documents\\My Games\\Terraria\\tModLoader",
    "trigger-path": "C:\\Users\\me\\Documents\\My Games\\Terraria\\tModLoader"
    "\\yours-capture.trigger",
    "trigger-exists": False,
    "world-ready": True,
    "capture-ready": True,
    "armed": True,
    "polls": 18446744073709551615,
    "written": "12:34:56Z",
}


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_the_heartbeat_the_mod_writes_reads_back_typed(tmp_path, newline):
    path = tmp_path / "yours-hooks-n43n-003f.txt"
    path.write_bytes(HEARTBEAT_BODY.replace("\n", newline).encode("utf-8"))
    now = path.stat().st_mtime + 1.0

    hb = heartbeat.read(path, now=now)
    assert hb.fields == HEARTBEAT_FIELDS
    assert (hb.side, hb.present, hb.live, hb.age) == ("client", True, True, 1.0)
    assert (hb.world_ready, hb.armed) == (True, True)
    # The fields are what the MCP layer serialises: they must survive JSON.
    assert json.loads(json.dumps(hb.fields)) == HEARTBEAT_FIELDS
    assert triggers.world_is_ready(path.read_text(encoding="utf-8")) is True

    # Negative, same body: stale by age, and "False" is False, not truthy.
    stale = heartbeat.read(path, now=now + triggers.HEARTBEAT_MAX_AGE)
    assert stale.live is False
    path.write_bytes(
        HEARTBEAT_BODY.replace("world-ready: True", "world-ready: False").encode()
    )
    assert heartbeat.read(path, now=now).world_ready is False


# ---- the capture lock and stamp --------------------------------------------


def test_a_lock_deadline_round_trips_and_a_non_finite_one_is_no_deadline(tmp_path):
    lock = tmp_path / "yours-capture.lock"
    lock.write_text(session._lock_payload(1_700_000_000.25), encoding="utf-8")
    assert session._lock_deadline(lock) == 1_700_000_000.25
    assert lock.read_text(encoding="utf-8").split("\n")[1] == "1700000000.250000"

    for text in ("123\nnan", "123\ninf", "123\n-inf", "123\n1e400", "123", ""):
        lock.write_text(text, encoding="utf-8")
        assert session._lock_deadline(lock) is None, text


def test_a_stamp_round_trips_to_the_wait_for_the_next_second(tmp_path):
    stamp = tmp_path / "yours-capture.stamp"
    session._write_stamp(stamp, 1_700_000_000.4)
    assert stamp.read_text(encoding="utf-8") == "1700000000.400000"
    assert session._stamp_wait(stamp, now=1_700_000_000.5) == 0.5
    assert session._stamp_wait(stamp, now=1_700_000_001.0) == 0.0

    # Doubtful stamps are a zero wait, per the docstring.
    for text in ("", "abc", "1.2.3"):
        stamp.write_text(text, encoding="utf-8")
        assert session._stamp_wait(stamp, now=1_700_000_000.5) == 0.0, text
    assert session._stamp_wait(tmp_path / "absent.stamp", now=1.0) == 0.0


@pytest.mark.xfail(
    strict=True,
    raises=(ValueError, OverflowError),
    reason="_stamp_wait parses the stamp with float() but calls math.floor "
    "outside its try, so a stamp of nan/inf raises (ValueError/OverflowError) "
    "instead of waiting 0.0, and every later capture fails the same way",
)
@pytest.mark.parametrize("text", ["nan", "inf", "-inf", "1e400"])
def test_a_non_finite_stamp_is_a_zero_wait(tmp_path, text):
    stamp = tmp_path / "yours-capture.stamp"
    # Positive control: a well-formed stamp in the same file waits normally.
    session._write_stamp(stamp, 1_700_000_000.4)
    assert session._stamp_wait(stamp, now=1_700_000_000.5) == 0.5

    stamp.write_text(text, encoding="utf-8")
    assert session._stamp_wait(stamp, now=1_700_000_000.5) == 0.0


# ---- the snapshot manifest and the restore record (JSON) -------------------


def test_a_manifest_round_trips_non_ascii_and_undecodable_player_names(tmp_path):
    cfg = _cfg(tmp_path)
    players = {
        "Zo\u00eb.plr": b"zoe-v1",
        "\u65e5\u672c.tplr": b"nihon-v1",
        "\U0001f600.plr": b"emoji-v1",
    }
    # A name that is not UTF-8 at all, as Linux allows and Python holds as
    # surrogate escapes. Only on a filesystem that accepts the byte.
    undecodable = os.fsdecode(b"\xff.plr")
    try:
        (cfg.save_dir / "Players" / undecodable).write_bytes(b"ff-v1")
        players[undecodable] = b"ff-v1"
    except (OSError, UnicodeEncodeError):
        pass
    _populate(cfg, {k: v for k, v in players.items() if k != undecodable})

    took = saves.take(cfg, "pre", pids=_no_pids)
    expected_files = (
        f"Worlds/{WORLD}.wld",
        f"Worlds/{WORLD}.twld",
        *(f"Players/{name}" for name in sorted(players)),
    )
    assert took.files == expected_files
    assert took.size == 8 + 7 + sum(len(v) for v in players.values())

    manifest = saves.snapshot_root(cfg) / "pre" / saves.MANIFEST
    # ASCII on disk (json escapes everything else), so no locale can misread it.
    manifest.read_bytes().decode("ascii")
    assert saves.read(cfg, "pre") == took
    assert saves.listing(cfg) == (took,)

    # The bytes come back too: overwrite every player, restore, compare.
    for name in players:
        (cfg.save_dir / "Players" / name).write_bytes(b"played-on")
    put = saves.restore(cfg, "pre", pids=_no_pids)
    assert put.files == expected_files
    for name, body in players.items():
        assert (cfg.save_dir / "Players" / name).read_bytes() == body

    # Negative, same snapshot: a manifest naming a path that climbs is absent.
    held = json.loads(manifest.read_text(encoding="utf-8"))
    held["files"].append("../escape.plr")
    manifest.write_text(json.dumps(held), encoding="utf-8")
    assert saves.read(cfg, "pre") is None


def test_the_restore_record_round_trips_a_non_ascii_world(tmp_path):
    cfg = _cfg(tmp_path)
    saves._record_restore(cfg, "mixed", "pre", None, "W\u00f6rld \u65e5")
    raw = (saves.snapshot_root(cfg) / saves.RESTORE_STATE).read_bytes()
    raw.decode("ascii")
    assert saves.restore_state(cfg) == {"state": "mixed", "from": "pre", "undo": None}
    assert saves._read_record(cfg)["world"] == "W\u00f6rld \u65e5"

    # Negative, same file: an unknown state is a SaveError, not a guess.
    record = json.loads(raw)
    record["state"] = "half"
    (saves.snapshot_root(cfg) / saves.RESTORE_STATE).write_text(json.dumps(record))
    with pytest.raises(saves.SaveError, match="unknown state"):
        saves.restore_state(cfg)


@pytest.mark.xfail(
    strict=True,
    raises=OverflowError,
    reason="saves.read() catches OSError/ValueError/KeyError/TypeError but "
    "int(float('inf')) raises OverflowError, so one manifest with size 1e400 "
    "crashes listing() and every restore instead of reading as absent",
)
def test_a_manifest_with_an_overflowing_size_reads_as_absent(tmp_path):
    cfg = _cfg(tmp_path)
    _populate(cfg, {"n43n.plr": b"player-v1"})
    good = saves.take(cfg, "good", pids=_no_pids)
    saves.take(cfg, "bad", pids=_no_pids)
    # Positive control: both read before one is damaged.
    assert {s.label for s in saves.listing(cfg)} == {"good", "bad"}

    manifest = saves.snapshot_root(cfg) / "bad" / saves.MANIFEST
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace(
            f'"size": {good.size}', '"size": 1e400'
        ),
        encoding="utf-8",
    )
    assert '"size": 1e400' in manifest.read_text(encoding="utf-8")
    assert saves.read(cfg, "bad") is None
    assert saves.listing(cfg) == (good,)


@pytest.mark.xfail(
    strict=True,
    raises=TypeError,
    reason="_read_record validates the restore record's keys but not their "
    'types, so a record with "from": null makes restore() raise TypeError '
    "(snapshot_root / None) instead of the SaveError its docstring promises",
)
def test_a_restore_record_naming_no_snapshot_is_a_save_error(tmp_path):
    cfg = _cfg(tmp_path)
    _populate(cfg, {"n43n.plr": b"player-v1"})
    saves.take(cfg, "pre", pids=_no_pids)
    # Positive control: with a well-formed record the restore goes through.
    assert saves.restore(cfg, "pre", pids=_no_pids).undo == saves.BEFORE_RESTORE
    assert saves.restore_state(cfg) == {
        "state": "restored",
        "from": "pre",
        "undo": saves.BEFORE_RESTORE,
    }

    record = saves.snapshot_root(cfg) / saves.RESTORE_STATE
    record.write_text(
        json.dumps({"state": "restored", "from": None, "undo": None}),
        encoding="utf-8",
    )
    with pytest.raises(saves.SaveError):
        saves.restore(cfg, "pre", pids=_no_pids)


# ---- the log resume point --------------------------------------------------


def _log(tmp_path: Path) -> Path:
    folder = tmp_path / logs.LOG_DIR
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "client.log"


def test_a_resume_offset_counts_bytes_and_the_fingerprint_round_trips(tmp_path):
    path = _log(tmp_path)
    first = "na\u00efve \U0001f600 one\n"
    path.write_bytes(first.encode("utf-8"))
    since = logs.read_since(tmp_path, "client.log", offset=0)
    assert since.text == first
    assert since.next_offset == len(first.encode("utf-8")) == 16
    assert since.fingerprint.startswith("16:")

    second = "\u00e9t\u00e9 two\n"
    with path.open("ab") as handle:
        handle.write(second.encode("utf-8"))
    again = logs.read_since(
        tmp_path, "client.log", offset=since.next_offset, fingerprint=since.fingerprint
    )
    assert (again.text, again.restarted) == (second, False)
    assert again.next_offset == 16 + len(second.encode("utf-8")) == 26

    # Negative: a rotated log that has outgrown the offset is caught by the
    # fingerprint the previous call handed back.
    path.write_bytes(("new run " * 10 + "\n").encode("utf-8"))
    rotated = logs.read_since(
        tmp_path, "client.log", offset=since.next_offset, fingerprint=since.fingerprint
    )
    assert rotated.restarted is True
    assert rotated.text == "new run " * 10 + "\n"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="logs.tail splits with str.splitlines(), which also breaks on "
    "\\v \\f \\x1c-\\x1e \\x85 U+2028 U+2029, so one log line holding one is "
    "returned as two and a `contains` filter drops the half after it",
)
def test_a_log_line_is_one_line_whatever_unicode_it_carries(tmp_path):
    path = _log(tmp_path)
    path.write_bytes("[INFO] ok\n[ERROR] boom\u2028at Foo.Bar()\n".encode("utf-8"))
    since = logs.read_since(tmp_path, "client.log", offset=0)
    # Positive control: the read itself consumed exactly the two lines.
    assert since.next_offset == path.stat().st_size
    assert logs.tail(since.text, contains="error", lines=10) == [
        "[ERROR] boom\u2028at Foo.Bar()"
    ]


# ---- the .plr name and enabled.json ----------------------------------------


@pytest.mark.parametrize(
    "name,difficulty,expected",
    [
        ("Zo\u00eb", 0, "classic"),
        ("\U0001f600Bob", 3, "journey"),
        # 200 UTF-8 bytes: the 7-bit length prefix takes two bytes.
        ("\u00e9" * 100, 2, "hardcore"),
        ("Betula_Calamity", 1, "mediumcore"),
    ],
)
def test_a_character_name_round_trips_through_the_plr_header(
    name, difficulty, expected
):
    encrypted = plr_bytes(name, difficulty)
    assert inventory.parse_player_header(encrypted[:512]) == (name, expected)

    # Negative, same name: the wrong key is a refusal, not a garbage name.
    with pytest.raises(inventory.PlayerFileError, match="no relogic/player magic"):
        inventory.parse_player_header(plr_bytes(name, difficulty, key=b"k" * 16))


def test_enabled_json_round_trips_non_ascii_mod_names(tmp_path):
    mods = tmp_path / "Mods"
    mods.mkdir()
    (mods / "enabled.json").write_text(
        json.dumps(["Biomancy", "Zo\u00ebMod"], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (mods / "Biomancy.tmod").write_bytes(b"")
    (mods / "Local.tmod").write_bytes(b"")
    assert inventory.mods(tmp_path) == [
        inventory.Mod(name="Biomancy", enabled=True, built_here=True),
        inventory.Mod(name="Local", enabled=False, built_here=True),
        inventory.Mod(name="Zo\u00ebMod", enabled=True, built_here=False),
    ]

    # Negative, same file: a mod list that is not a list is refused.
    (mods / "enabled.json").write_text('{"Biomancy": true}', encoding="utf-8")
    with pytest.raises(inventory.InventoryError, match="is dict, expected a list"):
        inventory.mods(tmp_path)
