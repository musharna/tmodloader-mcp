"""The invariants `logs` promises, checked over generated tables of inputs.

hypothesis is not a dev dependency here, so the cases are drawn from a seeded
`random.Random`: every run checks the same few hundred inputs, a failure names
its seed, and the seed reproduces it. Each alphabet is chosen for the edges the
module has already been wrong about - CR, CRLF, U+2028, form feed, final sigma,
multi-byte UTF-8 - rather than for realism.

Real files throughout, as in the other log tests: the thing under test is a
read of a file another process appends to, and only a real file can disagree
with the code about where a byte offset lands.
"""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from tmodloader_mcp import logs

#: Line content. Includes the separators `str.splitlines` breaks on and a log
#: line does not, case pairs `lower()` gets wrong, and multi-byte characters.
_INSIDE = list("abcAB Σσςß") + ["SS", " ", "\x0c", "\x85", "é", "語", "😀"]
_ENDINGS = ["\n", "\r\n", "\r"]
_NEEDLES = [None, "", "a", "B", "σ", "ss", "語", "zzz-not-there"]

_SEEDS = range(150)


def _text(rng: random.Random) -> str:
    out = []
    for _ in range(rng.randint(0, 12)):
        out.append("".join(rng.choice(_INSIDE) for _ in range(rng.randint(0, 8))))
        out.append(rng.choice(_ENDINGS))
    if rng.random() < 0.3 and out:
        out.pop()  # sometimes no line end after the last line
    return "".join(out)


def _logical_lines(text: str) -> list[str]:
    """An independent statement of "a line": what remains between LF, CRLF and
    CR once those are normalised to LF, minus the empty piece after a final
    line end. Written with str methods, not the module's regex."""
    flat = text.replace("\r\n", "\n").replace("\r", "\n")
    if not flat:
        return []
    pieces = flat.split("\n")
    return pieces[:-1] if flat.endswith("\n") else pieces


@pytest.mark.parametrize("seed", _SEEDS)
def test_tail_is_the_last_n_matching_lines_and_nothing_else(seed):
    rng = random.Random(seed)
    text = _text(rng)
    needle = rng.choice(_NEEDLES)
    every = _logical_lines(text)
    matching = [
        line for line in every if not needle or needle.casefold() in line.casefold()
    ]

    for lines in (0, 1, 2, rng.randint(0, 20), len(every), len(every) + 5):
        got = logs.tail(text, contains=needle, lines=lines)

        assert len(got) <= lines, (seed, lines)
        assert got == (matching[-lines:] if lines else []), (seed, lines, needle)
        for line in got:
            assert "\n" not in line and "\r" not in line, (seed, line)

    # A larger tail only ever extends the smaller one at the FRONT.
    for k in range(len(matching)):
        small = logs.tail(text, contains=needle, lines=k)
        large = logs.tail(text, contains=needle, lines=k + 1)
        assert large[len(large) - len(small) :] == small, (seed, k)


@pytest.mark.parametrize("lines", [-1, -2, -(10**9)])
def test_every_negative_tail_is_refused(lines):
    with pytest.raises(ValueError, match="lines="):
        logs.tail("a\n", lines=lines)
    assert logs.tail("a\n", lines=1) == ["a"]


# ---- read_since: resuming drops nothing and repeats nothing ---------------


def _setup(tmp_path: Path) -> Path:
    log = tmp_path / logs.LOG_DIR / "client.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_bytes(b"")
    return log


def _whole_lines_end(written: bytes, start: int) -> int:
    """Where an uncapped read from `start` must stop: just past the last
    newline after `start`, or at `start` if none has arrived. (`start` can
    sit past the last newline: a capped read of one over-long line advances
    mid-line, the documented exception.)"""
    last = written.rfind(b"\n", start)
    return last + 1 if last >= 0 else start


@pytest.mark.parametrize("seed", range(60))
def test_resumed_reads_tile_the_file_up_to_its_last_newline(tmp_path, seed):
    """Appends arrive in arbitrary pieces, including half a line and half a
    multi-byte character; every read uses an arbitrary byte cap. However it
    is sliced, the chunks handed back are the file's bytes in order, each
    exactly once, and the resume point never passes the last whole line
    unless one line is longer than the cap."""
    rng = random.Random(seed)
    log = _setup(tmp_path)
    written = b""
    offset = 0
    fingerprint = None

    for _ in range(rng.randint(1, 25)):
        if rng.random() < 0.6:
            piece = _text(rng).encode("utf-8")
            cut = rng.randint(0, len(piece))
            with log.open("ab") as handle:
                handle.write(piece[:cut])
            written += piece[:cut]

        limit = rng.choice([None, 1, 3, 7, 64, 4096])
        got = logs.read_since(
            tmp_path, "client.log", offset=offset, fingerprint=fingerprint, limit=limit
        )

        assert not got.restarted, f"seed {seed}: growth read as a rotation"
        assert got.next_offset >= offset
        span = written[offset : got.next_offset]
        assert got.text == span.decode("utf-8", errors="replace"), seed
        if limit is not None:
            assert len(span) <= limit, seed
        if not got.truncated:
            # Uncapped: up to the last newline on disk, and not a byte past it.
            assert got.next_offset == _whole_lines_end(written, offset), seed
        elif b"\n" in span:
            assert span.endswith(b"\n"), f"seed {seed}: a capped read split a line"

        offset, fingerprint = got.next_offset, got.fingerprint

    # Drain, and the whole-line prefix of everything written came back once.
    while True:
        got = logs.read_since(
            tmp_path, "client.log", offset=offset, fingerprint=fingerprint
        )
        if got.next_offset == offset:
            break
        offset, fingerprint = got.next_offset, got.fingerprint
    assert offset == _whole_lines_end(written, offset), seed
    assert written.rfind(b"\n") < offset, f"seed {seed}: a whole line never came back"


@pytest.mark.parametrize("seed", range(40))
def test_a_new_file_with_a_different_head_is_always_a_restart(tmp_path, seed):
    """Whatever the new run's length relative to the old offset - shorter,
    equal or longer - a different head under the same name is a rotation,
    and the read starts from its first byte."""
    rng = random.Random(seed)
    log = _setup(tmp_path)
    old = ("O" + _text(rng)).encode("utf-8") + b"\n"
    log.write_bytes(old)
    first = logs.read_since(tmp_path, "client.log", offset=0)

    new = ("N" + _text(rng)).encode("utf-8") + b"\n"
    new += b"padding\n" * rng.choice([0, 1, 50, 2000])
    log.write_bytes(new)
    got = logs.read_since(
        tmp_path, "client.log", offset=first.next_offset, fingerprint=first.fingerprint
    )

    assert got.restarted, seed
    assert got.text.startswith("N"), f"seed {seed}: the new run's head was skipped"

    # POSITIVE CONTROL: the same file, merely grown, is not.
    with log.open("ab") as handle:
        handle.write(b"more\n")
    again = logs.read_since(
        tmp_path, "client.log", offset=got.next_offset, fingerprint=got.fingerprint
    )
    assert not again.restarted, seed
    assert again.text == "more\n", seed


@pytest.mark.parametrize("seed", range(40))
def test_a_watch_reports_only_matching_lines_and_resumes_like_a_read(tmp_path, seed):
    rng = random.Random(seed)
    log = _setup(tmp_path)
    log.write_bytes(_text(rng).encode("utf-8"))
    needle = rng.choice([n for n in _NEEDLES if n])

    got = logs.watch_for(tmp_path, "client.log", contains=needle, timeout=0)
    read = logs.read_since(tmp_path, "client.log", offset=0)

    assert got.polls == 1, seed
    if got.matched:
        # Resumes just past the last line it REPORTED: everything before that
        # was reported or did not match, and nothing after it matches.
        head = log.read_bytes()[: got.next_offset].decode("utf-8", errors="replace")
        assert logs.tail(head, contains=needle, lines=len(head) + 1) == got.lines
        assert needle.casefold() in logs._split_lines(head)[-1].casefold(), seed
        rest = logs.read_since(tmp_path, "client.log", offset=got.next_offset)
        assert logs.tail(rest.text, contains=needle, lines=len(rest.text) + 1) == []
        assert rest.next_offset == read.next_offset, seed
    else:
        assert got.next_offset == read.next_offset, seed
    assert got.fingerprint == read.fingerprint, seed
    assert got.lines == logs.tail(
        read.text, contains=needle, lines=len(read.text) + 1
    ), seed
    assert got.matched == bool(got.lines), seed
