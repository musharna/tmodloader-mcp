"""Hostile and malformed input at the public entry points.

An audit, test-only: no source module is changed here. Each test drives one
entry point with input that is truncated, oversized, of the wrong type,
outside ASCII, path-shaped or injection-shaped, and pins what the caller sees.

THE STRICT XFAILS ARE BUGS. Each one reproduces a defect on the current code
and names it in its `reason`; `raises=` pins the exception the bug produces
today, so a test that starts failing for some OTHER reason is reported as a
failure instead of hiding behind the xfail. When a bug is fixed its xfail
turns into an XPASS, which `strict=True` fails, and the marker comes off with
the fix. Every test runs its positive control BEFORE the hostile input, so
the control is exercised even while the test is xfailing.

The C#-side claims (what `DevArtifacts.PlayerToken` and `OrdinalIgnoreCase`
do) were measured by compiling responder/DevArtifacts.cs with the .NET 8 SDK
and running it on the same inputs; the expected values below are that
program's output, not a reading of documentation.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import shutil
import zipfile
from pathlib import Path

import pytest
from plr_fixture import PLR_KEY, cbc_encrypt, plr_bytes, plr_plaintext

from tmodloader_mcp import api, captures, inventory, logs, saves
from tmodloader_mcp import config as config_mod
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.session import Session
from tmodloader_mcp.triggers import Reply, player_token

#: What `pytest.raises` raises when the call it wraps returns normally. A bug
#: whose symptom is "accepted what it should refuse" fails with this.
DID_NOT_RAISE = pytest.fail.Exception

MOD = "Biomancy"

#: A buffer `session._await_png` accepts as a whole PNG: the signature, a body,
#: and the constant 12-byte IEND trailer it checks for.
WHOLE_PNG = session_mod._PNG_SIGNATURE + b"\x00" * 16 + session_mod._PNG_TRAILER


def _md5_4(text: str) -> str:
    return hashlib.md5(text.encode("utf-8"), usedforsecurity=False).hexdigest()[:4]


def _config(root: Path, *, world: str | None = r"C:\Worlds\W.wld") -> config_mod.Config:
    save = root / "save"
    (save / "Worlds").mkdir(parents=True, exist_ok=True)
    (save / "Players").mkdir(parents=True, exist_ok=True)
    return config_mod.Config(
        tml_dir=root / "game",
        save_dir=save,
        mod_source=root / "src",
        mod_source_win=r"C:\src",
        mod_name=MOD,
        world_win=world,
        taskkill=Path("/nonexistent/taskkill"),
        tasklist=Path("/nonexistent/tasklist"),
        powershell=Path("/nonexistent/powershell"),
    )


def _no_pids(_cfg) -> set[int]:
    return set()


def _capture_name(index: str, region: str = "full") -> str:
    return f"biomancy-shot-n43n-003f-{index}-{region}.png"


def _logs_dir(tml: Path) -> Path:
    root = tml / logs.LOG_DIR
    root.mkdir(parents=True, exist_ok=True)
    return root


# ---- triggers: the player token must match the mod's byte for byte -------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="player_token lowercases with Python's full mapping, turning 'İ' "
    "(U+0130) into 'i'+U+0307, while the mod's ToLowerInvariant leaves U+0130 "
    "as is; the two sides slug 'İstanbul' differently and never meet",
)
def test_a_dotted_capital_i_slugs_the_way_the_mod_slugs_it():
    """The token names every reply file, so a spelling the mod does not
    write is a reply this side waits for at the wrong path until timeout.

    Measured on the mod's own code: `DevArtifacts.PlayerToken("İstanbul")` is
    `stanbul-ce94` (U+0130 survives ToLowerInvariant, is not [a-z0-9], and the
    leading dash is dropped). The digest half already agrees; only the slug
    diverges.
    """
    # POSITIVE CONTROL: the ASCII spelling agrees with the mod's
    # `istanbul-0ef8`, so the rule itself is not what is broken.
    assert player_token("Istanbul") == "istanbul-0ef8"
    assert _md5_4("İstanbul") == "ce94"

    assert player_token("İstanbul") == "stanbul-ce94"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="player_token treats U+001C-U+001F as whitespace (str.strip) and "
    "returns None, while the mod's IsNullOrWhiteSpace does not and writes "
    "'player-<md5>'; a name of those characters is unaddressable",
)
def test_a_name_of_separator_controls_is_a_name_on_both_sides():
    """`str.isspace` counts the four information separators (U+001C-U+001F)
    as whitespace; .NET's `char.IsWhiteSpace` does not. Measured:
    `DevArtifacts.PlayerToken("\\x1f")` is `player-ad1e`.
    """
    # POSITIVE CONTROL: real whitespace is "no name" on both sides (the mod
    # returns null for "   " as well).
    assert player_token("   ") is None
    assert player_token("\t") is None

    assert player_token("\x1f") == "player-ad1e"


# ---- session: the shared trigger slot must be released by the mod's rule --


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="_is_ours_to_clear compares targets with str.casefold, which folds "
    "'ß' to 'ss'; the mod compares with OrdinalIgnoreCase, so launch/stop "
    "delete a request addressed to 'STRASSE' when this session is 'Straße'",
)
def test_another_clients_request_is_not_taken_by_a_case_fold_the_mod_does_not_do():
    """The docstring's rule is "compared case-insensitively, because the mod
    compares a target to its own name that way". The mod's way is
    `string.Equals(.., StringComparison.OrdinalIgnoreCase)`, which says
    `STRASSE` != `Straße` (measured). Casefold says they are equal, so this
    side deletes a live request the other client would still collect - the
    lost update `_release_trigger` exists to prevent.
    """
    # POSITIVE CONTROL: plain case-insensitivity, which both sides share, and
    # a different name, which both sides leave alone.
    assert session_mod._is_ours_to_clear("diag@N43N", addressee="n43n") is True
    assert session_mod._is_ours_to_clear("diag@someone", addressee="n43n") is False

    assert session_mod._is_ours_to_clear("diag@STRASSE", addressee="Straße") is False


# ---- session: the capture stamp is a hand-editable file ------------------


@pytest.mark.xfail(
    strict=True,
    raises=(ValueError, OverflowError),
    reason="_stamp_wait parses the stamp with float() and passes NaN/inf to "
    "math.floor outside its try, so a stamp reading 'nan' or 'inf' makes "
    "every capture raise until the file is deleted by hand",
)
@pytest.mark.parametrize("written", ["nan", "inf"])
def test_a_stamp_that_is_not_a_finite_time_costs_nothing(tmp_path, written):
    """The docstring: "ZERO IS THE DEFAULT ANSWER for everything doubtful ...
    one that does not parse", and STAMP_WAIT_MAX exists so "a wrong stamp must
    cost a moment, not an outage". `float()` accepts both spellings, so they
    pass the parse and blow up in the arithmetic; `_claim_capture` calls this
    under the lock and re-raises, and the stamp is only rewritten by a capture
    that succeeds - so none ever does again.
    """
    stamp = tmp_path / "biomancy-capture.stamp"

    # POSITIVE CONTROL: a real stamp is waited out to the next second, and
    # text that does not parse costs nothing.
    stamp.write_text("1000.5", encoding="utf-8")
    assert session_mod._stamp_wait(stamp, now=1000.25) == pytest.approx(0.75)
    stamp.write_text("garbage", encoding="utf-8")
    assert session_mod._stamp_wait(stamp, now=1000.0) == 0.0

    stamp.write_text(written, encoding="utf-8")
    assert session_mod._stamp_wait(stamp, now=1000.0) == 0.0


# ---- captures: a name inside the directory is not yet a capture ----------


@pytest.mark.xfail(
    strict=True,
    raises=DID_NOT_RAISE,
    reason="captures.contained checks the NAME and the resolved PARENT but not "
    "the resolved name, so a capture-shaped symlink to another file in the "
    "save directory serves that file's bytes through read_capture",
)
def test_a_capture_shaped_symlink_to_a_save_file_is_not_served(tmp_path):
    """The module's third rule: "the name must look like a capture, because
    the save directory also holds diag dumps, heartbeats, trigger files and
    the world itself". A symlink satisfies the name rule while resolving to
    one of exactly those files, and the parent check passes because the
    target is in the same directory.
    """
    real = tmp_path / _capture_name("001")
    real.write_bytes(WHOLE_PNG)
    world = tmp_path / "World.wld"
    world.write_bytes(b"the player's world")

    # POSITIVE CONTROL: a real capture is served, byte for byte.
    assert captures.read(tmp_path, MOD, real.name) == WHOLE_PNG

    link = tmp_path / _capture_name("002")
    link.symlink_to(world)
    with pytest.raises(captures.CaptureError):
        captures.read(tmp_path, MOD, link.name)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="captures.prune unlinks the RESOLVED path contained() returns, so "
    "pruning a capture-shaped symlink deletes the file it points at (a world "
    "in the save directory) and leaves the symlink",
)
def test_pruning_a_capture_shaped_symlink_never_deletes_what_it_points_at(tmp_path):
    """The most destructive of the audit's findings: `prune_captures(keep=N)`
    deleting the player's world. The link sorts by its TARGET's mtime (the
    sort stats through it), so an old world makes it the oldest "capture".
    Whatever a fix does with the link - delete it or refuse - the world must
    still be there.
    """
    # POSITIVE CONTROL: an ordinary prune removes exactly the older capture.
    control = tmp_path / "control"
    control.mkdir()
    (control / _capture_name("001")).write_bytes(WHOLE_PNG)
    os.utime(control / _capture_name("001"), (1_000, 1_000))
    (control / _capture_name("002")).write_bytes(WHOLE_PNG)
    os.utime(control / _capture_name("002"), (2_000, 2_000))
    assert captures.prune(control, MOD, keep=1) == [_capture_name("001")]
    assert sorted(p.name for p in control.iterdir()) == [_capture_name("002")]

    save = tmp_path / "save"
    save.mkdir()
    world = save / "World.wld"
    world.write_bytes(b"the player's world")
    os.utime(world, (1_000, 1_000))
    (save / _capture_name("001")).symlink_to(world)
    (save / _capture_name("002")).write_bytes(WHOLE_PNG)
    os.utime(save / _capture_name("002"), (2_000, 2_000))

    with contextlib.suppress(captures.CaptureError):
        captures.prune(save, MOD, keep=1)

    assert world.exists(), "prune_captures deleted the world a symlink named"
    assert world.read_bytes() == b"the player's world"
    assert (save / _capture_name("002")).read_bytes() == WHOLE_PNG


@pytest.mark.xfail(
    strict=True,
    raises=IsADirectoryError,
    reason="captures.available/prune match DIRECTORY entries by name, and "
    "contained(missing_ok=True) skips the is_file check, so a directory named "
    "like a capture is unlinked mid-prune: IsADirectoryError after earlier "
    "files are already gone",
)
def test_a_directory_named_like_a_capture_is_not_a_capture(tmp_path):
    """`prune` promises "VALIDATED IN FULL BEFORE ANYTHING IS UNLINKED ... a
    refusal costs nothing". A directory passes the validation and fails the
    unlink, after the files sorted before it were already deleted.
    """
    # POSITIVE CONTROL: the same layout without the directory prunes cleanly.
    control = tmp_path / "control"
    control.mkdir()
    for index, mtime in (("001", 1_000), ("003", 3_000)):
        (control / _capture_name(index)).write_bytes(WHOLE_PNG)
        os.utime(control / _capture_name(index), (mtime, mtime))
    assert captures.prune(control, MOD, keep=1) == [_capture_name("001")]

    save = tmp_path / "save"
    save.mkdir()
    (save / _capture_name("001")).write_bytes(WHOLE_PNG)
    os.utime(save / _capture_name("001"), (1_000, 1_000))
    folder = save / _capture_name("002")
    folder.mkdir()
    os.utime(folder, (2_000, 2_000))
    (save / _capture_name("003")).write_bytes(WHOLE_PNG)
    os.utime(save / _capture_name("003"), (3_000, 3_000))

    removed = captures.prune(save, MOD, keep=1)

    assert removed == [_capture_name("001")]
    assert folder.is_dir()
    assert captures.available(save, MOD) == [_capture_name("003")]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="Session.shot numbers captures with {index:03d}, which is four "
    "digits from 1000 on, while capture_pattern requires exactly \\d{3}; the "
    "1000th capture in a save directory and every one after it is invisible "
    "to captures/read_capture/prune_captures",
)
def test_the_thousandth_capture_is_still_a_capture(tmp_path, monkeypatch):
    """`shot` numbers from the highest index ON DISK, and `prune_captures`
    keeps the newest - so a directory pruned to its last few still numbers
    past 999 eventually, and an agent photographing in a loop gets there.
    The capture is taken, its path returned, and then `read_capture` refuses
    it as "not a capture name": the silent disappearance the region-slug
    comment in `Session.shot` was written to prevent.
    """
    cfg = _config(tmp_path)
    session = Session(cfg=cfg, mode="server_client", port=7810, player="n43n")
    drop = session.path(session._names(False).shot, server=False)

    def answered(self, command, *, target=None, argument=None, **_):
        drop.write_bytes(WHOLE_PNG)
        return Reply(command=command, text="OK")

    monkeypatch.setattr(Session, "ask", answered)

    # POSITIVE CONTROL: the first capture is numbered 001 and can be read back.
    first = session.shot("full", timeout=5.0)
    assert first.name == f"{drop.stem}-001-full.png"
    assert captures.available(cfg.save_dir, MOD) == [first.name]
    assert captures.read(cfg.save_dir, MOD, first.name) == WHOLE_PNG

    (cfg.save_dir / f"{drop.stem}-999-full.png").write_bytes(WHOLE_PNG)
    thousandth = session.shot("full", timeout=5.0)

    assert thousandth.is_file()
    assert thousandth.name in captures.available(cfg.save_dir, MOD)


# ---- logs: names, fingerprints, archives and budgets from the caller -----


@pytest.mark.parametrize(
    "name",
    [
        "../client.log",
        "Old/client.log",
        "/etc/client.log",
        "client.log/",
        "./client.log",
        "",
        ".",
        "client.log\x00",
        "client.log\n",
    ],
)
def test_a_path_shaped_log_name_is_refused_by_both_readers(tmp_path, name):
    """`name` is joined to a directory AND looked up in a zip, and only the
    first is protected by the filesystem - so the name rule is the whole guard
    for the second. Holds today; pinned for both readers and the archive path.
    """
    root = _logs_dir(tmp_path)
    (root / "client.log").write_text("line one\n", encoding="utf-8")

    # POSITIVE CONTROL: the plain name reads through both readers.
    assert logs.read(tmp_path, "client.log") == "line one\n"
    assert logs.read_since(tmp_path, "client.log", offset=0).text == "line one\n"

    with pytest.raises(logs.LogError, match="is not a log filename"):
        logs.read(tmp_path, name)
    with pytest.raises(logs.LogError, match="is not a log filename"):
        logs.read(tmp_path, name, previous=True)
    with pytest.raises(logs.LogError, match="is not a log filename"):
        logs.read_since(tmp_path, name, offset=0)


def test_a_log_name_holding_a_nul_byte_is_missing_not_a_crash(tmp_path):
    """`a\\x00.log` passes the name rule (it is one component ending `.log`)
    and reaches the filesystem, which cannot represent it. It comes back as
    LogMissing - the type the `logs` tool turns into `found: false` - rather
    than the ValueError `open()` raises for an embedded NUL. Holds today.
    """
    root = _logs_dir(tmp_path)
    (root / "client.log").write_text("x\n", encoding="utf-8")
    assert logs.read(tmp_path, "client.log") == "x\n"

    with pytest.raises(logs.LogMissing, match="there is no 'a\\\\x00.log'"):
        logs.read(tmp_path, "a\x00.log")
    with pytest.raises(logs.LogMissing):
        logs.read_since(tmp_path, "a\x00.log", offset=0)


@pytest.mark.xfail(
    strict=True,
    raises=OverflowError,
    reason="read_since passes the fingerprint's byte count straight to "
    "handle.read(), so a hand-mangled '99999999999999999999:abc' raises "
    "OverflowError (and a 2**62 count MemoryError) instead of being treated "
    "as no information",
)
def test_an_oversized_fingerprint_is_no_information_not_a_crash(tmp_path):
    """`_same_log`: "Anything unreadable about the recorded fingerprint - an
    old caller's absent one, a hand-mangled value - is NO INFORMATION". The
    fingerprint is a free-text tool argument (`log_since`, `log_watch`), and
    neither OverflowError nor MemoryError is a refusal the MCP surface passes
    through, so the caller sees an opaque tool crash.

    From offset 0 either reading of a bogus fingerprint (same log, or
    rotated) starts at byte 0, so the text is fixed whichever a fix chooses.
    """
    root = _logs_dir(tmp_path)
    (root / "client.log").write_bytes(b"first\nsecond\n")

    # POSITIVE CONTROL: a real fingerprint round-trips, and a merely garbled
    # one is ignored exactly as documented.
    first = logs.read_since(tmp_path, "client.log", offset=0)
    assert (first.text, first.next_offset) == ("first\nsecond\n", 13)
    again = logs.read_since(
        tmp_path, "client.log", offset=13, fingerprint=first.fingerprint
    )
    assert (again.text, again.next_offset, again.restarted) == ("", 13, False)
    garbled = logs.read_since(tmp_path, "client.log", offset=0, fingerprint="x:y")
    assert (garbled.text, garbled.restarted) == ("first\nsecond\n", False)

    since = logs.read_since(
        tmp_path, "client.log", offset=0, fingerprint="99999999999999999999:abc"
    )
    assert (since.text, since.next_offset) == ("first\nsecond\n", 13)


@pytest.mark.xfail(
    strict=True,
    raises=zipfile.BadZipFile,
    reason="logs.read(previous=True) opens the newest Old/*.zip with no "
    "handling, so a truncated or corrupt archive escapes as "
    "zipfile.BadZipFile, which is not a LogError and is masked at the MCP "
    "surface as an unexpected tool error",
)
def test_a_corrupt_archive_is_a_log_error_not_a_zip_traceback(tmp_path):
    """The server surfaces RuntimeError/ValueError subclasses as readable
    refusals and masks everything else. `BadZipFile` subclasses Exception
    directly, so `logs(previous=true)` over a run whose rotation was cut
    short returns no reason at all.
    """
    old = _logs_dir(tmp_path) / logs.ARCHIVE_DIR
    old.mkdir()
    good = old / "run-1.zip"
    with zipfile.ZipFile(good, "w") as archive:
        archive.writestr("client.log", "previous run\n")
    os.utime(good, (1_000, 1_000))

    # POSITIVE CONTROL: the newest archive, when whole, is read.
    assert logs.read(tmp_path, "client.log", previous=True) == "previous run\n"

    torn = old / "run-2.zip"
    torn.write_bytes(good.read_bytes()[:40])
    os.utime(torn, (2_000, 2_000))

    with pytest.raises(logs.LogError):
        logs.read(tmp_path, "client.log", previous=True)


class _Spun(Exception):
    """Raised by the fake clock when a wait polls far past any finite budget."""


class _FakeTime:
    """A clock that advances one second per reading, and a sleep that only
    counts. Deterministic, so the test measures polls rather than wall time."""

    def __init__(self, *, spin_limit: int = 200):
        self.now = 0.0
        self.sleeps: list[float] = []
        self.spin_limit = spin_limit

    def monotonic(self) -> float:
        self.now += 1.0
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if len(self.sleeps) > self.spin_limit:
            raise _Spun(f"still polling after {self.spin_limit} sleeps")


@pytest.mark.xfail(
    strict=True,
    raises=_Spun,
    reason="logs.watch_for never terminates for timeout=NaN: every "
    "'left <= 0' comparison against a NaN deadline is False, and log_watch's "
    "float argument accepts 'nan', so one call wedges the server's global "
    "tool lock forever",
)
def test_a_nan_watch_budget_is_refused_rather_than_waited_out_forever(
    tmp_path, monkeypatch
):
    """Every tool here runs under one lock (`_ONE_AT_A_TIME`), so a call that
    never returns blocks every later call, `stop` included.

    The boundary half is real: the `log_watch` tool's own argument model,
    built by the MCP SDK from the signature, turns the string "nan" into a
    float NaN and hands it through.
    """
    from tmodloader_mcp import server as server_mod

    root = _logs_dir(tmp_path)
    (root / "client.log").write_text("booting\n", encoding="utf-8")

    model = server_mod.mcp._tool_manager._tools["log_watch"].fn_metadata.arg_model
    accepted = model.model_validate(
        {"name": "client.log", "contains": "ready", "timeout": "nan"}
    )
    assert math.isnan(accepted.timeout)

    clock = _FakeTime()
    monkeypatch.setattr(logs, "time", clock)

    # POSITIVE CONTROL: a finite budget, on the same fake clock, ends with an
    # unmatched answer after a bounded number of polls.
    got = logs.watch_for(tmp_path, "client.log", contains="ready", timeout=5.0)
    assert (got.matched, got.lines, got.next_offset) == (False, [], 8)
    assert got.polls == len(clock.sleeps) + 1
    assert got.polls < 10

    clock.sleeps.clear()
    with pytest.raises(ValueError, match="timeout"):
        logs.watch_for(
            tmp_path, "client.log", contains="ready", timeout=accepted.timeout
        )


# ---- api: the limit is a count, not a slice ------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=DID_NOT_RAISE,
    reason="api.search slices scored[:limit] with no bound check, so "
    "limit=-1 returns every match but the last (thousands, on a real index) "
    "and api_search reports truncated=false",
)
def test_a_negative_search_limit_is_refused_rather_than_inverted():
    """`logs.tail` refuses a negative count for exactly this reason ("a
    negative tail is refused rather than silently inverted"); `search` has
    the same slice and no guard. `api_search` takes `limit` straight from the
    caller.
    """
    members = [api.Member(f"Terraria.Main.rain{i}", "field", "int") for i in range(5)]

    # POSITIVE CONTROL: a positive limit is honoured exactly.
    assert [m.path for m in api.search(members, "rain", limit=2)] == [
        "Terraria.Main.rain0",
        "Terraria.Main.rain1",
    ]

    with pytest.raises(ValueError, match="limit"):
        api.search(members, "rain", limit=-1)


# ---- inventory: the mod list and the character header -------------------


@pytest.mark.xfail(
    strict=True,
    raises=DID_NOT_RAISE,
    reason="inventory.mods str()s every enabled.json entry, so [null, 5] "
    "reports mods named 'None' and '5' as enabled instead of refusing a list "
    "it cannot read",
)
def test_an_enabled_list_holding_non_names_is_refused_not_invented(tmp_path):
    """`mods` draws the line itself: an `enabled.json` that "will not parse is
    an error, because it means something wrote a mod list this cannot read -
    which needs a human, not a default". A list of non-strings is that list,
    and `str(None)` is a default with a mod's name on it.
    """
    mods_dir = tmp_path / "Mods"
    mods_dir.mkdir()
    manifest = mods_dir / "enabled.json"

    # POSITIVE CONTROL: a list of names is read as names.
    manifest.write_text(json.dumps(["Biomancy"]), encoding="utf-8")
    assert inventory.mods(tmp_path) == [
        inventory.Mod(name="Biomancy", enabled=True, built_here=False)
    ]

    manifest.write_text(json.dumps([None, 5, "Biomancy"]), encoding="utf-8")
    with pytest.raises(inventory.InventoryError):
        inventory.mods(tmp_path)


def test_every_truncation_of_a_character_header_is_a_player_file_error():
    """The `.plr` reader indexes into decrypted bytes by offsets the bytes
    themselves supply, so every cut point is a chance for an IndexError. All
    of them come back as PlayerFileError, which `players()` lists as an
    unreadable character instead of crashing the whole `inventory` call.
    Holds today.
    """
    whole = plr_bytes("Good")
    # POSITIVE CONTROL: the whole header, and any prefix holding both blocks
    # the name and difficulty live in, reads back.
    assert inventory.parse_player_header(whole) == ("Good", "classic")
    assert inventory.parse_player_header(whole[:32]) == ("Good", "classic")

    for cut in range(32):
        with pytest.raises(inventory.PlayerFileError):
            inventory.parse_player_header(whole[:cut])


@pytest.mark.parametrize(
    ("length_prefix", "message"),
    [
        (b"\xff\xff\xff\xff\xff", "does not terminate"),
        (b"\xff\xff\xff\xff\x0f", "does not fit"),
        (b"\x00", "does not fit"),
    ],
)
def test_a_hostile_name_length_is_refused_by_name(length_prefix, message):
    """The 7-bit length prefix is attacker-shaped: five continuation bytes, a
    four-gigabyte length, and a zero length. Each is a PlayerFileError saying
    which; none reads past the buffer. Holds today.
    """
    good = plr_plaintext("Good")
    assert inventory.parse_player_header(cbc_encrypt(PLR_KEY, PLR_KEY, good)) == (
        "Good",
        "classic",
    )

    # Replace the real prefix (one byte, 0x04) and keep the block alignment.
    forged = good[:24] + length_prefix + good[25:]
    forged = forged[: len(forged) - len(forged) % 16]
    with pytest.raises(inventory.PlayerFileError, match=message):
        inventory.parse_player_header(cbc_encrypt(PLR_KEY, PLR_KEY, forged))


# ---- saves: the restore record and the manifests are files on disk ------


def _snapshot_world(cfg: config_mod.Config) -> None:
    (cfg.save_dir / "Worlds" / "W.wld").write_bytes(b"world-v1")
    saves.take(cfg, "before", pids=_no_pids)


@pytest.mark.xfail(
    strict=True,
    raises=TypeError,
    reason="saves._read_record never checks the types of 'from'/'undo', so a "
    "restore record holding a number there reaches snapshot_root(cfg) / 7 "
    "and restore dies with TypeError instead of the SaveError the record's "
    "own docstring promises",
)
def test_a_restore_record_with_wrong_types_is_a_save_error(tmp_path):
    """`restore_state`: "An unreadable record RAISES" - as SaveError, with the
    instruction to fix or delete it. A TypeError is not a refusal the MCP
    surface passes through, so `save_restore` returns an opaque crash and no
    instruction.
    """
    cfg = _config(tmp_path)
    _snapshot_world(cfg)

    # POSITIVE CONTROL: with no record, the restore runs and puts the bytes
    # back; with a record of the wrong state it refuses by name.
    put = saves.restore(cfg, "before", pids=_no_pids)
    assert (put.label, put.files) == ("before", ("Worlds/W.wld",))
    record = saves.snapshot_root(cfg) / saves.RESTORE_STATE
    record.write_text(json.dumps({"state": "odd", "from": "before", "undo": None}))
    with pytest.raises(saves.SaveError, match="unknown state"):
        saves.restore(cfg, "before", pids=_no_pids)

    record.write_text(json.dumps({"state": "mixed", "from": "before", "undo": 7}))
    with pytest.raises(saves.SaveError, match="restore record"):
        saves.restore(cfg, "before", pids=_no_pids)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="saves.read takes a snapshot's label from its manifest, not from "
    "the directory it read, so a snapshot folder copied by hand lists twice "
    "under the original's label and the copy cannot be named",
)
def test_a_snapshot_is_listed_under_the_directory_it_lives_in(tmp_path):
    """Copying a snapshot directory aside is the obvious way to keep one
    before re-taking its label. The copy's manifest still says the old label,
    so `save_snapshots` shows two entries with one name, `forget('kept')`
    reports forgetting `before`, and `_unheld` compares against the wrong
    folder for one of them.
    """
    cfg = _config(tmp_path)
    _snapshot_world(cfg)

    # POSITIVE CONTROL: a snapshot taken normally lists and reads as itself.
    assert [s.label for s in saves.listing(cfg)] == ["before"]
    assert saves.read(cfg, "before").label == "before"

    root = saves.snapshot_root(cfg)
    shutil.copytree(root / "before", root / "kept")

    labels = [s.label for s in saves.listing(cfg)]
    assert len(labels) == len(set(labels)), f"one label listed twice: {labels}"
    for label in labels:
        assert saves.read(cfg, label).label == label


@pytest.mark.parametrize(
    "label",
    [
        "a\n",
        "a\x00",
        "ａ",  # fullwidth: \w would take it, the label rule must not
        "١",  # Arabic-Indic digit: \d would take it, the label rule must not
        "a" * 65,
        "-a",
        "a/..",
        "a\\b",
    ],
)
def test_a_label_outside_the_ascii_grammar_is_refused(tmp_path, label):
    """A label becomes a directory name. The pattern is anchored with `\\Z`
    and spelled with ASCII classes, so a trailing newline, a NUL, a lookalike
    letter and a non-ASCII digit are all refused. Holds today.
    """
    cfg = _config(tmp_path)
    (cfg.save_dir / "Worlds" / "W.wld").write_bytes(b"world-v1")

    # POSITIVE CONTROL: the 64-character maximum is accepted.
    assert saves.take(cfg, "a" * 64, pids=_no_pids).label == "a" * 64

    with pytest.raises(saves.SaveError, match="is not a usable label"):
        saves.take(cfg, label, pids=_no_pids)
    with pytest.raises(saves.SaveError, match="is not a usable label"):
        saves.restore(cfg, label, pids=_no_pids)
    with pytest.raises(saves.SaveError, match="is not a usable label"):
        saves.forget(cfg, label)


# ---- config: the derived Windows path -------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="windows_path_for translates '/mnt/c/../d/src' textually to "
    "'C:\\..\\d\\src', which Windows resolves to C:\\d\\src while the WSL "
    "path is D:\\src; build_mod would compile a different directory",
)
def test_a_dotdot_out_of_the_drive_mount_does_not_change_the_drive():
    """`load` derives TMODLOADER_MOD_SOURCE_WIN from TMODLOADER_MOD_SOURCE so
    the two cannot name different directories; a `..` that climbs out of
    `/mnt/c` does exactly that. Either the right drive or "unknown" (None,
    which `check` turns into a request for the variable) is acceptable.
    """
    # POSITIVE CONTROL: the ordinary spellings translate exactly.
    assert config_mod.windows_path_for(Path("/mnt/d/src")) == "D:\\src"
    assert config_mod.windows_path_for(Path("/mnt/c")) == "C:\\"

    assert config_mod.windows_path_for(Path("/mnt/c/../d/src")) in ("D:\\src", None)


# ---- launch: a port the mod cannot name ----------------------------------


class _Spawned(Exception):
    """Raised by the fake Popen so a test learns a launch got as far as a spawn."""


@pytest.mark.xfail(
    strict=True,
    raises=_Spawned,
    reason="session.launch accepts any int port and spawns the server with "
    "it; for a port outside 1-65535 DevArtifacts.ServerAddress returns null "
    "while server_address() says 'port70000', so the launch waits out its "
    "whole timeout on files the mod never writes",
)
def test_a_port_outside_the_tcp_range_is_refused_before_anything_starts(
    tmp_path, monkeypatch
):
    """The mod reads the port off its own command line and refuses anything
    outside 1-65535 (`port < 1 || port > 65535` in DevArtifacts.cs), leaving
    its server answers unsuffixed. This side composes `port70000` regardless.
    `launch` refuses what can never become ready (singleplayer, an empty
    server, a WSL world path) for the same reason this should be refused.
    """
    cfg = _config(tmp_path)
    spawned: list[list[str]] = []

    def popen(cmd, **_):
        spawned.append(list(cmd))
        raise _Spawned(cmd[0])

    monkeypatch.setattr(session_mod, "_pid_table", lambda _cfg: {})
    monkeypatch.setattr(session_mod.subprocess, "Popen", popen)

    # POSITIVE CONTROL: an ordinary port reaches the server's command line.
    with pytest.raises(_Spawned):
        session_mod.launch(cfg, "server_client", port=7810, player="n43n", timeout=1)
    assert spawned[0][spawned[0].index("-port") + 1] == "7810"

    spawned.clear()
    with pytest.raises(session_mod.SessionError, match="port"):
        session_mod.launch(cfg, "server_client", port=70000, player="n43n", timeout=1)
    assert spawned == []
