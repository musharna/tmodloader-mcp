"""Cross-module properties: names, payloads and files that one module writes
and another module reads back.

Every test here spans at least two modules and states the property as a table
of inputs with exact expected values, not as "something came back". Hypothesis
is not a dev dependency of this repo, so the generators are tables.

Strict xfails are real bugs, one per test, each with a positive control placed
BEFORE the failing assertion so the control cannot be what makes it xfail. The
two that concern what the MOD does (the player token and the addressing rule)
carry expected values measured by compiling `responder/DevArtifacts.cs` and
`responder/DevCommands.cs` with the .NET 8 SDK and calling `PlayerToken` and
`DevRequest.IsFor` directly; the vectors are quoted beside each test.
"""

from __future__ import annotations

import os
import re
import struct
import time
import zlib
from pathlib import Path

import pytest

from tmodloader_mcp import captures, diag, heartbeat, inventory, saves
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.commands import parse_published
from tmodloader_mcp.config import Config
from tmodloader_mcp.session import Session
from tmodloader_mcp.triggers import (
    PLAYER_TOKEN_GRAMMAR,
    Reply,
    Request,
    TriggerError,
    artifacts_for,
    artifacts_for_server,
    compose,
    parse,
    player_token,
    world_is_ready,
)

MOD = "Biomancy"

#: A list as a responder publishes it: mixed-case names on purpose, because
#: `parse_published` lowercases them and `compose` must spell them that way.
PUBLISHED = (
    "# replies: tagged\n"
    "Diag\tnoarg\tstate dump\n"
    "shot\targ\tone region of the frame\n"
    "say\targ\tchat a line\n"
    "capture\tnoarg\tsave a screenshot\n"
)


def _cfg(tmp_path: Path, *, world_win: str | None = None) -> Config:
    """A REAL Config, so `artifact` is the real side-suffix rule, not a stand-in."""
    save = tmp_path / "save"
    save.mkdir()
    return Config(
        tml_dir=tmp_path / "tml",
        save_dir=save,
        mod_source=tmp_path / MOD,
        mod_source_win=None,
        mod_name=MOD,
        world_win=world_win,
        taskkill=tmp_path / "taskkill.exe",
        tasklist=tmp_path / "tasklist.exe",
        powershell=tmp_path / "powershell.exe",
    )


def _chunk(kind: bytes, data: bytes) -> bytes:
    body = kind + data
    return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))


#: A real 1x1 PNG: `shot` checks the IEND trailer, so a placeholder would fail
#: for the wrong reason.
PNG = (
    b"\x89PNG\r\n\x1a\n"
    + _chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
    + _chunk(b"IDAT", zlib.compress(b"\x00\x00"))
    + _chunk(b"IEND", b"")
)


def _shooting(monkeypatch, cfg: Config) -> None:
    """`ask` answered the way a client does: the PNG lands in the drop box of
    the addressee, under the addressee's own token."""

    def fake_ask(
        self, command, *, argument=None, target=None, server=False, timeout=60.0
    ):
        who = target if target is not None else self.player
        cfg.artifact(artifacts_for(cfg.mod_name, who).shot, server=False).write_bytes(
            PNG
        )
        return Reply(command=command, text="ok")

    monkeypatch.setattr(Session, "ask", fake_ask)


def _names_in(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


# ---- triggers x config x heartbeat: who a heartbeat file belongs to --------

#: (raw character name, the token the mod writes for it). Every non-empty row
#: was measured against `DevArtifacts.PlayerToken` or is already pinned in
#: tests/test_player_token.py.
TOKENS = [
    ("n43n", "n43n-003f"),
    ("Straße", "stra-e-a763"),
    ("STRASSE", "strasse-e070"),
    ("Ünal", "nal-8a6c"),
]


def test_every_client_heartbeat_is_found_and_no_server_heartbeat_is(tmp_path):
    """Names composed by `triggers` + `Config.artifact` are exactly the set
    `heartbeat.client_files` discovers, and `player_of` reads back the token.

    Ports include ones whose address ends in four hex digits (`port7810`,
    `port4096`, `port1234`), which is the case `server_address`'s docstring
    says the `-server` suffix guards.
    """
    cfg = _cfg(tmp_path)
    extra = ["port7810", "!!!", "a b  c", "x" * 40]

    expected: dict[str, str | None] = {}
    for name, token in TOKENS:
        assert player_token(name) == token
    for name in [n for n, _ in TOKENS] + extra:
        token = player_token(name)
        assert re.fullmatch(PLAYER_TOKEN_GRAMMAR, token), (name, token)
        path = cfg.artifact(artifacts_for(MOD, name).heartbeat, server=False)
        path.write_text("world-ready: True\n")
        expected[path.name] = token

    # The unsuffixed client slot: a client up with no character yet.
    unsuffixed = cfg.artifact(cfg.artifacts.heartbeat, server=False)
    unsuffixed.write_text("world-ready: False\n")
    expected[unsuffixed.name] = None

    servers = []
    for port in (None, 1, 1234, 4096, 7810, 65535):
        path = cfg.artifact(artifacts_for_server(MOD, port).heartbeat, server=True)
        path.write_text("dedServ: True\n")
        servers.append(path.name)

    found = heartbeat.client_files(cfg.save_dir, cfg.artifacts.prefix)
    got = {p.name: heartbeat.player_of(p.name, cfg.artifacts.prefix) for p in found}

    assert got == expected
    assert got["biomancy-hooks-n43n-003f.txt"] == "n43n-003f"
    assert got["biomancy-hooks-player-" + player_token("!!!")[-4:] + ".txt"] == (
        player_token("!!!")
    )
    assert servers == [
        "biomancy-hooks-server.txt",
        "biomancy-hooks-port1-server.txt",
        "biomancy-hooks-port1234-server.txt",
        "biomancy-hooks-port4096-server.txt",
        "biomancy-hooks-port7810-server.txt",
        "biomancy-hooks-port65535-server.txt",
    ]
    assert not set(servers) & set(got)


def test_two_mods_sharing_a_save_directory_never_see_each_others_files(
    tmp_path, monkeypatch
):
    """Heartbeat discovery and capture listing are both keyed by the mod
    prefix; neither may report another mod's files, including a mod whose
    name is a prefix of this one's."""
    mods = ["Bio", "Biomancy", "BiomancyTwo", "A1"]
    save = tmp_path / "save"
    save.mkdir()

    for mod in mods:
        names = artifacts_for(mod, "n43n")
        (save / names.heartbeat).write_text("world-ready: True\n")
        stem = names.shot[: -len(".png")]
        (save / f"{stem}-001-full.png").write_bytes(PNG)
        (save / names.diag).write_text("player: n43n\n")

    for mod in mods:
        prefix = artifacts_for(mod).prefix
        assert [p.name for p in heartbeat.client_files(save, prefix)] == [
            f"{prefix}-hooks-n43n-003f.txt"
        ]
        assert captures.available(save, mod) == [
            f"{prefix}-shot-n43n-003f-001-full.png"
        ]
        for other in mods:
            if other == mod:
                continue
            with pytest.raises(captures.CaptureError, match="is not a capture name"):
                captures.read(save, mod, captures.available(save, other)[0])
        assert captures.read(save, mod, captures.available(save, mod)[0]) == PNG


# ---- commands x triggers x session: a payload means what it was built to --


def test_compose_round_trips_through_parse_ownership_and_capture_detection():
    """For every request composed against a PUBLISHED list: `parse` reads back
    exactly what was meant, `session._is_ours_to_clear` claims it for its
    addressee (any case) and for nobody else, and `_will_capture` agrees with
    the command. Refusals sit in the same test as the successes."""
    published = parse_published(PUBLISHED)
    assert published.names == ("diag", "shot", "say", "capture")
    assert published.tagged_replies is True

    rows = [
        # (command as typed, target, argument, request id, payload)
        ("diag", None, None, None, "diag"),
        ("DIAG", "n43n", None, None, "diag@n43n"),
        ("Diag", "N43N", None, "r-0123", "diag@N43N#r-0123"),
        (
            "shot",
            "n43n",
            "top-left",
            "r-" + "f" * 32,
            "shot:top-left@n43n#r-" + "f" * 32,
        ),
        ("say", None, "a:b c", None, "say:a:b c"),
        ("say", "a@b", "x", None, "say:x@a@b"),
        ("say", "bob", "hi #beef", None, "say:hi #beef@bob"),
        ("capture", None, None, "r-abcd", "capture#r-abcd"),
        ("capture", "port7810", None, None, "capture@port7810"),
    ]
    for command, target, argument, rid, payload in rows:
        got = compose(command, target, argument, commands=published, request_id=rid)
        assert got == payload
        name = published.get(command).name
        assert parse(got) == Request(name, target, argument, rid)
        assert session_mod._will_capture(got) is (name == "capture")
        if target is None:
            assert session_mod._is_ours_to_clear(got, addressee="anyone") is True
        else:
            assert session_mod._is_ours_to_clear(got, addressee=target.upper()) is True
            assert session_mod._is_ours_to_clear(got, addressee=target.lower()) is True
            assert session_mod._is_ours_to_clear(got, addressee="tst2") is False
            assert session_mod._is_ours_to_clear(got, addressee=None) is False

    refusals = [
        ("kill", None, None, None, "does not serve 'kill'"),
        ("diag", None, "x", None, "takes no argument"),
        ("shot", None, None, None, "needs an argument"),
        ("shot", None, "", None, "empty argument"),
        ("diag", "", None, None, "addressed to nobody"),
        ("shot", None, "top@left", None, "would not be read back"),
        ("say", None, " padded", None, "would not be read back"),
        ("say", None, "hi #r-abcd", None, "would not be read back"),
        ("diag", "bob #r-abcd", None, None, "would not be read back"),
        ("diag", None, None, "r-ABCD", "is not a request id"),
        ("diag", None, None, "r-abc", "is not a request id"),
    ]
    for command, target, argument, rid, message in refusals:
        with pytest.raises(TriggerError, match=re.escape(message)):
            compose(command, target, argument, commands=published, request_id=rid)


def test_every_name_launch_accepts_can_be_addressed_by_every_published_command():
    """`session._player_problem` is the gate `launch` and `join` apply; every
    name it lets through must compose and read back intact for every command,
    tagged or not - otherwise a session is admitted that can ask nothing."""
    published = parse_published(PUBLISHED)
    names = {
        "n43n": True,
        "Straße": True,
        "a@b": True,
        "a:b": True,
        "x#y": True,
        "x#r-ab": True,
        "two  spaces": True,
        "line\nbreak": True,
        "Ünal": True,
        " lead": False,
        "trail ": False,
        "": False,
        "   ": False,
        "x#r-abcd": False,
    }
    accepted = {n: session_mod._player_problem(n) is None for n in names}
    assert accepted == names

    for name, ok in names.items():
        if not ok:
            continue
        for command in published.commands:
            argument = "full" if command.takes_argument else None
            for rid in (None, "r-0123456789ab"):
                payload = compose(
                    command.name, name, argument, commands=published, request_id=rid
                )
                assert parse(payload) == Request(command.name, name, argument, rid)
                assert session_mod._is_ours_to_clear(payload, addressee=name) is True


# ---- session x captures: what `shot` writes is what `captures` serves ------


def test_a_shot_is_listed_read_and_pruned_by_captures(tmp_path, monkeypatch):
    """Round trip and conservation: every PNG `Session.shot` keeps is listed by
    `captures.available`, served byte for byte by `captures.read`, and `prune`
    partitions the listing into kept (the newest by mtime) and removed."""
    cfg = _cfg(tmp_path)
    _shooting(monkeypatch, cfg)
    sess = Session(cfg=cfg, mode="server_client", port=7810, player="n43n")

    regions = ["full", "top-left", "TOP LEFT", "BottomRight", "Ünïcode", "123"]
    kept = [sess.shot(r, timeout=5.0).name for r in regions]

    assert kept == [
        "biomancy-shot-n43n-003f-001-full.png",
        "biomancy-shot-n43n-003f-002-topleft.png",
        "biomancy-shot-n43n-003f-003-topleft.png",
        "biomancy-shot-n43n-003f-004-bottomright.png",
        "biomancy-shot-n43n-003f-005-ncode.png",
        "biomancy-shot-n43n-003f-006-region.png",
    ]
    assert captures.available(cfg.save_dir, MOD) == kept
    for name in kept:
        assert captures.read(cfg.save_dir, MOD, name) == PNG

    # mtimes in REVERSE index order, so "newest" disagrees with "highest
    # index" and the test can tell which one prune used.
    base = time.time() - 1000
    for age, name in enumerate(kept):
        os.utime(cfg.save_dir / name, (base - age, base - age))

    before = captures.available(cfg.save_dir, MOD)
    removed = captures.prune(cfg.save_dir, MOD, keep=2)
    after = captures.available(cfg.save_dir, MOD)

    assert after == kept[:2]
    assert removed == sorted(kept[2:])
    assert sorted(after + removed) == sorted(before)
    assert not set(after) & set(removed)
    assert captures.prune(cfg.save_dir, MOD, keep=2) == []


@pytest.mark.xfail(
    strict=True,
    reason="shot names capture 1000+ with a 4-digit index that capture_pattern "
    "(\\d{3}) rejects, so captures/read_capture/prune can never see it",
)
def test_the_thousandth_capture_is_still_a_capture(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    _shooting(monkeypatch, cfg)
    sess = Session(cfg=cfg, mode="server_client", port=7810, player="n43n")
    (cfg.save_dir / "biomancy-shot-n43n-003f-998-full.png").write_bytes(PNG)

    # POSITIVE CONTROL: index 999 is the last one the pattern admits.
    first = sess.shot("full", timeout=5.0)
    assert first.name == "biomancy-shot-n43n-003f-999-full.png"
    assert first.name in captures.available(cfg.save_dir, MOD)

    second = sess.shot("full", timeout=5.0)
    assert second.name == "biomancy-shot-n43n-003f-1000-full.png"
    assert second.name in captures.available(cfg.save_dir, MOD)


@pytest.mark.xfail(
    strict=True,
    reason="capture_pattern matches the drop box of a player named like "
    "'Agent cafe 034', so captures lists and prune deletes an in-flight shot",
)
def test_a_drop_box_is_never_listed_as_a_capture(tmp_path):
    save = tmp_path / "save"
    save.mkdir()

    # POSITIVE CONTROL: an ordinary player's drop box is not a capture, and a
    # kept capture beside it is.
    plain = artifacts_for(MOD, "n43n").shot
    (save / plain).write_bytes(PNG)
    (save / "biomancy-shot-n43n-003f-001-full.png").write_bytes(PNG)
    assert captures.available(save, MOD) == ["biomancy-shot-n43n-003f-001-full.png"]

    # The slug `agent-cafe-034` ends in four hex and three digits, and this
    # name's digest happens to be all letters, so the whole drop box reads as
    # token `agent-cafe`, index `034`, region `dfbe`.
    drop = artifacts_for(MOD, "Agent cafe 034").shot
    assert drop == "biomancy-shot-agent-cafe-034-dfbe.png"
    (save / drop).write_bytes(PNG)
    assert drop not in captures.available(save, MOD)


# ---- session x config x triggers: launch-time cleanup conserves others ----


def test_clearing_stale_artifacts_removes_only_this_sessions_own(tmp_path):
    """Conservation: `_clear_stale_artifacts` removes this session's
    per-player and per-port names, the unsuffixed slots, and a trigger
    addressed to it - and leaves every other player's and server's files,
    every kept capture, and a trigger addressed to somebody else."""
    cfg = _cfg(tmp_path)
    mine_c, mine_s = artifacts_for(MOD, "n43n"), artifacts_for_server(MOD, 7810)
    theirs_c, theirs_s = artifacts_for(MOD, "tst2"), artifacts_for_server(MOD, 7811)

    for names, server in (
        (cfg.artifacts, False),
        (cfg.artifacts, True),
        (mine_c, False),
        (mine_s, True),
        (theirs_c, False),
        (theirs_s, True),
    ):
        for attr in ("result", "diag", "heartbeat", "shot", "commands"):
            cfg.artifact(getattr(names, attr), server=server).write_text("x")
    capture = "biomancy-shot-n43n-003f-001-full.png"
    (cfg.save_dir / capture).write_bytes(PNG)
    cfg.artifact(cfg.artifacts.trigger, server=False).write_text("diag@tst2")
    cfg.artifact(cfg.artifacts.trigger, server=True).write_text("diag@PORT7810")

    session_mod._clear_stale_artifacts(cfg, player="n43n", port=7810)

    assert _names_in(cfg.save_dir) == sorted(
        [
            capture,
            "biomancy-capture.trigger",
            cfg.artifact(theirs_c.result, server=False).name,
            cfg.artifact(theirs_c.diag, server=False).name,
            cfg.artifact(theirs_c.heartbeat, server=False).name,
            cfg.artifact(theirs_c.shot, server=False).name,
            cfg.artifact(theirs_s.result, server=True).name,
            cfg.artifact(theirs_s.diag, server=True).name,
            cfg.artifact(theirs_s.heartbeat, server=True).name,
            cfg.artifact(theirs_s.shot, server=True).name,
        ]
    )
    assert (cfg.save_dir / "biomancy-capture.trigger").read_text() == "diag@tst2"
    assert "biomancy-hooks-tst2-" in cfg.artifact(theirs_c.heartbeat, server=False).name
    assert cfg.artifact(theirs_s.result, server=True).name == (
        "biomancy-capture-port7811-server.txt"
    )


@pytest.mark.xfail(
    strict=True,
    reason="_is_ours_to_clear compares with str.casefold, so 'Straße' claims "
    "and deletes a request for 'STRASSE' that the mod (OrdinalIgnoreCase) "
    "holds for another client",
)
def test_cleanup_leaves_a_request_the_mod_would_not_give_this_player(tmp_path):
    """Measured on the mod: DevCommands.Parse("diag@STRASSE").IsFor("Straße")
    is False, and .IsFor on "straße" vs "Straße" is True."""
    cfg = _cfg(tmp_path)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)

    # POSITIVE CONTROL: a pure case difference IS this player's, on both sides.
    trigger.write_text("diag@straße")
    session_mod._clear_stale_artifacts(cfg, player="Straße")
    assert not trigger.exists()

    trigger.write_text("diag@STRASSE")
    session_mod._clear_stale_artifacts(cfg, player="Straße")
    assert trigger.is_file(), "another client's pending request was deleted"
    assert trigger.read_text() == "diag@STRASSE"


@pytest.mark.xfail(
    strict=True,
    raises=TriggerError,
    reason="Session._names resolves a target to the session's own player by "
    "str.casefold, so ask(target='STRASSE') from 'Straße' waits at its own "
    "reply file while client STRASSE answers into its own",
)
def test_a_reply_is_awaited_where_the_mods_addressee_writes_it(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    cfg.artifact(cfg.artifacts.commands, server=False).write_text(
        "diag\tnoarg\tstate dump\n"
    )
    sess = Session(cfg=cfg, mode="server_client", port=7810, player="Straße")
    real = session_mod._claim_atomically
    answer = {}

    def answering(trigger: Path, payload: str) -> None:
        real(trigger, payload)
        # The client whose name the MOD matches writes under its own token.
        cfg.artifact(artifacts_for(MOD, answer["by"]).result, server=False).write_text(
            "ok " + answer["by"]
        )

    monkeypatch.setattr(session_mod, "_claim_atomically", answering)

    # POSITIVE CONTROL: "straße" is the session's own player to the mod too.
    answer["by"] = "Straße"
    assert sess.ask("diag", target="straße", timeout=2.0).text == "ok Straße"
    cfg.artifact(cfg.artifacts.trigger, server=False).unlink()

    answer["by"] = "STRASSE"
    assert sess.ask("diag", target="STRASSE", timeout=1.0).text == "ok STRASSE"


@pytest.mark.xfail(
    strict=True,
    reason="player_token lowercases with str.lower, which turns 'İ' into "
    "'i' + U+0307; the mod's ToLowerInvariant keeps 'İ', so for 'İrem' the "
    "harness waits at hooks-i-rem-f8f4 while the mod writes hooks-rem-f8f4",
)
def test_launch_readiness_finds_the_heartbeat_the_mod_writes_for_a_turkish_name(
    tmp_path,
):
    """Vectors from DevArtifacts.PlayerToken under .NET 8: 'Ünal' -> nal-8a6c,
    'Straße' -> stra-e-a763, 'İrem' -> rem-f8f4, 'İbrahim' -> brahim-4b65."""
    cfg = _cfg(tmp_path)

    def mod_writes(token: str) -> None:
        (cfg.save_dir / f"biomancy-hooks-{token}.txt").write_text(
            "armed: True\nworld-ready: True\n"
        )

    # POSITIVE CONTROL: non-ASCII names on which both sides already agree.
    for name, token in (("Ünal", "nal-8a6c"), ("Straße", "stra-e-a763")):
        mod_writes(token)
        assert session_mod._client_is_ready(cfg, name) is True

    for name, token in (("İrem", "rem-f8f4"), ("İbrahim", "brahim-4b65")):
        mod_writes(token)
        assert session_mod._client_is_ready(cfg, name) is True


# ---- diag x triggers x heartbeat x session: one reading, one meaning -------

#: Heartbeat bodies in the shapes the mod writes (bool.ToString(), \n or \r\n),
#: and whether a world is loaded.
HEARTBEATS = [
    ("armed: True\nworld-ready: True\ndedServ: False\n", True),
    ("armed: True\r\nworld-ready: True\r\ndedServ: False\r\n", True),
    ("armed: True\nworld-ready: False\n", False),
    ("world-ready: true\n", True),
    ("world-ready:True\n", True),
    ("world-ready: TRUE   \n", True),
    ("world-ready: \n", False),
    ("world-ready: yes\n", False),
    ("armed: True\n", False),
    ("", False),
]


def test_launch_readiness_and_the_heartbeat_tool_agree_on_world_ready(tmp_path):
    """`session.launch` decides readiness with `triggers.world_is_ready`; the
    `heartbeat` tool reports `heartbeat.read(...).world_ready`, which goes
    through `diag.parse`. For every shape the mod writes they must agree, and
    agree with the expected value."""
    path = tmp_path / "biomancy-hooks.txt"
    for text, ready in HEARTBEATS:
        path.write_bytes(text.encode("utf-8"))
        hb = heartbeat.read(path)
        assert world_is_ready(text) is ready, text
        assert hb.world_ready is ready, text
        assert session_mod._heartbeat_ready(path) is ready, text
        assert hb.live is True

    # The stale case: same contents, old file. Readiness must fall with it.
    path.write_text(HEARTBEATS[0][0])
    old = time.time() - 3600
    os.utime(path, (old, old))
    assert world_is_ready(path.read_text()) is True
    assert heartbeat.read(path).live is False
    assert session_mod._heartbeat_ready(path) is False


#: (diag line value as the mod writes it, what `wait_until(==, value)` is
#: given). Each pair is a caller copying the value off a diag they just read.
READINGS = [
    ("npcs-active", "6", "6"),
    ("npcs-active", "-3", "-3"),
    ("npcs-active", "0", "0"),
    ("tile-id", "007", "007"),
    ("armed", "True", "true"),
    ("armed", "False", "FALSE"),
    ("player", "43", "43"),
    ("player", "True", "True"),
    ("strain-readout", "NONE", "none"),
    ("creep-residue", "12 (3 pending)", "12 (3 pending)"),
    ("world-path", "C:\\x:y\\W.wld", "C:\\x:y\\W.wld"),
]


def test_a_value_copied_off_a_diag_satisfies_wait_until_equality(tmp_path):
    """`diag.parse` types the reading; `session._satisfied` compares against
    that type. A value a caller reads off the dump must compare equal to the
    reading it came from, and must not equal a different reading."""
    for field, written, asked in READINGS:
        live = diag.parse(f"{field}: {written}\n")[field]
        assert session_mod._satisfied(field, live, "==", asked) is True, field
        assert session_mod._satisfied(field, live, "!=", asked) is False, field

    assert diag.parse("npcs-active: 6\n")["npcs-active"] == 6
    assert diag.parse("tile-id: 007\n")["tile-id"] == "007"
    assert diag.parse("player: 43\n")["player"] == "43"
    assert session_mod._satisfied("npcs-active", 6, "==", "7") is False
    assert session_mod._satisfied("npcs-active", 6, "==", "5") is False
    assert session_mod._satisfied("npcs-active", 6, ">=", "6") is True
    assert session_mod._satisfied("npcs-active", 6, ">", "6") is False
    with pytest.raises(TriggerError, match="cannot be ordered"):
        session_mod._satisfied("player", "43", ">", "1")
    with pytest.raises(TriggerError, match="neither `true` nor `false`"):
        session_mod._satisfied("armed", True, "==", "yes")


# ---- inventory x saves x config: a snapshot puts back what it took --------


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def test_snapshot_restore_and_undo_are_inverse_round_trips(tmp_path):
    """take -> play -> restore puts back the original bytes; restoring the
    automatic undo puts back the played bytes; the world `saves` thinks it
    holds is the one `inventory` lists."""
    cfg = _cfg(tmp_path, world_win="C:\\Saves\\Worlds\\Alpha.wld")
    save = cfg.save_dir
    idle = lambda _cfg: set()

    original = {
        "Worlds/Alpha.wld": b"world v1",
        "Worlds/Alpha.twld": b"mod half v1",
        "Players/n43n.plr": b"player v1",
    }
    for name, data in original.items():
        _write(save / name, data)
    _write(save / "Worlds/Other.wld", b"untouched")

    assert [w.name for w in inventory.worlds(save)] in (
        ["Alpha", "Other"],
        ["Other", "Alpha"],
    )

    snap = saves.take(cfg, "base", pids=idle)
    assert snap.files == ("Worlds/Alpha.wld", "Worlds/Alpha.twld", "Players/n43n.plr")
    assert snap.size == sum(len(d) for d in original.values())
    assert saves.snapshot_world(snap) == "Alpha"
    assert saves.read(cfg, "base") == snap

    played = {
        "Worlds/Alpha.wld": b"world v2 longer",
        "Players/n43n.plr": b"player v2",
        "Players/tst2.plr": b"new player",
    }
    (save / "Worlds/Alpha.twld").unlink()
    for name, data in played.items():
        _write(save / name, data)

    done = saves.restore(cfg, "base", pids=idle)
    assert done.undo == saves.BEFORE_RESTORE
    assert done.removed == ("Players/tst2.plr",)
    assert set(done.files) == set(original)
    for name, data in original.items():
        assert (save / name).read_bytes() == data
    assert not (save / "Players/tst2.plr").exists()
    assert (save / "Worlds/Other.wld").read_bytes() == b"untouched"

    back = saves.restore(cfg, saves.BEFORE_RESTORE, pids=idle)
    assert back.removed == ("Worlds/Alpha.twld",)
    for name, data in played.items():
        assert (save / name).read_bytes() == data
    assert not (save / "Worlds/Alpha.twld").exists()
    assert (save / "Worlds/Other.wld").read_bytes() == b"untouched"

    with pytest.raises(saves.SaveError, match="while tModLoader is running"):
        saves.restore(cfg, "base", pids=lambda _cfg: {1234})


def test_the_windows_path_inventory_reports_names_the_world_saves_copies(tmp_path):
    """`inventory.World.path_win` is what the tools tell a caller to pass as
    `world`; `saves.world_stem` of it must be the world's own name, including
    names with dots and one that itself ends in `.wld`."""
    save = tmp_path / "save"
    for stem in ("Alpha", "The.Miasma", "Backup.wld", "x y"):
        _write(save / "Worlds" / f"{stem}.wld", b"w")
    _write(save / "Worlds" / "Alpha.wld.bak", b"w")
    _write(save / "Worlds" / "Alpha.twld", b"w")

    listed = sorted(w.name for w in inventory.worlds(save))
    assert listed == ["Alpha", "Backup.wld", "The.Miasma", "x y"]

    for stem in listed:
        as_windows = f"C:\\Users\\u\\Worlds\\{stem}.wld"
        assert saves.world_stem(as_windows) == stem
        assert session_mod.world_problem(as_windows) is None

    with pytest.raises(saves.SaveError, match="does not name a world"):
        saves.world_stem("C:\\Users\\u\\Worlds\\.wld")
    assert session_mod.world_problem("/mnt/c/Worlds/Alpha.wld") is not None
