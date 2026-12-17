"""Finding a log, including one belonging to a run that has already ended.

tModLoader keeps its logs in `tModLoader-Logs/` and ZIPS THE PREVIOUS RUN'S
into `Old/` when a new one starts. That is the detail that matters here, and it
was missed: `logs` is documented as the tool to reach for when a launch fails,
and the normal thing to do after a failed launch is launch again — which rotates
the failed run's log into an archive and starts a fresh empty one. So the tool
answered with the retry's log at exactly the moment its own docstring promised
the failure's.

Measured on the real install rather than assumed: `client.log` opened at
01:10:32, the timestamp of this morning's live run, while the newest archive in
`Old/` was written at 16:18 the previous day — the run before it.
"""

from __future__ import annotations

import zipfile

import pytest

from tmodloader_mcp import logs as logs_mod


@pytest.fixture
def tml_dir(tmp_path):
    """An install whose log directory looks like the real one."""
    directory = tmp_path / "tModLoader-Logs"
    directory.mkdir()

    (directory / "client.log").write_text("current client run\nline two\n")
    (directory / "server.log").write_text("current server run\n")
    (directory / "Launch.log").write_text("launcher said this\n")
    (directory / "environment-client.log").write_text("env client\n")

    old = directory / "Old"
    old.mkdir()
    # Two archives, so "the newest" is a real choice rather than the only one.
    with zipfile.ZipFile(old / "2026-07-29-3.zip", "w") as z:
        z.writestr("client.log", "OLDER run\n")
    with zipfile.ZipFile(old / "2026-07-29-4.zip", "w") as z:
        z.writestr("client.log", "the run that failed\nreason here\n")
        z.writestr("environment-server.log", "env from that run\n")

    # Mtimes decide "newest", and writing order does not guarantee them.
    import os

    os.utime(old / "2026-07-29-3.zip", (1_000, 1_000))
    os.utime(old / "2026-07-29-4.zip", (2_000, 2_000))
    return tmp_path


def test_it_lists_the_logs_that_are_actually_there(tml_dir):
    """`logs` could name two of six. The set is read off disk rather than
    hardcoded, because which logs exist depends on what was run."""
    assert logs_mod.available(tml_dir) == [
        "Launch.log",
        "client.log",
        "environment-client.log",
        "server.log",
    ]


def test_it_reads_a_log_that_is_not_client_or_server(tml_dir):
    """Launch.log and the environment-*.log pair were unreachable, and a launch
    that dies before the game starts writes to those, not to client.log."""
    assert "launcher said this" in logs_mod.read(tml_dir, "Launch.log")


def test_the_previous_run_comes_from_the_newest_archive(tml_dir):
    """THE ONE THE TOOL EXISTS FOR.

    Launch fails, you launch again, and tModLoader zips the failed run's log
    away and starts an empty one. Reading `client.log` then answers about the
    retry — confidently, with a log of the right name that is the wrong run.
    """
    text = logs_mod.read(tml_dir, "client.log", previous=True)

    assert "the run that failed" in text
    assert "OLDER run" not in text, "it took an archive, but not the newest one"


def test_the_current_log_is_still_the_default(tml_dir):
    """Positive control. A reader that always reached for the archive would
    satisfy the test above and never show you the run you are watching."""
    assert "current client run" in logs_mod.read(tml_dir, "client.log")


def test_a_log_absent_from_the_archive_says_so(tml_dir):
    """The newest archive holds whatever that run wrote. A server-only run has
    no client.log in it, and "not in this archive" is a different answer from
    "no such log" — collapsing them would send you looking for the wrong thing.
    """
    with pytest.raises(logs_mod.LogError) as e:
        logs_mod.read(tml_dir, "Launch.log", previous=True)

    assert "archive" in str(e.value).lower()


def test_an_unknown_log_is_refused_with_the_real_list(tml_dir):
    with pytest.raises(logs_mod.LogError) as e:
        logs_mod.read(tml_dir, "nonsense.log")

    assert "client.log" in str(e.value)


def test_a_name_with_a_path_in_it_is_refused(tml_dir):
    """The name is joined to a directory and also looked up inside a zip. A
    traversal must not reach either — and the zip lookup is the one a
    filesystem check alone would miss."""
    for escape in ["../../secrets.log", "Old/2026-07-29-4.zip", "/etc/passwd"]:
        with pytest.raises(logs_mod.LogError):
            logs_mod.read(tml_dir, escape)


def test_no_archives_at_all_is_reported_not_guessed(tmp_path):
    directory = tmp_path / "tModLoader-Logs"
    directory.mkdir()
    (directory / "client.log").write_text("only run\n")

    with pytest.raises(logs_mod.LogError) as e:
        logs_mod.read(tmp_path, "client.log", previous=True)

    assert "no archived" in str(e.value).lower()


# ---- one bad entry in Old/ must not break the listing --------------------


def test_an_archive_that_vanished_mid_listing_is_skipped_not_fatal(tml_dir):
    """tModLoader prunes `Old/` as it rotates, and a dangling link is the
    same shape: the glob names the file and the stat finds nothing. The
    FileNotFoundError took down `log_files` and every `previous` read."""
    old = tml_dir / "tModLoader-Logs" / "Old"
    (old / "2026-07-29-9.zip").symlink_to(old / "pruned.zip")

    found = logs_mod.archives(tml_dir)

    # POSITIVE CONTROL in the same listing: the real archives are all there.
    assert [p.name for p in found] == ["2026-07-29-3.zip", "2026-07-29-4.zip"]
    assert "the run that failed" in logs_mod.read(tml_dir, "client.log", previous=True)


def test_a_directory_is_neither_a_log_nor_an_archive(tml_dir):
    """`available` listed a directory named `x.log` and `read` then said
    there was no such log while naming it as present. A directory named
    `x.zip` was taken as the newest archive and opening it crashed."""
    logdir = tml_dir / "tModLoader-Logs"
    (logdir / "folder.log").mkdir()
    (logdir / "Old" / "folder.zip").mkdir()

    assert "folder.log" not in logs_mod.available(tml_dir)
    assert "client.log" in logs_mod.available(tml_dir)
    assert [p.name for p in logs_mod.archives(tml_dir)] == [
        "2026-07-29-3.zip",
        "2026-07-29-4.zip",
    ]
    assert "the run that failed" in logs_mod.read(tml_dir, "client.log", previous=True)


def _deflated(text: str) -> bytes:
    import io

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("client.log", text)
    return buffer.getvalue()


def _flip_data_byte(raw: bytes) -> bytes:
    """Corrupt the compressed body of the one member, not its headers."""
    body = raw.index(b"client.log") + len(b"client.log") + 5
    return raw[:body] + bytes([raw[body] ^ 0xFF]) + raw[body + 1 :]


@pytest.mark.parametrize(
    "corrupt",
    [
        pytest.param(lambda raw: raw[: len(raw) // 2], id="half-written"),
        pytest.param(lambda raw: b"", id="empty"),
        pytest.param(_flip_data_byte, id="bad-data"),
    ],
)
def test_an_unreadable_newest_archive_is_a_refusal_naming_it(tml_dir, corrupt):
    """tModLoader writes the archive while a new run starts, so `previous`
    can meet one half-written. BadZipFile, zlib.error and EOFError are not
    refusals the server surfaces: the tool crashed with the reason hidden."""
    import os

    old = tml_dir / "tModLoader-Logs" / "Old"
    bad = old / "2026-07-29-5.zip"
    bad.write_bytes(corrupt(_deflated("x" * 4000 + "\nthe newest run\n")))
    os.utime(bad, (3_000, 3_000))

    with pytest.raises(logs_mod.LogError, match="2026-07-29-5.zip"):
        logs_mod.read(tml_dir, "client.log", previous=True)

    # POSITIVE CONTROL: once that archive is whole, it is what is read.
    bad.write_bytes(_deflated("x" * 4000 + "\nthe newest run\n"))
    os.utime(bad, (3_000, 3_000))
    assert "the newest run" in logs_mod.read(tml_dir, "client.log", previous=True)


def test_the_newest_archive_vanishing_before_it_is_opened_is_missing_not_a_crash(
    tml_dir, monkeypatch
):
    """`archives()` skips an entry gone before its stat, but the newest one
    can still go between being chosen and being opened. ZipFile then raised
    FileNotFoundError, which the server does not surface: the same hidden
    crash the listing fix closed, a few lines later."""
    old = tml_dir / "tModLoader-Logs" / "Old"
    listed = logs_mod.archives(tml_dir)
    gone = old / "2026-07-29-9.zip"
    monkeypatch.setattr(logs_mod, "archives", lambda _tml: [*listed, gone])

    with pytest.raises(logs_mod.LogMissing, match="2026-07-29-9.zip"):
        logs_mod.read(tml_dir, "client.log", previous=True)

    # POSITIVE CONTROL: the same listing without the vanished entry reads the
    # newest archive that is there.
    monkeypatch.setattr(logs_mod, "archives", lambda _tml: listed)
    assert "the run that failed" in logs_mod.read(tml_dir, "client.log", previous=True)
