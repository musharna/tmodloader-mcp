"""Numerics audit: float precision, rounding, integer range, non-finite values
and the arithmetic of every budget, offset, count and boundary in the package.

TEST-ONLY. No source module is edited here; every defect this audit found is
pinned by a test marked `xfail(strict=True)` whose reason names the bug, so the
day a fix lands the xfail turns into an XPASS and fails the run until the
marker is removed. The passing tests pin exact boundary arithmetic that no
other test file asserts value-for-value.

THE NON-FINITE FLOAT IS REACHABLE FROM A CLIENT. Every tool's arguments are
validated by pydantic, whose `float` accepts `"NaN"`, `"Infinity"` and the bare
JSON literals `NaN`/`Infinity`. `test_a_client_can_hand_every_budget_a_nan`
drives the real argument models to show it, so the NaN-budget tests below are
about inputs the MCP boundary lets through, not about values only a unit test
can construct.

Each test carries its own positive control: the same function, in the same
test, doing the legitimate thing and producing the exact value it should.
"""

from __future__ import annotations

import json
import math
import os
import pathlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tmodloader_mcp import api as api_mod
from tmodloader_mcp import config as config_mod
from tmodloader_mcp import heartbeat as heartbeat_mod
from tmodloader_mcp import logs as logs_mod
from tmodloader_mcp import saves as saves_mod
from tmodloader_mcp import server as server_mod
from tmodloader_mcp import session as session_mod
from tmodloader_mcp import triggers as triggers_mod

NAN = float("nan")
INF = float("inf")


# ---- shared fixtures --------------------------------------------------------


class _Runaway(Exception):
    """Raised by the fake clock when a loop sleeps far past any finite budget.

    Deliberately NOT a ValueError or RuntimeError, so no `except` in the code
    under test can swallow it, and a test that sees it fails on exactly the
    stated reason: the loop did not end.
    """


class _FakeClock:
    """Stands in for the `time` module of the code under test.

    Time moves only when the code sleeps, so a budget's arithmetic is observed
    exactly - no wall clock, no host speed in the result. `sleep` refuses what
    the real one refuses (negative, NaN), so a fake cannot accept a call the
    real `time.sleep` would reject.
    """

    #: Far past any budget a test here hands over. Reaching it means the loop
    #: is not consulting its deadline.
    MAX_SLEEPS = 10_000

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return 1_700_000_000.0 + self.now

    def sleep(self, seconds: float) -> None:
        if math.isnan(seconds) or seconds < 0:
            raise ValueError(f"the real time.sleep refuses {seconds!r}")
        self.sleeps.append(seconds)
        if len(self.sleeps) > self.MAX_SLEEPS:
            raise _Runaway(
                f"{len(self.sleeps)} sleeps, {self.now:.0f}s of fake time: the "
                "loop never consulted a deadline it could reach"
            )
        self.now += seconds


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
        world_win=r"C:\Worlds\TestWorld.wld",
        taskkill=Path("/taskkill"),
        tasklist=Path("/tasklist"),
        powershell=Path("/powershell"),
    )


def _log(tmp_path: Path, body: bytes, name: str = "client.log") -> Path:
    folder = tmp_path / logs_mod.LOG_DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(body)
    return path


# ---- the MCP boundary lets non-finite budgets through -----------------------


@pytest.mark.parametrize(
    ("tool", "arguments", "field"),
    [
        (
            "log_watch",
            {"name": "client.log", "contains": "x", "timeout": "NaN"},
            "timeout",
        ),
        ("stop", {"settle": "NaN"}, "settle"),
        (
            "wait_until",
            {"field": "armed", "op": "changed", "timeout": "NaN"},
            "timeout",
        ),
        ("trigger", {"command": "diag", "timeout": "NaN"}, "timeout"),
    ],
)
def test_a_client_can_hand_every_budget_a_nan(tool, arguments, field):
    """REAL EXECUTION of the argument validation each tool call goes through.

    The tests below that feed a NaN budget would be about an unreachable input
    if the SDK refused it. It does not: this asks the registered tool's own
    argument model, the object the dispatcher validates with, and a NaN comes
    out the other side. The bare JSON literal is accepted too.

    Positive control: the same model still refuses a value that is not a
    number at all, so "accepts NaN" is not "accepts anything".
    """
    model = server_mod.mcp._tool_manager.get_tool(tool).fn_metadata.arg_model

    accepted = model.model_validate(arguments)
    assert math.isnan(getattr(accepted, field))

    others = json.dumps({k: v for k, v in arguments.items() if k != field})[1:-1]
    literal = "{" + ", ".join(filter(None, [others, f'"{field}": NaN'])) + "}"
    assert math.isnan(getattr(model.model_validate_json(literal), field))

    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        model.model_validate({**arguments, field: "soon"})


# ---- the capture stamp ------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "session._stamp_wait parses the stamp inside its try but floors it "
        "outside: a 'nan'/'inf' stamp raises ValueError/OverflowError instead "
        "of the documented 0.0, and every later capture fails the same way"
    ),
)
@pytest.mark.parametrize("text", ["nan", "inf", "-inf", "1e400", "NaN"])
def test_a_non_finite_capture_stamp_waits_zero_like_any_unparsable_one(tmp_path, text):
    """`_stamp_wait`: "ZERO IS THE DEFAULT ANSWER for everything doubtful - no
    stamp, an unreadable one, one that does not parse". `float()` parses
    `nan` and `inf` happily, so they get past the `try`, and `math.floor` -
    one line below it, outside the `except` - raises on both. `_lock_deadline`
    beside it already refuses non-finite values with `math.isfinite`; this
    reader of the same shared directory does not.

    What the caller sees: `shot` raises `cannot convert float NaN to integer`
    (or, for infinity, an OverflowError that `_surfaces_refusals` does not
    convert, so the model reads only "Error executing tool shot"). The stamp
    is rewritten only by a capture that reached the trigger, which this one
    never does, so EVERY capture from either session fails until somebody
    deletes the file by hand.
    """
    stamp = tmp_path / "yours-capture.stamp"

    # POSITIVE CONTROL: a real stamp yields the exact wait to its next second.
    session_mod._write_stamp(stamp, 1000.25)
    assert session_mod._stamp_wait(stamp, now=1000.5) == 0.5

    stamp.write_text(text, encoding="utf-8")
    assert session_mod._stamp_wait(stamp, now=1000.5) == 0.0


# ---- log fingerprints -------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "logs._same_log passes the fingerprint's covered count straight to "
        "handle.read(); a count past sys.maxsize raises OverflowError out of "
        "log_since/log_watch instead of being read as no information"
    ),
)
@pytest.mark.parametrize(
    "covered", [str(sys.maxsize + 1), "9" * 30], ids=["maxsize+1", "30-digits"]
)
def test_a_fingerprint_claiming_an_impossible_length_is_no_information(
    tmp_path, covered
):
    """`_same_log`: "Anything unreadable about the recorded fingerprint - an
    old caller's absent one, a hand-mangled value - is NO INFORMATION". The
    fingerprint is a string the MCP client hands back, and `int()` accepts any
    length of digits, but `read()` takes an index-sized integer: past
    `sys.maxsize` it raises `OverflowError: cannot fit 'int' into an
    index-sized integer`.

    What the caller sees: `log_since` and `log_watch` fail with an
    OverflowError, which is neither a RuntimeError nor a ValueError, so
    `_surfaces_refusals` lets the SDK mask it as "Error executing tool" with no
    reason. (Below `sys.maxsize`, a count like 10**12 instead asks the buffered
    reader to allocate that many bytes up front.)
    """
    _log(tmp_path, b"line1\nline2\n")

    # POSITIVE CONTROL: the genuine fingerprint of this file resumes at the
    # offset, exactly - no restart, only the second line.
    first = logs_mod.read_since(tmp_path, "client.log", offset=0)
    assert first.fingerprint.startswith("12:")
    resumed = logs_mod.read_since(
        tmp_path, "client.log", offset=6, fingerprint=first.fingerprint
    )
    assert (resumed.text, resumed.restarted, resumed.next_offset) == (
        "line2\n",
        False,
        12,
    )

    mangled = logs_mod.read_since(
        tmp_path, "client.log", offset=6, fingerprint=f"{covered}:{'0' * 12}"
    )
    # Either reading is defensible for a value no writer produced; raising is
    # not. Whichever it picks, the text must match the restart flag it reports.
    expected = "line1\nline2\n" if mangled.restarted else "line2\n"
    assert mangled.text == expected


# ---- budgets that are NaN ---------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "logs.watch_for never ends on timeout=NaN: `left <= 0` is False for NaN "
        "and min(poll, NaN) is poll, so it sleeps forever"
    ),
)
def test_a_nan_watch_budget_still_ends(tmp_path, monkeypatch):
    """`watch_for` promises "ONE BUDGET ACROSS EVERY POLL". With `timeout=NaN`
    the deadline is NaN, `left <= 0` is False on every pass, and
    `min(poll, NaN)` returns `poll` - so the loop sleeps a second and reads
    again, forever. `log_watch` holds the server-wide lock while it does, so
    every other tool call queues behind it until the process is killed.

    The fake clock makes "forever" observable: it raises after 10,000 sleeps.

    Positive control first, with the exact arithmetic: a 5s budget at a 1s poll
    reads at t=0,1,2,3,4,5 - six polls, five sleeps, 5.0s elapsed.
    """
    _log(tmp_path, b"nothing to see\n")
    clock = _FakeClock()
    monkeypatch.setattr(logs_mod, "time", clock)

    bounded = logs_mod.watch_for(
        tmp_path, "client.log", contains="never", timeout=5.0, poll=1.0
    )
    assert (bounded.matched, bounded.polls, bounded.elapsed) == (False, 6, 5.0)
    assert clock.sleeps == [1.0] * 5

    clock.sleeps.clear()
    try:
        got = logs_mod.watch_for(
            tmp_path, "client.log", contains="never", timeout=NAN, poll=1.0
        )
    except ValueError as refused:
        assert "timeout" in str(refused)
    else:
        assert got.matched is False


@pytest.mark.xfail(
    strict=True,
    reason=(
        "session.stop never ends on settle=NaN while a killed pid survives: "
        "`remaining <= 0` is False for NaN, so it polls the process table forever"
    ),
)
def test_a_nan_settle_still_ends_the_stop(tmp_path, monkeypatch):
    """`stop`: "The poll never outlasts what is left of the settle, so the loop
    cannot overshoot its own bound". With `settle=NaN` there is no bound:
    `remaining` is NaN, `remaining <= 0` is False, `min(SETTLE_POLL, NaN)` is
    SETTLE_POLL, and a pid that taskkill could not end keeps the loop polling
    PowerShell every half second for as long as the process lives.

    Positive control first: a 2.0s settle against the same unkillable pid
    sleeps exactly four half-seconds and raises the survivor error naming it.
    """
    cfg = _cfg(tmp_path)
    clock = _FakeClock()
    monkeypatch.setattr(session_mod, "time", clock)
    monkeypatch.setattr(session_mod, "_pid_table", lambda _cfg: {4808: ""})
    monkeypatch.setattr(
        session_mod.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 1, b"", b"access denied"),
    )

    def session():
        held = session_mod.Session(
            cfg=cfg, mode="server_client", port=7810, player="n43n"
        )
        held.started = {4808}
        return held

    with pytest.raises(session_mod.SessionError, match=r"\[4808\] is still running 2s"):
        session_mod.stop(cfg, session(), settle=2.0)
    assert clock.sleeps == [session_mod.SETTLE_POLL] * 4

    clock.sleeps.clear()
    with pytest.raises((session_mod.SessionError, ValueError)):
        session_mod.stop(cfg, session(), settle=NAN)


# ---- api_search counts ------------------------------------------------------


def _members(count: int) -> list[api_mod.Member]:
    return [
        api_mod.Member(path=f"Terraria.Main.rain{i}", kind="field", type="System.Int32")
        for i in range(count)
    ]


@pytest.mark.xfail(
    strict=True,
    reason=(
        "api.search slices scored[:limit], so limit=-1 returns every match but "
        "the last instead of refusing or returning none"
    ),
)
@pytest.mark.parametrize("limit", [-1, -3])
def test_a_negative_search_limit_returns_nothing_rather_than_most(limit):
    """`api.search(..., limit=-1)` returns `scored[:-1]`: every match except
    the worst one. The MCP argument model accepts any int, so a client asking
    for "-1" (a common "no limit" spelling) gets an answer that silently drops
    members from the bottom, and `api_search` reports `truncated=False` because
    `len(found) != -1`. `logs.tail` refuses a negative count for exactly this
    reason ("a negative count is refused rather than guessed at").

    Positive control: a positive limit returns exactly that many, best first.
    """
    members = _members(5)
    assert [m.path for m in api_mod.search(members, "rain", limit=2)] == [
        "Terraria.Main.rain0",
        "Terraria.Main.rain1",
    ]

    try:
        got = api_mod.search(members, "rain", limit=limit)
    except ValueError as refused:
        assert "limit" in str(refused)
    else:
        assert got == []


@pytest.mark.xfail(
    strict=True,
    reason=(
        "server.api_search sets truncated=len(found)==limit, so exactly `limit` "
        "matches reports truncated=True although nothing was cut"
    ),
)
def test_api_search_is_not_truncated_when_every_match_fit(tmp_path, monkeypatch):
    """`truncated=len(found) == limit` is a guess about a count it never asked
    for. When the index holds EXACTLY `limit` matches, all of them are
    returned and the answer still claims more were cut - so a caller doing as
    told raises the limit and gets the identical list back.

    Positive control in the same test: one more match than the limit IS
    truncated, and the matches returned are the first three, exactly.
    """
    index = tmp_path / "api.txt"
    monkeypatch.setattr(server_mod, "_cfg", lambda: object())
    monkeypatch.setattr(server_mod.api_mod, "ensure_index", lambda _cfg: index)

    def write(count: int) -> None:
        index.write_text(
            "".join(f"{m.path}\t{m.kind}\t{m.type}\n" for m in _members(count))
        )

    write(4)
    cut = server_mod.api_search("rain", limit=3)
    assert [m["path"] for m in cut["matches"]] == [
        "Terraria.Main.rain0",
        "Terraria.Main.rain1",
        "Terraria.Main.rain2",
    ]
    assert (cut["indexed"], cut["truncated"]) == (4, True)

    write(3)
    whole = server_mod.api_search("rain", limit=3)
    assert len(whole["matches"]) == 3
    assert whole["truncated"] is False


# ---- server address range ---------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason=(
        "triggers.server_address spells any int as an address; the mod's "
        "DevArtifacts.ServerAddress gives no address outside 1-65535, so the "
        "two sides disagree and every targeted server request goes unanswered"
    ),
)
@pytest.mark.parametrize("port", [0, -1, 65536, 70000])
def test_a_port_the_mod_cannot_address_has_no_address_here_either(port):
    """The docstring's whole argument for `server_address` is that both sides
    derive ONE string from one port ("Two spellings of one identity would be
    one more place for the two languages to disagree"). The C# side,
    `DevArtifacts.ServerAddress`, returns null for a port below 1 or above
    65535 - `DevArtifactsTests` asserts that for "0" and "65536" - and a server
    with no address "is never the addressee of a targeted request". This side
    returns `port0` / `port65536` / `port-1`.

    What the caller sees: `launch(port=0)` (accepted - the argument is a bare
    `int`) addresses every server request `@port0`, which the server ignores,
    and the readiness wait for the per-port heartbeat
    `<mod>-hooks-port0-server.txt` - a name the server never writes - runs out
    the full timeout blaming the wrong thing.

    Positive control: both ends of the real range are spelled the way the mod
    spells them (`DevArtifactsTests` holds `65535 -> port65535`).
    """
    assert triggers_mod.server_address(1) == "port1"
    assert triggers_mod.server_address(65535) == "port65535"
    assert triggers_mod.server_address(None) is None

    assert triggers_mod.server_address(port) is None


# ---- snapshot manifests -----------------------------------------------------


def _manifest(cfg: config_mod.Config, label: str, body: str) -> None:
    folder = saves_mod.snapshot_root(cfg) / label
    folder.mkdir(parents=True, exist_ok=True)
    (folder / saves_mod.MANIFEST).write_text(body, encoding="utf-8")


def _populate(cfg: config_mod.Config) -> None:
    (cfg.save_dir / "Worlds" / "TestWorld.wld").write_bytes(b"world")
    (cfg.save_dir / "Players" / "n43n.plr").write_bytes(b"player")


@pytest.mark.xfail(
    strict=True,
    reason=(
        "saves.read converts size with int() but catches only ValueError: a "
        "manifest size of Infinity raises OverflowError out of read() and "
        "listing(), so save_snapshots fails for every snapshot"
    ),
)
@pytest.mark.parametrize("size", ["Infinity", "-Infinity", "1e400"])
def test_one_manifest_with_an_infinite_size_does_not_hide_every_snapshot(
    tmp_path, size
):
    """`read`: "A manifest that cannot be read means a snapshot that cannot be
    trusted. Reported as absent". Its `except` lists ValueError, KeyError,
    TypeError and OSError - and `int(float('inf'))` raises OverflowError,
    which is none of them. `json.loads` reads the bare literal `Infinity` (and
    turns `1e400` into infinity), so one damaged manifest escapes `read`,
    escapes `listing`, and `save_snapshots` raises an exception the SDK masks.
    `save_restore` of the GOOD snapshot is unaffected; listing them is not.

    Positive control: the real snapshot beside it is listed with its exact
    recorded size.
    """
    cfg = _cfg(tmp_path)
    _populate(cfg)
    good = saves_mod.take(cfg, "good", pids=lambda _cfg: set())
    assert good.size == len(b"world") + len(b"player")

    _manifest(
        cfg,
        "damaged",
        '{"label": "damaged", "taken": 1.0, "files": ["Worlds/x.wld"], '
        f'"size": {size}}}',
    )

    assert saves_mod.read(cfg, "damaged") is None
    assert [(s.label, s.size) for s in saves_mod.listing(cfg)] == [("good", 11)]


@pytest.mark.xfail(
    strict=True,
    reason=(
        "saves.read accepts a NaN `taken`, and NaN breaks the sort in "
        "listing(), so the other snapshots are no longer newest first"
    ),
)
def test_a_nan_taken_time_does_not_scramble_the_listing(tmp_path, monkeypatch):
    """`listing`: "Every readable snapshot, newest first", sorted on `taken`.
    `read` takes `float(held["taken"])`, which is NaN for a manifest holding
    `NaN` or `"nan"`, and a NaN key compares False against everything, so the
    sort can no longer order the keys around it. With the directory read in
    name order a, b, c, d and taken 1, NaN, 3, 2, `listing` returns them
    untouched: 1, NaN, 3, 2. The snapshot a caller reads as "most recent" is
    the oldest one.

    `iterdir` is put in name order so the result is the same on every
    filesystem; without that the same bug shows on 9 of the 24 orders a
    directory can come back in.

    Positive control: the same three finite manifests without the NaN one are
    listed 3, 2, 1, so this cannot pass by `listing` ignoring the order.
    """
    cfg = _cfg(tmp_path)
    real_iterdir = pathlib.Path.iterdir
    monkeypatch.setattr(
        pathlib.Path, "iterdir", lambda self: iter(sorted(real_iterdir(self)))
    )

    def write(label: str, taken: str) -> None:
        _manifest(
            cfg,
            label,
            f'{{"label": "{label}", "taken": {taken}, '
            '"files": ["Worlds/TestWorld.wld"], "size": 1}',
        )

    write("a", "1.0")
    write("c", "3.0")
    write("d", "2.0")
    assert [s.label for s in saves_mod.listing(cfg)] == ["c", "d", "a"]

    write("b", "NaN")
    finite = [s.label for s in saves_mod.listing(cfg) if math.isfinite(s.taken)]
    assert finite == ["c", "d", "a"]


# ---- exact boundaries that hold (pins, not bugs) ----------------------------


def test_a_heartbeat_exactly_max_age_old_is_live_on_both_readers(tmp_path):
    """Two modules read the same file with the same rule - `heartbeat.read`
    and `triggers.heartbeat_is_live` - and a comparison operator is the whole
    of it. This pins the boundary on both, value for value: an age of exactly
    HEARTBEAT_MAX_AGE is live, the next representable float above it is not.
    `<` for `<=` in either reader, or the two readers drifting apart, fails
    here; nothing else asserts the equality case.

    The mtime is an integer second, exactly representable, so the ages below
    are exact rather than approximately what was meant.
    """
    path = tmp_path / "yours-hooks-server.txt"
    path.write_text("world-ready: True\narmed: True\ndedServ: True\n")
    os.utime(path, (1_000_000.0, 1_000_000.0))
    edge = 1_000_000.0 + triggers_mod.HEARTBEAT_MAX_AGE
    past = math.nextafter(edge, INF)

    at_edge = heartbeat_mod.read(path, now=edge)
    assert (at_edge.age, at_edge.live) == (45.0, True)
    assert triggers_mod.heartbeat_is_live(path, now=edge) is True

    beyond = heartbeat_mod.read(path, now=past)
    assert beyond.live is False
    assert beyond.age > 45.0
    assert triggers_mod.heartbeat_is_live(path, now=past) is False
    assert heartbeat_mod.diagnose(beyond).startswith("heartbeat is stale (45s old)")


def test_a_snapshot_from_the_future_is_zero_seconds_old_not_negative(monkeypatch):
    """`Snapshot.age` clamps at zero: a snapshot stamped ahead of this clock
    (taken on a machine whose clock ran fast, or a WSL clock that stepped back)
    is 0.0 old, never negative - a negative age reads as "newer than now" to
    anything that subtracts it. Positive control: an ordinary one is exactly
    its difference.
    """
    monkeypatch.setattr(saves_mod, "time", SimpleNamespace(time=lambda: 5_000.0))

    def snap(taken: float) -> saves_mod.Snapshot:
        return saves_mod.Snapshot(label="x", taken=taken, files=(), size=0)

    assert snap(4_990.0).age == 10.0
    assert snap(5_000.0).age == 0.0
    assert snap(9_000.0).age == 0.0
