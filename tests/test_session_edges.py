"""Edge inputs to `session.py` that each broke one of its own promises.

Every test here was seen to fail on the code before its fix, for the reason
its docstring names, and carries the positive control that the legitimate
path through the same function still works. The filesystem is real throughout
(`tmp_path`); only the game, the process table and the clock's SLEEP are
stood in for, and the sleep only so a loop that never ends can be told apart
from one that is merely slow without a wall-clock budget.
"""

from __future__ import annotations

import struct
import time
import zlib
from pathlib import Path

import pytest
from fake_popen import handing_back

from tmodloader_mcp import session as session_mod
from tmodloader_mcp.session import Session, SessionError
from tmodloader_mcp.triggers import TriggerError, artifacts_for

SELF = "n43n"


class FakeCfg:
    """The Config fields these paths touch - the same shape as the FakeCfg in
    `test_addressing.py` and `test_session_lifecycle.py`."""

    def __init__(self, root: Path, mod_name: str = "Biomancy"):
        self.root = root
        self.mod_name = mod_name
        self.artifacts = artifacts_for(mod_name)
        self.dotnet = Path("dotnet.exe")
        self.tml_dir = root
        self.taskkill = Path("taskkill.exe")
        self.world_win = r"C:\Worlds\Test.wld"
        self.save_dir = root

    def artifact(self, name: str, *, server: bool) -> Path:
        return self.root / (f"server-{name}" if server else name)


@pytest.fixture
def cfg(tmp_path) -> FakeCfg:
    return FakeCfg(tmp_path)


@pytest.fixture
def sess(cfg) -> Session:
    return Session(cfg=cfg, mode="server_client", port=7810, player=SELF)


def _publish(cfg: FakeCfg, *, server: bool = False) -> None:
    cfg.artifact(cfg.artifacts.commands, server=server).write_text(
        "diag\tnoarg\tstate dump\n"
        "shot\targ\tone region of the frame\n"
        "capture\tnoarg\tsave a screenshot\n"
    )


def _chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data))
    )


def _png() -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(b"\x00\x00"))
        + _chunk(b"IEND", b"")
    )


class Spun(Exception):
    """A loop slept more times than any bounded wait here could need."""


def _sleep_hook(monkeypatch, on_sleep=None, *, limit: int = 200) -> list[float]:
    """Replace `session.time.sleep` with a recorder that runs `on_sleep(n)`
    before the n-th sleep returns, and raises `Spun` past `limit` sleeps.

    The limit is a COUNT, not a clock: a loop whose deadline can never pass
    sleeps without end, and a count tells that apart from a slow host where a
    wall-clock budget cannot. The real sleep is still taken (scaled down), so
    the monotonic deadlines the code reads still advance.
    """
    slept: list[float] = []
    real_sleep = time.sleep

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) > limit:
            raise Spun(f"slept {len(slept)} times, last {seconds!r}")
        if on_sleep is not None:
            on_sleep(len(slept))
        real_sleep(min(seconds, 0.01))

    monkeypatch.setattr(session_mod.time, "sleep", sleep)
    return slept


# ---- a capture stamp holding a non-finite number ---------------------------


@pytest.mark.parametrize("content", ["nan", "inf", "-inf", "1e400", " NaN \n"])
def test_a_non_finite_stamp_costs_no_wait_rather_than_raising(tmp_path, content):
    """`_stamp_wait` promises zero for "everything doubtful - ... one that does
    not parse", and `float()` PARSES `nan` and `inf` (and `1e400`, which it
    rounds to inf). Only the parse sat inside the `try`; `math.floor` came
    after it and raised ValueError on NaN and OverflowError on infinity.

    The stamp is shared between sessions and read on every capture, so one bad
    value wedged every capture from either session until somebody deleted the
    file by hand - the outage `STAMP_WAIT_MAX`'s own comment says a wrong stamp
    must never become. `_lock_deadline` already refused both for this reason.
    """
    stamp = tmp_path / "biomancy-capture.stamp"
    stamp.write_text(content, encoding="utf-8")

    assert session_mod._stamp_wait(stamp, now=1000.0) == 0.0

    # POSITIVE CONTROL: a finite stamp in the current second still waits.
    session_mod._write_stamp(stamp, 1000.25)
    assert session_mod._stamp_wait(stamp, now=1000.25) == pytest.approx(0.75)


def test_a_capture_goes_ahead_over_a_nan_stamp(sess, cfg, monkeypatch):
    """The same defect through the path a caller actually uses: `ask` of a
    capture claims the lock, reads the stamp, and must answer."""
    _publish(cfg)
    stamp = cfg.artifact(cfg.artifacts.capture_stamp, server=False)
    lock = cfg.artifact(cfg.artifacts.capture_lock, server=False)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)
    stamp.write_text("nan", encoding="utf-8")

    def answer(self, result, *, timeout, what, tag=None):
        # The game consuming the trigger it just answered.
        trigger.unlink(missing_ok=True)
        return "PNG: C:\\x.png"

    monkeypatch.setattr(Session, "_await_text", answer)

    reply = sess.ask("capture", timeout=5.0)

    assert reply.text == "PNG: C:\\x.png"
    assert not lock.exists(), "the capture lock outlived the capture"
    # The release rewrote the stamp with a real second, so the next capture's
    # boundary wait works again rather than skipping forever.
    assert float(stamp.read_text(encoding="utf-8")) == pytest.approx(
        time.time(), abs=60
    )


# ---- a reply file that vanishes or will not open mid-wait ------------------


def test_a_reply_that_vanishes_mid_wait_is_waited_for_not_raised(
    sess, tmp_path, monkeypatch
):
    """`_await_text` read the file with no `except OSError`, so a reply that
    was there at `_await_file` and gone a poll later - unlinked by the next
    `ask` to the same player, which clears its result file first - escaped as
    a raw `FileNotFoundError`. That is not a refusal anywhere: the MCP layer
    masks an OSError as a crash, and `wait_until` only catches TriggerError.

    `_await_png` already treats an unreadable read as "still being written";
    this is the same wait. Here the file vanishes at the first poll and is
    rewritten two polls later, and the call returns the rewritten answer.
    """
    reply = tmp_path / "reply.txt"
    reply.write_text("first", encoding="utf-8")

    def game(n: int) -> None:
        if n == 1:
            reply.unlink()
        elif n == 3:
            reply.write_text("OK", encoding="utf-8")

    _sleep_hook(monkeypatch, game)

    assert sess._await_text(reply, timeout=5.0, what="reply") == "OK"


def test_a_reply_that_vanishes_for_good_is_a_trigger_error(sess, tmp_path, monkeypatch):
    """The other branch: it never comes back. The caller gets the module's
    own timeout refusal, which names the file, not an OSError."""
    reply = tmp_path / "reply.txt"
    reply.write_text("first", encoding="utf-8")
    _sleep_hook(monkeypatch, lambda n: reply.unlink(missing_ok=True), limit=10_000)

    with pytest.raises(TriggerError, match="could not be read"):
        sess._await_text(reply, timeout=0.3, what="reply")


def test_a_reply_locked_on_the_first_read_is_waited_out(sess, tmp_path, monkeypatch):
    """DrvFs enforces the writer's Windows share mode, so a read inside the
    write window is EACCES - see `_await_png`. The FIRST read, the one right
    after `_await_file`, had no handler either."""
    reply = tmp_path / "reply.txt"
    reply.write_text("OK", encoding="utf-8")
    real_read_text = Path.read_text
    refusals = iter([True, True])

    def locked(self, *args, **kwargs):
        if Path(self) == reply and next(refusals, False):
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", locked)
    _sleep_hook(monkeypatch)

    assert sess._await_text(reply, timeout=5.0, what="reply") == "OK"


# ---- a short drop box that can never become a PNG --------------------------


def test_bytes_that_cannot_begin_a_png_are_refused_without_waiting(
    sess, tmp_path, monkeypatch
):
    """`_await_png` says bytes that are not a PNG "will never become one, so
    waiting the full timeout on them buys nothing" - and then only refused
    them once there were EIGHT of them. A shorter file that already disagrees
    with the signature (`nope`) was waited on for the whole timeout and then
    described as "an incomplete PNG ... it starts like one", which is false.

    A writer appends, so every partial read of a real PNG is a PREFIX of the
    signature; anything that is not is refused at once.
    """
    drop = tmp_path / "drop.png"
    drop.write_bytes(b"nope")
    slept = _sleep_hook(monkeypatch, limit=10_000)

    with pytest.raises(TriggerError, match="is not a PNG"):
        sess._await_png(drop, timeout=2.0, what="shot PNG")

    assert slept == [], "a non-PNG was waited on before being refused"
    assert drop.read_bytes() == b"nope", "the bytes are kept to be read"


def test_a_short_true_prefix_of_a_png_is_still_waited_on(sess, tmp_path, monkeypatch):
    """POSITIVE CONTROL for the refusal above: three bytes that ARE the start
    of a signature are a writer still working, and the call returns once the
    picture is whole."""
    drop = tmp_path / "drop.png"
    drop.write_bytes(b"\x89PN")
    _sleep_hook(monkeypatch, lambda n: n == 2 and drop.write_bytes(_png()))

    sess._await_png(drop, timeout=5.0, what="shot PNG")

    assert drop.read_bytes() == _png()


# ---- a NaN budget ------------------------------------------------------------

NAN = float("nan")


def test_a_nan_timeout_is_refused_before_a_busy_claim_spins(sess, cfg, monkeypatch):
    """Every bounded wait here ends on `remaining <= 0`, and NaN compares false
    against everything - so `ask(timeout=nan)` against a slot somebody else
    holds slept 0.1s forever, and never even reported the slot busy. NaN
    reaches here from MCP: pydantic accepts `NaN` and `"nan"` for a float.
    """
    _publish(cfg)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)
    trigger.write_text("diag@someone-else", encoding="utf-8")
    _sleep_hook(monkeypatch)

    with pytest.raises(TriggerError, match="NaN"):
        sess.ask("diag", timeout=NAN)

    assert trigger.read_text(encoding="utf-8") == "diag@someone-else"

    # POSITIVE CONTROL: the same call with a number claims and answers.
    trigger.unlink()
    monkeypatch.setattr(Session, "_await_text", lambda self, p, **kw: "ok")
    assert sess.ask("diag", timeout=5.0).text == "ok"


@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.diag(timeout=NAN),
        lambda s: s.shot("full", timeout=NAN),
        lambda s: s.wait_until("polls", ">", "0", timeout=NAN),
        lambda s: s.wait_until("polls", ">", "0", timeout=5.0, poll=NAN),
    ],
    ids=["diag", "shot", "wait_until-timeout", "wait_until-poll"],
)
def test_a_nan_budget_writes_nothing_to_the_trigger(sess, cfg, monkeypatch, call):
    """On a FREE slot a NaN budget did not spin: `max(0.0, nan)` is 0.0, so
    the claim wrote the request and then raised for having no time left -
    leaving a request on the shared trigger that nobody would collect, and
    for `poll` a raw `time.sleep(nan)` ValueError after a whole diag. Refused
    before anything is written now."""
    _publish(cfg)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)
    _sleep_hook(monkeypatch)

    with pytest.raises(TriggerError, match="NaN"):
        call(sess)

    assert not trigger.exists(), "a NaN budget still put a request on the trigger"


def test_a_nan_wait_until_is_refused_but_a_numeric_one_polls(sess, cfg, monkeypatch):
    """POSITIVE CONTROL for the table above, through `wait_until`'s own loop."""
    _publish(cfg)
    dumps = iter(["polls: 1\n", "polls: 2\n"])

    def diag(self, *, server=False, target=None, timeout=60.0):
        text = next(dumps)
        return session_mod.Diag(
            fields=session_mod.parse_diag(text), records=session_mod.diag_sections(text)
        )

    monkeypatch.setattr(Session, "diag", diag)
    _sleep_hook(monkeypatch)

    got = sess.wait_until("polls", ">", "1", timeout=5.0, poll=0.01)
    assert got.matched and got.polls == 2 and got.last == 2


def test_a_nan_settle_is_refused_before_stop_spins_on_a_survivor(cfg, monkeypatch):
    """`stop`'s settle loop ends on the same `remaining <= 0`, and `settle` is
    a tool argument. With a process that would not die it polled forever."""
    session = Session(cfg=cfg, mode="server_client", port=7810, player=SELF)
    session.started = {4808}
    kills: list[list[str]] = []
    monkeypatch.setattr(session_mod, "_pid_table", lambda c: {4808: ""})
    monkeypatch.setattr(
        session_mod.subprocess, "run", lambda cmd, **kw: kills.append(cmd)
    )
    _sleep_hook(monkeypatch)

    with pytest.raises(SessionError, match="NaN"):
        session_mod.stop(cfg, session, settle=NAN)

    assert kills == [], "a NaN settle still issued a kill"
    assert session.started == {4808}, "the session gave up a pid it never stopped"

    # POSITIVE CONTROL: a numeric settle runs the stop and reports the survivor.
    with pytest.raises(SessionError, match="still"):
        session_mod.stop(cfg, session, settle=0.05)
    assert len(kills) == 1


def test_a_nan_launch_or_join_timeout_spawns_nothing(cfg, monkeypatch):
    """`launch` and `join` with a NaN timeout started real game processes,
    then skipped the readiness loop (`monotonic() < nan` is false) and killed
    them again with a "within nans" timeout - a spawn and a teardown for an
    argument that could never have worked."""
    spawned: list[list[str]] = []
    monkeypatch.setattr(
        session_mod.subprocess,
        "Popen",
        handing_back(lambda cmd, **kw: spawned.append(cmd)),
    )
    monkeypatch.setattr(session_mod, "_pid_table", lambda c: {})

    with pytest.raises(SessionError, match="NaN"):
        session_mod.launch(cfg, "server_client", timeout=NAN)
    running = Session(cfg=cfg, mode="server_client", port=7810, player=SELF)
    with pytest.raises(SessionError, match="NaN"):
        session_mod.join(cfg, running, "Other", timeout=NAN)

    assert spawned == []

    # POSITIVE CONTROL: a numeric timeout reaches the spawn.
    monkeypatch.setattr(session_mod, "_wait_ready", lambda *a, **kw: None)
    launched = session_mod.launch(cfg, "server_client", timeout=5.0)
    assert launched.player == SELF
    assert len(spawned) == 2


# ---- a character name UTF-8 cannot carry ----------------------------------


@pytest.mark.parametrize("name", ["\ud800", "n43n\udc80", "\udfff tail"])
def test_a_name_utf8_cannot_encode_is_refused_where_it_is_named(name):
    """`_player_problem` promises to catch, once and by name, a character
    name every request would mangle. A lone surrogate - which JSON from an
    MCP client can carry (issue 126) - read back through `parse` unchanged,
    so it passed. Then every request failed on the trigger write with a
    `UnicodeEncodeError` naming a codec rather than the character, or the
    client was started under a name no .plr holds and `launch` waited out its
    whole readiness timeout."""
    assert session_mod._player_problem(name) is not None
    assert "UTF-8" in session_mod._player_problem(name)

    # POSITIVE CONTROL: ordinary non-ASCII names are fine.
    assert session_mod._player_problem("Ñandú 名前") is None
    assert session_mod._player_problem(SELF) is None


def test_launch_refuses_an_unencodable_name_before_touching_anything(cfg, monkeypatch):
    queried: list[object] = []
    spawned: list[list[str]] = []
    monkeypatch.setattr(session_mod, "_pid_table", lambda c: queried.append(c) or {})
    monkeypatch.setattr(
        session_mod.subprocess,
        "Popen",
        handing_back(lambda cmd, **kw: spawned.append(cmd)),
    )
    monkeypatch.setattr(session_mod, "_wait_ready", lambda *a, **kw: None)

    with pytest.raises(SessionError, match="UTF-8"):
        session_mod.launch(cfg, "server_client", player="\ud800", timeout=5.0)

    assert queried == [], "the process table was asked before the name was checked"
    assert spawned == []

    # POSITIVE CONTROL: an ordinary non-ASCII name launches.
    assert session_mod.launch(cfg, "server_client", player="Ñandú", timeout=5.0)
    assert spawned[-1][-1] == "Ñandú"
