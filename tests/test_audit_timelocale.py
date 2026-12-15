"""Audit: time, timezone and locale.

What this file covers, and why each part is here rather than assumed:

- CLOCKS. Every age and deadline in this harness is epoch arithmetic
  (`time.time()` against `st_mtime`, or against a number another session wrote).
  None of it parses a local time, so a DST switch or a `TZ` change must not move
  any answer. The tests pin that at the two 2026 US transitions, under a zone
  that observes them, and prove the zone took effect before trusting the result.
- TEXT FROM ANOTHER PROCESS. The mod writes UTF-8 with CRLF; Windows tools write
  in the console code page; Notepad writes a BOM. Each reader is driven with the
  bytes those writers produce, not with the text a test author would type.
- WINDOWS VERSUS POSIX PATHS. A Windows path is a string here, never a `Path`,
  so its separators, drive letters and case rules are checked as strings.

A test marked `xfail(strict=True, raises=...)` reproduces a bug in the current
source. `raises=` pins the failure to the stated cause: the test still fails if
it breaks for any other reason, and XPASS fails it once the bug is fixed, so the
marker cannot outlive the bug silently. Each such test runs its positive control
first, so a broken legitimate path fails it with a different exception.
"""

from __future__ import annotations

import calendar
import json
import locale
import os
import time
from pathlib import Path

import pytest

from tmodloader_mcp import build, diag, heartbeat, inventory, logs, saves, triggers
from tmodloader_mcp import config as config_mod
from tmodloader_mcp import session as session_mod

#: 2026-03-08 07:00:00 UTC: 02:00 EST becomes 03:00 EDT (spring forward).
SPRING_FORWARD = calendar.timegm((2026, 3, 8, 7, 0, 0))
#: 2026-11-01 06:00:00 UTC: 02:00 EDT becomes 01:00 EST (the hour repeats).
FALL_BACK = calendar.timegm((2026, 11, 1, 6, 0, 0))

_NEW_YORK = Path("/usr/share/zoneinfo/America/New_York")


@pytest.fixture
def new_york():
    """Run the test under America/New_York, then put the process zone back.

    Managed by hand rather than through `monkeypatch`: `time.tzset()` must run
    AFTER the variable is restored, and monkeypatch restores at its own
    teardown, which is later than this fixture's.
    """
    if not _NEW_YORK.is_file() or not hasattr(time, "tzset"):
        pytest.skip("needs the system tz database and time.tzset()")
    before = os.environ.get("TZ")
    os.environ["TZ"] = "America/New_York"
    time.tzset()
    try:
        # The zone really is in force, DST included: one second before the
        # switch is 01:59:59 EST and the switch itself reads 03:00 EDT. Without
        # this a missing zone file falls back to UTC and every test below
        # passes without having tested anything about DST.
        assert time.localtime(SPRING_FORWARD - 1)[3:6] == (1, 59, 59)
        assert time.localtime(SPRING_FORWARD)[3:6] == (3, 0, 0)
        assert time.localtime(SPRING_FORWARD).tm_isdst == 1
        yield
    finally:
        if before is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = before
        time.tzset()


def _cfg(root: Path, **overrides) -> config_mod.Config:
    save = root / "tModLoader"
    (save / "Worlds").mkdir(parents=True, exist_ok=True)
    (save / "Players").mkdir(parents=True, exist_ok=True)
    fields = {
        "tml_dir": root / "tml",
        "save_dir": save,
        "mod_source": Path("/mnt/c/Users/José/ModSources/Yours"),
        "mod_source_win": r"C:\Users\José\ModSources\Yours",
        "mod_name": "Yours",
        "world_win": r"C:\Users\José\Documents\My Games\Worlds\Mundo Ñandú.wld",
        "taskkill": root / "taskkill.exe",
        "tasklist": root / "tasklist.exe",
        "powershell": root / "ps" / "powershell.exe",
    }
    fields.update(overrides)
    return config_mod.Config(**fields)


def _fake_exe(path: Path, *, out: bytes = b"", err: bytes = b"", code: int = 0):
    """A real executable standing in for a Windows tool: it writes exactly
    these BYTES to stdout and stderr and exits with `code`.

    Real execution, not a patched `subprocess.run`: the decoding under test
    happens inside `subprocess`, between the pipe and the caller, which a
    patched `run` returning ready-made strings skips entirely.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    (path.parent / f"{path.name}.out").write_bytes(out)
    (path.parent / f"{path.name}.err").write_bytes(err)
    path.write_text(
        f'#!/bin/sh\ncat "$0.out"\ncat "$0.err" >&2\nexit {code}\n',
        encoding="ascii",
    )
    path.chmod(0o755)


def _locale_rejects(data: bytes) -> bool:
    """Whether `subprocess`'s text mode would refuse these bytes here."""
    try:
        data.decode(locale.getpreferredencoding(False))
    except UnicodeDecodeError:
        return True
    return False


#: An OEM-code-page byte (cp850/cp437 `é`) that UTF-8 cannot start a character
#: with. What a Windows console tool writes for `José` or `Accès`.
_OEM_E_ACUTE = "é".encode("cp850")

_needs_strict_locale = pytest.mark.skipif(
    not _locale_rejects(_OEM_E_ACUTE),
    reason="this locale decodes OEM bytes (e.g. cp1252), so nothing crashes here",
)


# ---- clocks: ages are epoch arithmetic, whatever the zone says -------------


def test_heartbeat_age_ignores_the_zone_and_the_spring_forward_hour(tmp_path, new_york):
    """The heartbeat was written at the instant 02:00 local stops existing.

    A local-time reading of either side would be an hour out here, which is
    20x `HEARTBEAT_MAX_AGE` and would turn a live game stale or a dead one
    live. Epoch arithmetic cannot see the switch.
    """
    hb = tmp_path / "yours-hooks.txt"
    hb.write_text("world-ready: True\r\narmed: True\r\ndedServ: True\r\n")
    os.utime(hb, (SPRING_FORWARD, SPRING_FORWARD))

    read = heartbeat.read(hb, now=SPRING_FORWARD + 30.0)
    assert read.age == 30.0
    assert read.live is True
    assert read.side == "server"
    assert triggers.heartbeat_is_live(hb, now=SPRING_FORWARD + 30.0) is True

    # The bound is inclusive and exact, an hour's DST jump or not.
    assert heartbeat.read(hb, now=SPRING_FORWARD + 45.0).live is True
    stale = heartbeat.read(hb, now=SPRING_FORWARD + 45.5)
    assert stale.age == 45.5
    assert stale.live is False
    assert triggers.heartbeat_is_live(hb, now=SPRING_FORWARD + 45.5) is False
    assert heartbeat.diagnose(stale).startswith("heartbeat is stale (46s old)")


def test_the_capture_stamp_waits_out_an_epoch_second_in_the_repeated_hour(
    tmp_path, new_york
):
    """01:59:59.75 EDT, then the clock reads 01:00 again.

    Terraria names a capture after the second it was taken in; the wait has
    to cross ONE second, and the local clock running backwards an hour must
    not stretch or skip it.
    """
    stamp = tmp_path / "yours-capture.stamp"
    session_mod._write_stamp(stamp, FALL_BACK - 0.25)

    assert stamp.read_text(encoding="ascii") == f"{FALL_BACK - 1}.750000"
    assert session_mod._stamp_wait(stamp, now=FALL_BACK - 0.25) == 0.25
    assert session_mod._stamp_wait(stamp, now=FALL_BACK - 0.125) == 0.125
    # Control: the recorded second is over, so nothing is owed.
    assert session_mod._stamp_wait(stamp, now=FALL_BACK) == 0.0
    assert session_mod._stamp_wait(stamp, now=FALL_BACK + 3600.0) == 0.0


def test_a_lock_deadline_is_read_only_in_the_spelling_the_harness_writes(tmp_path):
    """The deadline is `{:.6f}`, which is never localised: a `,` decimal from
    a de-DE writer must arrive as "no deadline" (the old contract), not as a
    number a thousand times further away."""
    lock = tmp_path / "yours-capture.lock"

    lock.write_text(session_mod._lock_payload(SPRING_FORWARD + 0.5), encoding="utf-8")
    assert lock.read_text(encoding="utf-8").splitlines()[1] == "1772953200.500000"
    assert session_mod._lock_deadline(lock) == SPRING_FORWARD + 0.5

    lock.write_text("4242\n1772953200,500000", encoding="utf-8")
    assert session_mod._lock_deadline(lock) is None


@pytest.mark.parametrize(
    ("text", "error"),
    [
        pytest.param("nan", ValueError, id="nan"),
        pytest.param("inf", OverflowError, id="inf"),
        pytest.param("-inf", OverflowError, id="minus-inf"),
        pytest.param("1e999", OverflowError, id="overflowing-literal"),
    ],
)
def test_a_stamp_that_parses_to_a_non_finite_number_costs_nothing(
    tmp_path, text, error, request
):
    request.applymarker(
        pytest.mark.xfail(
            strict=True,
            raises=error,
            reason=(
                "_stamp_wait guards float() but not math.floor(): a stamp "
                "reading nan/inf raises instead of returning 0.0"
            ),
        )
    )
    stamp = tmp_path / "yours-capture.stamp"

    # Positive control: an ordinary stamp still produces its exact wait.
    stamp.write_text("1000.25", encoding="utf-8")
    assert session_mod._stamp_wait(stamp, now=1000.5) == 0.5

    # `float()` accepts these, so they get past the parse guard. The function
    # promises zero for anything doubtful; `_lock_deadline` already refuses
    # the same values with `math.isfinite`.
    stamp.write_text(text, encoding="utf-8")
    assert session_mod._stamp_wait(stamp, now=1000.5) == 0.0


@pytest.mark.xfail(
    strict=True,
    raises=ValueError,
    reason=(
        "a capture stamp reading 'nan' makes every _claim_capture raise "
        "ValueError, and nothing ever rewrites the stamp"
    ),
)
def test_a_nan_stamp_does_not_wedge_the_capture_lock(tmp_path):
    cfg = _cfg(tmp_path)
    sess = session_mod.Session(cfg=cfg, mode="server_client", port=1, player="Zoë")
    lock = cfg.artifact(cfg.artifacts.capture_lock, server=False)
    stamp = cfg.artifact(cfg.artifacts.capture_stamp, server=False)

    # Positive control: with a sane stamp from long ago the claim is free.
    session_mod._write_stamp(stamp, 1000.0)
    remaining, note = sess._claim_capture(lock, stamp, timeout=5.0)
    assert 0 < remaining <= 5.0
    assert note is None
    assert lock.is_file()
    lock.unlink()

    # The stamp is only rewritten by `_release_capture`, which runs only after
    # a claim succeeds - so a claim that raises here raises for every capture
    # from every session until somebody deletes the file by hand.
    stamp.write_text("nan", encoding="utf-8")
    remaining, note = sess._claim_capture(lock, stamp, timeout=5.0)
    assert 0 < remaining <= 5.0
    assert lock.is_file()


# ---- text another process wrote --------------------------------------------


def test_logs_are_decoded_as_utf8_whatever_the_locale(tmp_path):
    """One UTF-8 line and one cp1252 line, as a Windows-side log can hold
    after a plugin writes in the ANSI code page. The UTF-8 must decode and the
    stray byte must become U+FFFD - never a crash, never locale-dependent
    mojibake."""
    root = tmp_path / "tml"
    folder = logs.directory(root)
    folder.mkdir(parents=True)
    (folder / "client.log").write_bytes(
        "[07:00:00] Zoë joined Mundo Ñandú\r\n".encode() + b"caf\xe9\r\n"
    )

    # Text mode, so the Windows CRLF also arrives as `\n`.
    assert logs.read(root, "client.log") == (
        "[07:00:00] Zoë joined Mundo Ñandú\ncaf\ufffd\n"
    )
    assert logs.tail(logs.read(root, "client.log"), contains="ZOË") == [
        "[07:00:00] Zoë joined Mundo Ñandú"
    ]


def test_log_offsets_are_bytes_across_crlf_and_multibyte_names(tmp_path):
    root = tmp_path / "tml"
    folder = logs.directory(root)
    folder.mkdir(parents=True)
    log = folder / "server.log"
    log.write_bytes("Zoë joined\r\nñ\r\npart".encode())

    first = logs.read_since(root, "server.log", offset=0)
    assert first.text == "Zoë joined\r\nñ\r\n"
    # 13 bytes for the first line (ë is two), 4 for the second: a character
    # count would say 15, and resuming there would cut `ñ` in half.
    assert first.next_offset == 17
    assert first.restarted is False

    with log.open("ab") as handle:
        handle.write(b"ial\r\n")
    second = logs.read_since(
        root, "server.log", offset=first.next_offset, fingerprint=first.fingerprint
    )
    assert second.text == "partial\r\n"
    assert second.next_offset == 26
    assert second.restarted is False


def test_a_crlf_heartbeat_types_its_fields_and_leaves_the_clock_text_alone():
    """The mod writes `written: HH:mm:ssZ` in UTC. It is a label for a
    human, not a time this side compares, so it must stay text, and the
    booleans beside it must type the same through both readers.

    What this can fail on: a clock value coerced to anything but its string,
    or either reader keeping a `\\r` in a value. It is NOT a test of any one
    CRLF step: `parse` normalises line endings, strips the line and strips the
    value, so removing any single one of those survives here (checked by
    mutating each), and only the outcome is pinned."""
    text = (
        "world-ready: True\r\narmed: False\r\ndedServ: False\r\n"
        "written: 07:00:00Z\r\npolls: 12\r\n"
    )

    assert diag.parse(text) == {
        "world-ready": True,
        "armed": False,
        "dedServ": False,
        "written": "07:00:00Z",
        "polls": 12,
    }
    assert triggers.world_is_ready(text) is True
    # Control: the same file saying False reads False through both readers.
    not_ready = text.replace("world-ready: True", "world-ready: False")
    assert triggers.world_is_ready(not_ready) is False
    assert diag.parse(not_ready)["world-ready"] is False


@pytest.mark.xfail(
    strict=True,
    raises=inventory.InventoryError,
    reason=(
        "inventory.mods refuses an enabled.json saved with a UTF-8 BOM, which "
        "Windows editors write and tModLoader reads"
    ),
)
def test_an_enabled_list_saved_with_a_bom_is_read(tmp_path):
    folder = tmp_path / "Mods"
    folder.mkdir()
    manifest = folder / "enabled.json"

    # Positive control: the same list without the BOM.
    manifest.write_bytes(b'["Biomancy"]')
    assert inventory.mods(tmp_path) == [
        inventory.Mod(name="Biomancy", enabled=True, built_here=False)
    ]

    manifest.write_bytes(b'\xef\xbb\xbf["Biomancy"]')
    assert inventory.mods(tmp_path) == [
        inventory.Mod(name="Biomancy", enabled=True, built_here=False)
    ]


@_needs_strict_locale
@pytest.mark.xfail(
    strict=True,
    raises=UnicodeDecodeError,
    reason=(
        "build.build decodes tModLoader's output with the locale codec, "
        "strictly: one OEM-code-page byte raises instead of a BuildResult"
    ),
)
def test_build_output_in_the_console_code_page_still_yields_a_result(tmp_path):
    cfg = _cfg(tmp_path)
    dotnet = cfg.tml_dir / "dotnet" / "dotnet.exe"
    line = b"(3,1): warning CS0168\r\nCompilation finished with 0 errors and 1 warnings\r\n"

    # Positive control: the same build, with the path in UTF-8.
    _fake_exe(dotnet, out="C:\\Users\\José\\Yours\\A.cs".encode() + line)
    done = build.build(cfg, timeout=30.0)
    assert (done.ok, done.errors, done.warnings, done.game_was_open) == (
        True,
        0,
        1,
        False,
    )

    # The same output as a Windows console writes it: `é` in cp850.
    _fake_exe(dotnet, out=b"C:\\Users\\Jos" + _OEM_E_ACUTE + b"\\Yours\\A.cs" + line)
    done = build.build(cfg, timeout=30.0)
    assert (done.ok, done.errors, done.warnings) == (True, 0, 1)


@_needs_strict_locale
@pytest.mark.xfail(
    strict=True,
    raises=UnicodeDecodeError,
    reason=(
        "session._pid_table catches OSError/SubprocessError only, so a "
        "localised PowerShell error in cp850 escapes as UnicodeDecodeError"
    ),
)
def test_a_localised_powershell_error_is_a_failed_query_not_a_crash(tmp_path):
    cfg = _cfg(tmp_path)

    # Positive controls: a CRLF answer parses, and an ASCII failure is None.
    _fake_exe(cfg.powershell, out=b"1234 134100000000000000\r\n")
    assert session_mod._pid_table(cfg) == {1234: "134100000000000000"}
    _fake_exe(cfg.powershell, err=b"Get-CimInstance : Access denied\r\n", code=1)
    assert session_mod._pid_table(cfg) is None

    # French Windows: `Accès refusé` in the console code page. `_tml_pids`
    # should turn None into its SessionError, and the cleanup form
    # `_tml_pids_or_empty` must not raise at all.
    _fake_exe(
        cfg.powershell,
        err="Get-CimInstance : Accès refusé\r\n".encode("cp850"),
        code=1,
    )
    assert session_mod._pid_table(cfg) is None


# ---- Windows paths are strings, and Windows rules apply to them ------------


@pytest.mark.parametrize(
    ("wsl", "windows"),
    [
        ("/mnt/c/Users/José/My Games/Terraria", r"C:\Users\José\My Games\Terraria"),
        ("/mnt/d/SteamLibrary/steamapps", r"D:\SteamLibrary\steamapps"),
        ("/mnt/D/Mods", r"D:\Mods"),
        ("/mnt/c", "C:\\"),
        ("/mnt/c/", "C:\\"),
        ("/mnt/wsl/shared", None),
        ("/mnt/cd/x", None),
        ("/home/zoë/mods", None),
        ("mnt/c/relative", None),
    ],
)
def test_windows_path_for_maps_drive_mounts_and_nothing_else(wsl, windows):
    assert config_mod.windows_path_for(Path(wsl)) == windows


@pytest.mark.parametrize(
    ("world", "stem"),
    [
        (r"C:\Users\José\Documents\My Games\Worlds\Mundo Ñandú.wld", "Mundo Ñandú"),
        ("C:/Users/José/Worlds/Mundo Ñandú.WLD", "Mundo Ñandú"),
        (r"\\wsl.localhost\Ubuntu\home\zoë\W.wld", "W"),
        ("Mundo Ñandú", "Mundo Ñandú"),
        ("archive.wld.bak", "archive.wld.bak"),
    ],
)
def test_world_stem_reads_windows_spellings(world, stem):
    assert saves.world_stem(world) == stem


def test_world_stem_refuses_a_directory_and_accepts_its_world():
    with pytest.raises(saves.SaveError, match="does not name a world"):
        saves.world_stem("C:\\Worlds\\")
    assert saves.world_stem("C:\\Worlds\\A.wld") == "A"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "config._same_windows_path treats C:/x and C:\\x as two directories, so "
        "check() blocks every tool for a forward-slash MOD_SOURCE_WIN"
    ),
)
def test_a_forward_slash_windows_spelling_names_the_same_mod_source(tmp_path):
    source = Path("/mnt/c/Users/José/ModSources/Yours")

    def problems(win: str) -> list[str]:
        return config_mod._windows_source_problems(
            _cfg(tmp_path, mod_source=source, mod_source_win=win)
        )

    # Positive controls: case and a trailing separator are not differences,
    # and a genuinely different directory is still reported.
    assert problems(r"C:\Users\José\ModSources\Yours") == []
    assert problems("c:\\users\\josé\\modsources\\yours\\") == []
    assert len(problems(r"C:\Users\José\ModSources\Theirs")) == 1

    # Windows, and tModLoader's `-build`, accept `/` as a separator.
    assert problems("C:/Users/José/ModSources/Yours") == []


def test_a_non_ascii_world_round_trips_and_every_record_stays_ascii(tmp_path):
    """The snapshot manifest and the restore record are written with the
    LOCALE's default codec (`write_text()` with no encoding) and read back as
    UTF-8. That is only safe while both are pure ASCII, which `json.dumps`
    guarantees by escaping - so a world called `Mundo Ñandú` is the case that
    would break first if the escaping were ever turned off."""
    cfg = _cfg(tmp_path)
    world = cfg.save_dir / "Worlds" / "Mundo Ñandú.wld"
    world.write_bytes(b"world-v1")
    (cfg.save_dir / "Players" / "Zoë.plr").write_bytes(b"player-v1")

    held = saves.take(cfg, "pre", pids=lambda _cfg: set())
    assert held.files == ("Worlds/Mundo Ñandú.wld", "Players/Zoë.plr")
    root = saves.snapshot_root(cfg)
    manifest = (root / "pre" / saves.MANIFEST).read_bytes()
    assert manifest.isascii()
    assert json.loads(manifest)["files"] == list(held.files)

    world.write_bytes(b"world-v2")
    done = saves.restore(cfg, "pre", pids=lambda _cfg: set())
    assert done.files == ("Worlds/Mundo Ñandú.wld", "Players/Zoë.plr")
    assert done.undo == saves.BEFORE_RESTORE
    assert world.read_bytes() == b"world-v1"

    record = (root / saves.RESTORE_STATE).read_bytes()
    assert record.isascii()
    assert saves.restore_state(cfg) == {
        "state": "restored",
        "from": "pre",
        "undo": saves.BEFORE_RESTORE,
    }
    assert json.loads(record)["world"] == "Mundo Ñandú"
