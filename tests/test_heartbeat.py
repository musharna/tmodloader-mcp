"""Heartbeat reading: which silence, not just whether there was one.

Real files on disk with real mtimes throughout — `os.utime` rather than a
patched clock, because the staleness rule reads `st_mtime` and a fake clock
would test the fake. The one thing mocked is nothing.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from tmodloader_mcp import heartbeat

# Copied verbatim off the install on 2026-08-09 (`biomancy-hooks.txt`), not
# composed from memory. A parser tested only against text its author wrote
# handles exactly the shapes its author remembered.
CLIENT = """\
hooks-seen: PostUpdateEverything,PostUpdateInput,UpdateUI
gameMenu: False
dedServ: False
savepath: C:\\Users\\someone\\Documents\\My Games\\Terraria\\tModLoader
trigger-path: C:\\Users\\someone\\Documents\\My Games\\Terraria\\tModLoader\\biomancy-capture.trigger
trigger-exists: False
world-ready: True
capture-ready: True
armed: True
polls: 194
written: 20:19:07Z
"""

# The same run's server side. `dedServ: True` and `capture-ready: False` — a
# server cannot photograph anything, which is a real difference between the
# sides and not an error.
SERVER = """\
hooks-seen: PostUpdateEverything,PostUpdateWorld
gameMenu: False
dedServ: True
savepath: C:\\Users\\someone\\Documents\\My Games\\Terraria\\tModLoader
trigger-exists: False
world-ready: True
capture-ready: False
armed: True
polls: 120
written: 20:19:04Z
"""


def _write(tmp_path, text, *, age=0.0, name="hooks.txt"):
    """A heartbeat file that is genuinely `age` seconds old."""
    p = tmp_path / name
    p.write_text(text)
    if age:
        stamp = time.time() - age
        os.utime(p, (stamp, stamp))
    return p


def test_an_absent_heartbeat_is_an_answer_not_an_error():
    """THE MOST INFORMATIVE READING THIS CAN PRODUCE.

    No file means nothing ever wrote one: the mod is not loaded, not enabled,
    or built without the dev bridge. Raising here would turn the clearest
    diagnosis available into a failure to produce one.
    """
    hb = heartbeat.read(Path("/nonexistent/hooks.txt"))
    assert hb.present is False
    assert hb.live is False
    assert hb.age is None
    assert hb.fields == {}
    assert "not loaded" in heartbeat.diagnose(hb)


def test_a_stale_heartbeat_is_distinguished_from_a_live_one(tmp_path):
    """The file SURVIVES THE PROCESS.

    Existence is not liveness — a dead game leaves a heartbeat that reads
    exactly like a running one to anything that only asks whether it is there.
    """
    fresh = heartbeat.read(_write(tmp_path, CLIENT, name="fresh.txt"))
    stale = heartbeat.read(_write(tmp_path, CLIENT, age=600, name="stale.txt"))

    assert fresh.live is True
    assert stale.live is False
    # POSITIVE CONTROL: the stale one is fully present and parsed. If this
    # asserted only `live is False`, a read that returned nothing at all would
    # pass it while telling the caller nothing.
    assert stale.present is True
    assert stale.fields["polls"] == 194
    assert stale.age is not None and stale.age > 500
    assert "stale" in heartbeat.diagnose(stale)


def test_the_side_comes_from_the_mod_not_the_filename(tmp_path):
    """`dedServ` is the mod's statement; the filename is our convention.

    Written to deliberately MISMATCHING names, because a `side_of` that read
    the path would pass a test where the two agree and be wrong in the only
    case that distinguishes them.
    """
    client = heartbeat.read(_write(tmp_path, CLIENT, name="hooks-server.txt"))
    server = heartbeat.read(_write(tmp_path, SERVER, name="hooks.txt"))

    assert client.side == "client"
    assert server.side == "server"


def test_the_booleans_are_booleans(tmp_path):
    """Pins the parser change. `"False"` is truthy; six fields here are bools."""
    hb = heartbeat.read(_write(tmp_path, CLIENT))
    assert hb.fields["armed"] is True
    assert hb.fields["trigger-exists"] is False
    assert hb.fields["gameMenu"] is False
    assert hb.world_ready is True
    assert hb.armed is True


def test_capture_ready_differs_between_the_sides(tmp_path):
    """A server cannot photograph anything. Real difference, not an error."""
    client = heartbeat.read(_write(tmp_path, CLIENT, name="c.txt"))
    server = heartbeat.read(_write(tmp_path, SERVER, name="s.txt"))
    assert client.fields["capture-ready"] is True
    assert server.fields["capture-ready"] is False


@pytest.mark.parametrize(
    "edit,expected",
    [
        ("world-ready: True", "can answer"),
        ("world-ready: False", "still starting up"),
        ("armed: False", "not armed"),
    ],
)
def test_diagnose_names_each_silence_separately(tmp_path, edit, expected):
    """Four causes that need four different actions.

    They all arrived as one sentence about a timeout, which is why the fields
    are reported and not just consulted.
    """
    key = edit.split(":")[0]
    text = "\n".join(
        edit if line.startswith(f"{key}:") else line
        for line in CLIENT.strip().split("\n")
    )
    hb = heartbeat.read(_write(tmp_path, text + "\n"))
    assert expected in heartbeat.diagnose(hb)


def test_an_unreadable_heartbeat_does_not_invent_a_fresh_one(tmp_path):
    """A made-up age of 0.0 would read as the freshest possible heartbeat.

    The failure is forced by pointing the reader at a DIRECTORY, which exists
    and is not a file — `is_file()` says no, so this lands on the absent path
    rather than pretending to a reading it never took.
    """
    d = tmp_path / "hooks.txt"
    d.mkdir()
    hb = heartbeat.read(d)
    assert hb.present is False
    assert hb.age is None


def test_it_finds_one_file_per_client(tmp_path):
    (tmp_path / "biomancy-hooks-n43n-003f.txt").write_text("side: client\n")
    (tmp_path / "biomancy-hooks-big-bird-44a3.txt").write_text("side: client\n")
    found = heartbeat.client_files(tmp_path, "biomancy")
    assert sorted(p.name for p in found) == [
        "biomancy-hooks-big-bird-44a3.txt",
        "biomancy-hooks-n43n-003f.txt",
    ]


def test_an_unsuffixed_heartbeat_is_a_client_with_no_character_yet(tmp_path):
    """The one place the old name survives, carrying a new meaning.

    `launch` tells "live, no world" from "absent" by reading a heartbeat
    written BEFORE a world is up — and before a world is up there is no
    LocalPlayer to build a token from. Dropping this file would make the
    harness blind at exactly the moment the heartbeat matters most.
    """
    (tmp_path / "biomancy-hooks.txt").write_text("side: client\n")
    found = heartbeat.client_files(tmp_path, "biomancy")
    assert [p.name for p in found] == ["biomancy-hooks.txt"]


def test_the_servers_file_is_not_mistaken_for_a_clients(tmp_path):
    # `-server` is a side suffix, not a player token, and a glob loose enough
    # to catch it would report the dedicated server as a client.
    (tmp_path / "biomancy-hooks-server.txt").write_text("side: server\n")
    (tmp_path / "biomancy-hooks-n43n-003f.txt").write_text("side: client\n")
    found = heartbeat.client_files(tmp_path, "biomancy")
    # Positive control in the same test: the real client IS found, so this
    # cannot pass by finding nothing at all.
    assert [p.name for p in found] == ["biomancy-hooks-n43n-003f.txt"]


def test_another_mods_heartbeat_is_not_ours(tmp_path):
    (tmp_path / "othermod-hooks-n43n-003f.txt").write_text("side: client\n")
    assert heartbeat.client_files(tmp_path, "biomancy") == []


def test_a_file_deleted_between_the_stat_and_the_read_is_present_but_unreadable(
    tmp_path, monkeypatch
):
    """Another launch's stale-artifact clear can take the unsuffixed slot in
    exactly this window. The stat's guard already named the right answer for
    a file that stops cooperating mid-read; the read used to escape as a raw
    FileNotFoundError out of a five-minute launch instead of giving it."""
    path = tmp_path / "biomancy-hooks.txt"
    path.write_text("dedServ: False\nworld-ready: True\n")

    real_read = Path.read_text

    def vanishes(self, *args, **kwargs):
        if self == path:
            raise FileNotFoundError(path)
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", vanishes)

    hb = heartbeat.read(path)

    assert hb.present and not hb.live and hb.fields == {}


def test_a_filename_ending_in_a_newline_is_not_a_heartbeat(tmp_path):
    # A newline is a legal byte in a Linux filename, and `$` matches before it (#61).
    (tmp_path / "biomancy-hooks-n43n-003f.txt\n").write_text("side: client\n")
    (tmp_path / "biomancy-hooks-big-bird-44a3.txt").write_text("side: client\n")
    found = heartbeat.client_files(tmp_path, "biomancy")
    # Positive control in the same test: the real client IS found.
    assert [p.name for p in found] == ["biomancy-hooks-big-bird-44a3.txt"]


def _unstatable(monkeypatch, path):
    """Make `os.stat` refuse `path` the way an unreadable directory does.

    `os.stat` rather than `Path.stat`, because `Path.is_file` and `Path.stat`
    both land there - a patch on one method would leave the other honest and
    test only half of the read.
    """
    real_stat = os.stat

    def refuses(target, *args, **kwargs):
        if os.fspath(target) == os.fspath(path):
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return real_stat(target, *args, **kwargs)

    monkeypatch.setattr(os, "stat", refuses)


def test_a_heartbeat_that_cannot_be_statd_is_present_but_unreadable(
    tmp_path, monkeypatch
):
    """`is_file()` re-raises EACCES on 3.12 and 3.13, so the stat guard below
    it - written for exactly "cannot be stat'd" - never ran, and one client's
    unreadable heartbeat raised out of a tool that reads EVERY side's. The
    failure belongs to that one entry; the rest of the listing still reads."""
    bad = tmp_path / "biomancy-hooks-n43n-003f.txt"
    good = tmp_path / "biomancy-hooks-big-bird-44a3.txt"
    bad.write_text(CLIENT)
    good.write_text(CLIENT)
    _unstatable(monkeypatch, bad)

    readings = {
        p.name: heartbeat.read(p) for p in heartbeat.client_files(tmp_path, "biomancy")
    }

    unreadable = readings[bad.name]
    assert unreadable.present is True
    assert unreadable.live is False
    assert unreadable.age is None
    assert unreadable.fields == {}
    assert heartbeat.diagnose(unreadable) == "heartbeat present but unreadable."
    # POSITIVE CONTROL in the same listing: the readable client is fully read.
    fine = readings[good.name]
    assert fine.present and fine.live and fine.world_ready and fine.armed


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root ignores directory permissions, so mode 000 cannot refuse it",
)
def test_a_real_permission_denied_heartbeat_is_present_but_unreadable(tmp_path):
    """The same refusal from the real filesystem, not a patched `os.stat`."""
    locked = tmp_path / "locked"
    locked.mkdir()
    path = locked / "biomancy-hooks.txt"
    path.write_text(CLIENT)
    locked.chmod(0)
    try:
        hb = heartbeat.read(path)
    finally:
        locked.chmod(0o755)
    assert hb.present is True and hb.live is False and hb.age is None
    # POSITIVE CONTROL: once the directory is readable the same file reads.
    assert heartbeat.read(path).world_ready is True


def test_a_symlink_loop_in_the_heartbeats_place_is_not_reported_absent(tmp_path):
    """Something IS on disk under the heartbeat's name. "No heartbeat on disk -
    the mod is not loaded" names a fix (enable the mod) for a fault that is not
    there. Unlike EACCES this needs no privilege drop, so it runs as root too."""
    loop = tmp_path / "biomancy-hooks.txt"
    loop.symlink_to(loop)
    hb = heartbeat.read(loop)
    assert hb.present is True
    assert hb.age is None and hb.live is False
    assert heartbeat.diagnose(hb) == "heartbeat present but unreadable."
    # POSITIVE CONTROL: a path with nothing at all there is still absent.
    gone = heartbeat.read(tmp_path / "biomancy-hooks-n43n-003f.txt")
    assert gone.present is False


def test_an_empty_stale_heartbeat_is_diagnosed_stale(tmp_path):
    """`File.WriteAllText` truncates before it writes, so a game killed inside
    that window leaves an EMPTY heartbeat. Its age is known and says the game
    is gone; "unreadable" threw that away and named no action."""
    hb = heartbeat.read(_write(tmp_path, "", age=600, name="dead.txt"))
    assert hb.present is True and hb.fields == {}
    assert hb.age is not None and hb.age > 500
    assert "stale" in heartbeat.diagnose(hb)
    # POSITIVE CONTROL: a FRESH empty file is a torn read of a live writer,
    # not a dead game, and stays "unreadable".
    fresh = heartbeat.read(_write(tmp_path, "", name="torn.txt"))
    assert fresh.live is True
    assert heartbeat.diagnose(fresh) == "heartbeat present but unreadable."


# --- Invariants, table-driven ------------------------------------------------
#
# hypothesis is not a dev dependency here and adding it would move the lockfile,
# so each invariant is checked over a hand-built table that reaches its edges:
# the exact staleness boundary, names the token rule has to fold, and every
# reading `diagnose` can be handed.

# A whole-second mtime, so `now - mtime` is exact in a float and the boundary
# below is tested AT the boundary rather than a rounding error either side.
_MTIME = 1_700_000_000


@pytest.mark.parametrize(
    "max_age,delta,live",
    [
        (45.0, 0.0, True),
        (45.0, 44.0, True),
        (45.0, 45.0, True),  # inclusive: the boundary is still live
        (45.0, 45.5, False),
        (45.0, 10**9, False),
        (0.0, 0.0, True),
        (0.0, 0.5, False),
        (1.5, 1.5, True),
        (1.5, 2.0, False),
    ],
)
def test_live_is_age_within_max_age_inclusive(tmp_path, max_age, delta, live):
    path = tmp_path / "hooks.txt"
    path.write_text(CLIENT)
    os.utime(path, (_MTIME, _MTIME))

    hb = heartbeat.read(path, now=_MTIME + delta, max_age=max_age)

    assert hb.age == delta
    assert hb.live is live
    # The contents are parsed whatever the age: staleness never costs fields.
    assert hb.present is True and hb.fields["polls"] == 194
    assert ("stale" in heartbeat.diagnose(hb)) is (not live)


def test_the_default_window_is_the_one_launch_uses(tmp_path):
    """The tool and `launch` must call the same file live, or the tool explains
    a timeout `launch` never had."""
    from tmodloader_mcp.triggers import HEARTBEAT_MAX_AGE, heartbeat_is_live

    path = tmp_path / "hooks.txt"
    path.write_text(CLIENT)
    os.utime(path, (_MTIME, _MTIME))
    for delta in (0.0, HEARTBEAT_MAX_AGE, HEARTBEAT_MAX_AGE + 0.5):
        now = _MTIME + delta
        assert heartbeat.read(path, now=now).live is heartbeat_is_live(path, now=now)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(CLIENT, id="lf"),
        pytest.param(CLIENT.replace("\n", "\r\n"), id="crlf"),
        pytest.param(CLIENT.replace("\n", "\r"), id="bare-cr"),
    ],
)
def test_line_endings_do_not_change_what_is_read(tmp_path, body):
    path = tmp_path / "hooks.txt"
    path.write_bytes(body.encode("utf-8"))
    hb = heartbeat.read(path)
    assert hb.fields == heartbeat.read(_write(tmp_path, CLIENT, name="lf.txt")).fields
    assert hb.side == "client" and hb.world_ready and hb.armed


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b"\xff\xfe\x00garbage\x80\n", id="invalid-utf8"),
        pytest.param(b"\x00" * 64, id="nuls"),
        pytest.param(
            "savepath: C:\\Users\\Zoë\\ドキュメント 🎮\n".encode(), id="unicode"
        ),
        pytest.param(b"polls: 1\n" * 100_000, id="large-duplicated-keys"),
        pytest.param(b"no colon on any line\n\n   indented: x\n", id="no-fields"),
    ],
)
def test_any_bytes_read_as_a_present_heartbeat_without_raising(tmp_path, raw):
    path = tmp_path / "hooks.txt"
    path.write_bytes(raw)

    hb = heartbeat.read(path)

    assert hb.present is True and hb.live is True
    assert hb.age is not None
    assert hb.side in {"client", "server", "unknown"}
    assert isinstance(heartbeat.diagnose(hb), str)


def test_a_fifo_under_the_heartbeats_name_is_absent_and_does_not_block(tmp_path):
    """Reading a FIFO blocks until a writer comes, which may be never."""
    fifo = tmp_path / "biomancy-hooks.txt"
    os.mkfifo(fifo)
    hb = heartbeat.read(fifo)
    assert hb.present is False
    # POSITIVE CONTROL: a regular file at the same kind of path is read.
    assert heartbeat.read(_write(tmp_path, CLIENT, name="real.txt")).present


@pytest.mark.parametrize(
    "dedserv,side",
    [
        (True, "server"),
        (False, "client"),
        # Only a parsed bool is the mod's statement; anything else is unknown.
        ("True", "unknown"),
        ("False", "unknown"),
        (1, "unknown"),
        (0, "unknown"),
        (None, "unknown"),
    ],
)
def test_side_of_trusts_only_a_parsed_bool(dedserv, side):
    assert heartbeat.side_of({"dedServ": dedserv}) == side
    assert heartbeat.side_of({}) == "unknown"


@pytest.mark.parametrize("value", [True, "True", "true", 1, "1", None, False])
def test_world_ready_and_armed_are_true_only_for_true(value):
    """`"False"` and `1` are truthy; only the parser's `True` counts."""
    hb = heartbeat.Heartbeat(
        side="client",
        present=True,
        live=True,
        age=0.0,
        fields={"world-ready": value, "armed": value},
    )
    assert hb.world_ready is (value is True)
    assert hb.armed is (value is True)


_TOKENED_NAMES = [
    "Big Bird",
    "n43n",
    "43",
    "server",
    "Zoë",
    "ドキュメント",
    "🎮🎮",
    "--a--b--",
    "x" * 200,
    "\ud800",
]


def test_every_tokened_client_is_found_once_and_maps_back_to_its_token(tmp_path):
    """The round trip the `heartbeat` tool depends on: the harness's token rule
    names a file, discovery finds it, and `player_of` recovers that token -
    for names the slug has to fold, empty out, or truncate nothing of."""
    from tmodloader_mcp.triggers import artifacts_for, player_token

    expected = {}
    for name in _TOKENED_NAMES:
        filename = artifacts_for("biomancy", name).heartbeat
        (tmp_path / filename).write_text(CLIENT)
        expected[filename] = player_token(name)
    (tmp_path / "biomancy-hooks.txt").write_text(CLIENT)
    expected["biomancy-hooks.txt"] = None

    found = [p.name for p in heartbeat.client_files(tmp_path, "biomancy")]

    assert found == sorted(expected)
    for filename, token in expected.items():
        assert heartbeat.player_of(filename, "biomancy") == token


@pytest.mark.parametrize(
    "filename",
    [
        "biomancy-hooks-server.txt",
        "biomancy-hooks-port7777-server.txt",
        "biomancy-hooks-N43N-003F.txt",
        "biomancy-hooks-n43n-003f.TXT",
        "Biomancy-hooks.txt",
        "biomancy-hooks-.txt",
        "biomancy-hooks--n43n-003f.txt",
        "biomancy-hooks-003f.txt",
        "biomancy-hooks-n43n-003g.txt",
        "biomancy-hooks-n43n-003f.txt.bak",
        "xbiomancy-hooks.txt",
        "biomancy-hooks.txt.tmp",
        "biomancy-diag.txt",
    ],
)
def test_client_files_rejects_every_name_that_is_not_a_client_heartbeat(
    tmp_path, filename
):
    (tmp_path / filename).write_text(SERVER)
    (tmp_path / "biomancy-hooks-n43n-003f.txt").write_text(CLIENT)
    # POSITIVE CONTROL: the real client beside the decoy is the only find.
    assert [p.name for p in heartbeat.client_files(tmp_path, "biomancy")] == [
        "biomancy-hooks-n43n-003f.txt"
    ]


def test_the_mod_prefix_is_matched_literally_not_as_a_regex(tmp_path):
    (tmp_path / "bioXmancy-hooks.txt").write_text(CLIENT)
    (tmp_path / "bio.mancy-hooks.txt").write_text(CLIENT)
    found = heartbeat.client_files(tmp_path, "bio.mancy")
    assert [p.name for p in found] == ["bio.mancy-hooks.txt"]


@pytest.mark.parametrize("kind", ["missing", "a-file"])
def test_client_files_of_a_save_dir_that_is_not_a_directory_is_empty(tmp_path, kind):
    save_dir = tmp_path / "save"
    if kind == "a-file":
        save_dir.write_text("not a directory")
    assert heartbeat.client_files(save_dir, "biomancy") == []


_DIAGNOSES = {
    "absent": "no heartbeat on disk",
    "unreadable": "present but unreadable",
    "stale": "is stale",
    "loading": "still starting up",
    "unarmed": "not armed",
    "answering": "this side can answer",
}

_READY = {"world-ready": True, "armed": True}


@pytest.mark.parametrize(
    "present,live,age,fields,expected",
    [
        (False, False, None, {}, "absent"),
        (True, False, None, {}, "unreadable"),
        (True, True, 0.0, {}, "unreadable"),
        (True, False, 600.0, {}, "stale"),
        (True, False, 600.0, _READY, "stale"),
        (True, False, None, _READY, "stale"),
        (True, True, 0.0, {"world-ready": False, "armed": True}, "loading"),
        (True, True, 0.0, {"armed": True}, "loading"),
        (True, True, 0.0, {"world-ready": True, "armed": False}, "unarmed"),
        (True, True, 0.0, _READY, "answering"),
    ],
)
def test_diagnose_names_exactly_one_silence_for_every_reading(
    present, live, age, fields, expected
):
    hb = heartbeat.Heartbeat(
        side="client", present=present, live=live, age=age, fields=fields
    )
    line = heartbeat.diagnose(hb)
    matched = [k for k, phrase in _DIAGNOSES.items() if phrase in line]
    assert matched == [expected], line
    if expected == "stale":
        assert ("unknown old" in line) is (age is None)
        if age is not None:
            assert f"({age:.0f}s old)" in line


@pytest.mark.parametrize(
    "make",
    [
        pytest.param(lambda d: d / "missing.txt", id="nothing-there"),
        pytest.param(lambda d: d / "a-file.txt" / "hooks.txt", id="parent-is-a-file"),
        pytest.param(lambda d: d / "nul\x00.txt", id="embedded-nul"),
    ],
)
def test_names_nothing_can_occupy_read_as_absent(tmp_path, make):
    (tmp_path / "a-file.txt").write_text("x")
    hb = heartbeat.read(make(tmp_path))
    assert (hb.present, hb.live, hb.age, hb.fields) == (False, False, None, {})
    assert "no heartbeat on disk" in heartbeat.diagnose(hb)
    # POSITIVE CONTROL: the same directory holds a heartbeat that does read.
    assert heartbeat.read(_write(tmp_path, CLIENT)).present is True


def test_server_file_is_the_one_a_running_server_is_still_writing(tmp_path):
    """Both names MOD_CONTRACT.md gives a dedicated server can be on disk at
    once - a pre-address responder's plain file beside a current server's
    addressed one - and the tool has one `server` slot. The freshest wins,
    whichever name it carries; no name is preferred by spelling."""
    # Nothing there: the plain name, which `read` reports absent.
    assert heartbeat.server_file(tmp_path, "biomancy") == (
        tmp_path / "biomancy-hooks-server.txt"
    )

    plain = _write(tmp_path, SERVER, age=600, name="biomancy-hooks-server.txt")
    addressed = _write(tmp_path, SERVER, name="biomancy-hooks-port7810-server.txt")
    # Neither a client's heartbeat nor another mod's server is a candidate,
    # however fresh.
    _write(tmp_path, SERVER, name="biomancy-hooks-n43n-003f.txt")
    _write(tmp_path, SERVER, name="othermod-hooks-port7810-server.txt")

    found = heartbeat.server_file(tmp_path, "biomancy")
    assert found == addressed
    assert heartbeat.read(found).live is True

    # The other way round: the plain file is the live one.
    stamp = time.time() - 600
    os.utime(addressed, (stamp, stamp))
    os.utime(plain, None)
    assert heartbeat.server_file(tmp_path, "biomancy") == plain
