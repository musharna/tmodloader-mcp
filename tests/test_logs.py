"""The log tail, whose slice quietly did the opposite of what it was asked.

`logs` is the tool a caller reaches for when a launch failed, so it is read at
exactly the moment nobody has spare attention for a wrong answer.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from tmodloader_mcp import logs
from tmodloader_mcp import server as server_mod


class FakeCfg:
    """Only the field `logs` touches."""

    def __init__(self, root: Path):
        self.tml_dir = root


@pytest.fixture
def logs_dir(tmp_path, monkeypatch):
    """A client.log holding twenty numbered lines."""
    directory = tmp_path / "tModLoader-Logs"
    directory.mkdir()
    (directory / "client.log").write_text(
        "\n".join(f"line {n}" for n in range(1, 21)) + "\n"
    )
    monkeypatch.setattr(server_mod, "_cfg", lambda: FakeCfg(tmp_path))
    return directory


def test_a_tail_of_zero_lines_is_no_lines(logs_dir):
    """THE BUG.

    The tail was `text[-lines:]`, and `-0` is not a negative index - it is `0`,
    so `text[-0:]` is the whole list. Ask for no lines and you get every line
    there has ever been.

    It reads as a wrong answer rather than an error, which is the part that
    matters: an agent that asked for a small tail and got a whole log has no
    signal that anything went wrong, just a much larger context than it meant
    to spend.
    """
    assert server_mod.logs(lines=0)["lines"] == []


def test_a_tail_returns_the_end_of_the_log_not_the_start(logs_dir):
    """POSITIVE CONTROL, and the property people actually want.

    Clamping the slice could be got wrong in the other direction just as
    easily - `text[:lines]` is the same length and the wrong end, and a tail
    that shows the first three lines of a launch failure shows the part where
    nothing had gone wrong yet.
    """
    assert server_mod.logs(lines=3)["lines"] == ["line 18", "line 19", "line 20"]


def test_asking_for_more_lines_than_exist_returns_what_there_is(logs_dir):
    assert len(server_mod.logs(lines=500)["lines"]) == 20


def test_a_negative_tail_is_refused_rather_than_silently_inverted(logs_dir):
    """A negative count used to drop lines off the FRONT.

    `text[-(-5):]` is `text[5:]`, so asking for -5 lines returned all but the
    first five - the opposite end, and nearly the whole log. There is no
    sensible reading of a negative tail, so it is refused with the reason
    rather than answered with something.

    ToolError rather than the ValueError underneath it because that is what
    the TOOL raises since mcp 2.1: `_surfaces_refusals` converts at the
    boundary, and the type is the only thing the dispatcher will let the
    reason travel in. The reason is asserted here, not just the refusal -
    "refused with the reason" is the whole claim in the name.
    """
    with pytest.raises(ToolError) as refusal:
        server_mod.logs(lines=-5)

    assert "-5" in str(refusal.value)


def test_the_filter_runs_over_the_whole_log_not_just_the_tail(logs_dir):
    """THE ORDER, which had no test at all and is the whole value of `contains`.

    Filtering and tailing do not commute. Filter first and you get the last N
    MATCHING lines; tail first and you get the matches among the last N, which
    for a launch failure is usually none - the interesting line is near the top
    and the tail is the shutdown noise after it.

    `line 2` falls outside a three-line tail of the twenty-line fixture only
    because the fixture is small; in a real log the gap is thousands of lines.
    An implementation that tailed first would return `["line 20"]` here and read
    as though `line 2` had never been written.
    """
    found = server_mod.logs(contains="line 2", lines=3)["lines"]

    assert found == ["line 2", "line 20"], (
        "the filter did not see the whole log - `line 2` is early enough to "
        "fall outside any tail taken before filtering"
    )


def test_the_filter_is_case_insensitive_as_documented(logs_dir):
    """Positive control for the filter, and the documented behaviour.

    Without it, a `contains` that quietly matched nothing would satisfy any
    assertion about what it excludes.
    """
    assert server_mod.logs(contains="LINE 7")["lines"] == ["line 7"]


def test_a_filter_matching_nothing_returns_nothing_rather_than_everything(logs_dir):
    """The other direction, and the one a falsy check gets wrong.

    `if contains:` skips filtering for an empty string, which is right - asking
    to keep lines containing nothing is asking for the whole log. But a filter
    that matches no lines has to return none of them rather than fall back to
    unfiltered, which is the same shape as the `-0` tail bug above.
    """
    assert server_mod.logs(contains="no such line")["lines"] == []
    assert server_mod.logs(contains="")["lines"] != []


def test_a_missing_log_is_reported_as_missing(tmp_path, monkeypatch):
    """POSITIVE CONTROL for the empty answer above.

    `lines == []` now means two things - no lines asked for, and no log at all
    - so the caller needs `found` to tell them apart. A log that has never been
    written is the normal state of a fresh install, not an error.
    """
    monkeypatch.setattr(server_mod, "_cfg", lambda: FakeCfg(tmp_path))

    result = server_mod.logs()
    assert result["found"] is False
    assert result["lines"] == []


# --- Incremental reads. Offsets, and the rotation that invalidates them. -----


def _logdir(tmp_path):
    d = tmp_path / logs.LOG_DIR
    d.mkdir(parents=True, exist_ok=True)
    return d


def test_reading_from_zero_returns_everything_and_a_resume_point(tmp_path):
    (_logdir(tmp_path) / "client.log").write_text("one\ntwo\n")

    got = logs.read_since(tmp_path, "client.log", offset=0)

    assert got.text == "one\ntwo\n"
    assert got.next_offset == 8
    assert got.restarted is False


def test_reading_again_returns_only_what_was_appended(tmp_path):
    """The whole point: a log that grows all run, read once each time."""
    path = _logdir(tmp_path) / "client.log"
    path.write_text("one\ntwo\n")

    first = logs.read_since(tmp_path, "client.log", offset=0)
    with path.open("a") as handle:
        handle.write("three\n")
    second = logs.read_since(tmp_path, "client.log", offset=first.next_offset)

    assert second.text == "three\n"
    assert second.restarted is False


def test_nothing_new_is_an_empty_string_at_the_same_offset(tmp_path):
    path = _logdir(tmp_path) / "client.log"
    path.write_text("one\n")

    first = logs.read_since(tmp_path, "client.log", offset=0)
    again = logs.read_since(tmp_path, "client.log", offset=first.next_offset)

    assert again.text == ""
    assert again.next_offset == first.next_offset
    assert again.restarted is False


def test_a_rotated_log_is_re_read_from_the_start_and_says_so(tmp_path):
    """THE CASE THAT MATTERS. tModLoader zips the old run and starts fresh.

    An offset from the previous run points past the end of a file that is now
    shorter. Seeking there returns nothing, forever — which reads exactly like a
    quiet game rather than like a log that restarted underneath you.
    """
    path = _logdir(tmp_path) / "client.log"
    path.write_text("a long first run with plenty of output\n")
    first = logs.read_since(tmp_path, "client.log", offset=0)

    # The retry: same name, much shorter.
    path.write_text("new run\n")
    second = logs.read_since(tmp_path, "client.log", offset=first.next_offset)

    assert second.restarted is True
    assert second.text == "new run\n"
    assert second.next_offset == 8


def test_offsets_are_bytes_so_a_resume_point_survives_wide_characters(tmp_path):
    """A character offset is not a seek position. The log holds mod names."""
    path = _logdir(tmp_path) / "client.log"
    path.write_text("piña 🌱\n", encoding="utf-8")

    first = logs.read_since(tmp_path, "client.log", offset=0)
    with path.open("a", encoding="utf-8") as handle:
        handle.write("after\n")
    second = logs.read_since(tmp_path, "client.log", offset=first.next_offset)

    assert first.next_offset == len("piña 🌱\n".encode())
    assert second.text == "after\n", "a character offset would have desynced here"


def test_a_negative_offset_is_refused(tmp_path):
    (_logdir(tmp_path) / "client.log").write_text("one\n")

    with pytest.raises(ValueError, match="not a position"):
        logs.read_since(tmp_path, "client.log", offset=-1)


def test_read_since_refuses_a_path_the_same_way_read_does(tmp_path):
    """Same guard, because a second reader is a second chance to be looser."""
    _logdir(tmp_path)

    with pytest.raises(logs.LogError):
        logs.read_since(tmp_path, "../../etc/passwd", offset=0)

    with pytest.raises(logs.LogError):
        logs.read_since(tmp_path, "notalog.txt", offset=0)


def test_read_since_on_a_missing_log_is_LogMissing_not_LogError(tmp_path):
    """A log that has never been written is the normal state of a fresh install."""
    _logdir(tmp_path)

    with pytest.raises(logs.LogMissing):
        logs.read_since(tmp_path, "client.log", offset=0)


# ---- whole lines only ----------------------------------------------------


def test_an_unterminated_tail_is_withheld_until_its_newline_arrives(tmp_path):
    """THE SPLIT-LINE DEFECT. `read_since` read to EOF mid-write, returned the
    fragment and advanced past it - so a line straddling two polls was split
    across two chunks, where nothing could ever match it whole. A `log_watch`
    for a crash that was ON DISK timed out saying it never happened."""
    log = _logdir(tmp_path) / "client.log"
    log.write_text("whole line\n[ERROR] System.NullRef")

    first = logs.read_since(tmp_path, "client.log", offset=0)
    assert first.text == "whole line\n", "a fragment mid-write was returned"

    # The writer finishes the line; the next poll gets it WHOLE.
    log.write_text("whole line\n[ERROR] System.NullReferenceException\n")
    second = logs.read_since(
        tmp_path, "client.log", offset=first.next_offset, fingerprint=first.fingerprint
    )
    assert second.text == "[ERROR] System.NullReferenceException\n"


def test_the_watcher_finds_a_needle_that_straddles_two_polls(tmp_path):
    """The same defect at the tool that made it dangerous, driven the way a
    poll actually lands: mid-write, then complete."""
    log = _logdir(tmp_path) / "client.log"
    log.write_text("[ERROR] System.NullRef")

    real_sleep = logs.time.sleep

    def finish_the_line(seconds):
        log.write_text("[ERROR] System.NullReferenceException\n")
        real_sleep(0)

    import pytest as _pytest

    monkey = _pytest.MonkeyPatch()
    monkey.setattr(logs.time, "sleep", finish_the_line)
    try:
        got = logs.watch_for(
            tmp_path,
            "client.log",
            contains="NullReferenceException",
            timeout=5.0,
            poll=0.01,
        )
    finally:
        monkey.undo()

    assert got.matched, "a line on disk was reported as never having happened"


def test_a_capped_watch_reads_its_whole_backlog_and_bounds_each_answer(tmp_path):
    """With a byte `limit`, a zero budget still looks at the WHOLE history: a
    read the cap cut short is read on at once, not after `poll`. And every
    answer stays under the cap, resuming after its last line, so chained
    watches return every match exactly once."""
    log = _logdir(tmp_path) / "client.log"
    noise = "".join(f"line {n:04d}\n" for n in range(200))  # 10 bytes a line
    log.write_text(noise + "needle 1\nneedle 2\n")

    # Positive control: uncapped, one read finds both.
    whole = logs.watch_for(tmp_path, "client.log", contains="needle", timeout=0)
    assert (whole.matched, whole.lines, whole.polls) == (
        True,
        ["needle 1", "needle 2"],
        1,
    )

    capped = logs.watch_for(
        tmp_path, "client.log", contains="needle", timeout=0, limit=100
    )
    assert capped.matched, "a capped zero-budget watch stopped short of its backlog"
    assert capped.lines == ["needle 1", "needle 2"]
    assert capped.polls == 21  # 20 full reads of noise, then the needles
    assert capped.next_offset == log.stat().st_size

    hits = [f"hit {n:02d}" for n in range(50)]  # 7 bytes a line with its end
    log.write_text("".join(f"{h}\n" for h in hits))
    seen: list[str] = []
    offset = 0
    while offset < log.stat().st_size:
        got = logs.watch_for(
            tmp_path, "client.log", contains="hit", offset=offset, timeout=0, limit=100
        )
        assert got.matched
        assert sum(len(line) + 1 for line in got.lines) <= 100
        seen += got.lines
        offset = got.next_offset
    assert seen == hits


# ---- the fingerprint -----------------------------------------------------


def test_a_rotation_the_size_check_cannot_see_is_still_a_restart(tmp_path):
    """A new run that OUTGROWS the old offset before the next poll. Size-only
    detection read the new file mid-stream with `restarted=False`, silently
    skipping the head of the new run - which holds exactly the "did the mod
    load" lines a watcher usually wants."""
    log = _logdir(tmp_path) / "client.log"
    log.write_text("old run, line one\n")
    first = logs.read_since(tmp_path, "client.log", offset=0)

    log.write_text("NEW run header\n" + ("filler line\n" * 50))
    second = logs.read_since(
        tmp_path, "client.log", offset=first.next_offset, fingerprint=first.fingerprint
    )

    assert second.restarted, "a rotated-and-longer log read as a continuation"
    assert second.text.startswith("NEW run header\n"), "the new run's head was skipped"


def test_ordinary_growth_is_not_mistaken_for_a_rotation(tmp_path):
    """POSITIVE CONTROL, and the reason the fingerprint records how many bytes
    it covered: the head of a young log is still growing, and re-hashing a
    LONGER head would call every early append a rotation."""
    log = _logdir(tmp_path) / "client.log"
    log.write_text("tiny\n")
    first = logs.read_since(tmp_path, "client.log", offset=0)

    with log.open("a") as handle:
        handle.write("more\n" * 2000)

    second = logs.read_since(
        tmp_path, "client.log", offset=first.next_offset, fingerprint=first.fingerprint
    )

    assert not second.restarted
    assert second.text.startswith("more\n")


# ---- the byte cap ----------------------------------------------------------


def test_the_limit_cuts_at_a_line_and_the_resume_point_drops_nothing(tmp_path):
    log = _logdir(tmp_path) / "client.log"
    log.write_text("".join(f"line {n:04d}\n" for n in range(200)))

    first = logs.read_since(tmp_path, "client.log", offset=0, limit=100)
    assert first.truncated
    assert first.text.endswith("\n"), "the cap split a line"

    rest = logs.read_since(tmp_path, "client.log", offset=first.next_offset, limit=None)
    assert (first.text + rest.text) == log.read_text(), "the cap dropped bytes"
    assert not rest.truncated


def test_one_line_longer_than_the_limit_still_makes_progress(tmp_path):
    """The stated exception: withholding an over-long line until its newline
    fits would mean NO call ever passes it - a livelock over one line."""
    log = _logdir(tmp_path) / "client.log"
    log.write_text("x" * 500 + "\nafter\n")

    first = logs.read_since(tmp_path, "client.log", offset=0, limit=100)

    assert first.text == "x" * 100, "an uncappable line stalled the read"
    assert first.next_offset == 100


# ---- a fingerprint that is not one this module wrote ---------------------


@pytest.mark.parametrize(
    "mangled",
    [
        # Covers more than any fingerprint `_fingerprint` can produce. Re-hashing
        # "that many bytes" asked the file object for an allocation that size:
        # OverflowError past ssize_t, MemoryError below it, and neither is a
        # refusal the server surfaces - the tool crashed on a client's string.
        f"{10**20}:0123456789ab",
        f"{2**62}:0123456789ab",
        f"{logs._FINGERPRINT_BYTES + 1}:0123456789ab",
        # A head length this module could have written, with a digest it could
        # not: no information, and no information must not invent a rotation.
        "50:not-a-hash!!",
        "50:0123456789",
        "50:0123456789ABCDEF",
        "50:",
        ":0123456789ab",
        "-5:0123456789ab",
        "0:0123456789ab",
        "nonsense",
        "",
    ],
)
def test_a_fingerprint_this_module_never_wrote_is_no_information(tmp_path, mangled):
    log = _logdir(tmp_path) / "client.log"
    log.write_text("x" * 99 + "\n" + "tail line\n")
    first = logs.read_since(tmp_path, "client.log", offset=0)

    got = logs.read_since(tmp_path, "client.log", offset=100, fingerprint=mangled)

    assert not got.restarted, f"{mangled!r} invented a rotation"
    assert got.text == "tail line\n"
    assert got.next_offset == first.next_offset

    # POSITIVE CONTROL: a real fingerprint from a DIFFERENT file is still a
    # rotation, so the check above is not passing by ignoring fingerprints.
    log.write_text("y" * 99 + "\n" + "tail line\n")
    assert logs.read_since(
        tmp_path, "client.log", offset=100, fingerprint=first.fingerprint
    ).restarted


def test_a_fingerprint_longer_than_the_file_now_is_a_rotation(tmp_path):
    """The file cannot hold the head it used to have, so it is not that file."""
    log = _logdir(tmp_path) / "client.log"
    log.write_text("a long first run line\n" * 10)
    first = logs.read_since(tmp_path, "client.log", offset=0)

    log.write_text("new\n")
    got = logs.read_since(
        tmp_path, "client.log", offset=0, fingerprint=first.fingerprint
    )

    assert got.restarted
    assert got.text == "new\n"


def test_a_limit_that_reads_nothing_is_refused(tmp_path):
    (_logdir(tmp_path) / "client.log").write_text("one\n")

    for limit in (0, -1):
        with pytest.raises(ValueError, match="reads nothing"):
            logs.read_since(tmp_path, "client.log", offset=0, limit=limit)

    assert logs.read_since(tmp_path, "client.log", offset=0, limit=1).truncated


# ---- a log that vanishes between the check and the open ------------------


def _vanishes_after_the_check(monkeypatch, name):
    """`is_file` says yes, the open finds nothing: tModLoader deleted the log
    between the two while rotating it into `Old/`."""
    real = Path.is_file
    monkeypatch.setattr(
        Path, "is_file", lambda self: True if self.name == name else real(self)
    )


def test_a_log_rotated_away_mid_read_is_missing_not_a_crash(tmp_path, monkeypatch):
    """FileNotFoundError is not a refusal the server surfaces, so the race
    crashed the tool where the absence is documented to be reported."""
    logdir = _logdir(tmp_path)
    (logdir / "server.log").write_text("still here\n")
    _vanishes_after_the_check(monkeypatch, "client.log")

    with pytest.raises(logs.LogMissing):
        logs.read(tmp_path, "client.log")
    with pytest.raises(logs.LogMissing):
        logs.read_since(tmp_path, "client.log", offset=0)

    # POSITIVE CONTROL: a log that is there is still read, by both.
    assert logs.read(tmp_path, "server.log") == "still here\n"
    assert logs.read_since(tmp_path, "server.log", offset=0).text == "still here\n"


# ---- what a line is ------------------------------------------------------


@pytest.mark.parametrize(
    "inside",
    [" ", " ", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85"],
)
def test_a_line_is_ended_by_a_newline_not_by_any_unicode_separator(inside):
    """`str.splitlines` also breaks on these, so one logged record holding
    one came back as two lines: the filter kept the half with the needle and
    dropped the rest of the record, and `lines=1` returned only its tail."""
    text = f"first\nError: {inside}detail of the error\nlast\n"

    assert tail(text, contains="error") == [f"Error: {inside}detail of the error"]
    assert tail(text, lines=2) == [f"Error: {inside}detail of the error", "last"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a\r\nb\r\n", ["a", "b"]),
        ("a\rb\r", ["a", "b"]),
        ("a\n\nb", ["a", "", "b"]),
        ("\n", [""]),
        ("", []),
        ("no newline at all", ["no newline at all"]),
    ],
)
def test_ordinary_line_endings_still_split(text, expected):
    """POSITIVE CONTROL for the test above: CRLF, CR and LF are line ends,
    exactly as before, so the narrowing touched only the exotic separators."""
    assert tail(text, lines=100) == expected


@pytest.mark.parametrize(
    ("line", "needle"),
    [
        ("ΟΔΟΣ ΚΛΕΙΣΤΗ", "οδοσ"),  # final sigma: lower() gives ς, not σ
        ("STRASSE gesperrt", "straße"),  # ß folds to ss
        ("Mod Loaded", "mod loaded"),  # the ASCII case, as before
    ],
)
def test_the_filter_is_case_insensitive_for_every_script(line, needle):
    """`lower()` is not caseless matching: it maps final sigma and ß to
    letters a differently-cased needle does not contain."""
    assert tail(f"noise\n{line}\n", contains=needle) == [line]
    assert tail("noise\n", contains=needle) == []


def tail(text, **kwargs):
    return logs.tail(text, **kwargs)
