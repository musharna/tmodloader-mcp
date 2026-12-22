"""Table-driven invariants of `session.py`, and the branches nothing else ran.

`hypothesis` is not a dev dependency here, so the "properties" are tables and
seeded generators: every input is reproducible from the seed, and a failure
names the case. Each invariant is the module's own docstring claim restated
as an assertion over many inputs rather than one.

The filesystem is real (`tmp_path`). `_pid_table` is driven through a REAL
subprocess - a stand-in `powershell` script - because it is a process
boundary and a fixture standing in for `subprocess.run` could not disagree
with how the code calls it.
"""

from __future__ import annotations

import math
import os
import random
import stat
import time
from pathlib import Path

import pytest
from fake_popen import Exited, handing_back
from test_session_edges import SELF, FakeCfg, _png, _sleep_hook

from tmodloader_mcp import session as session_mod
from tmodloader_mcp.captures import capture_pattern
from tmodloader_mcp.session import Session, SessionError
from tmodloader_mcp.triggers import Reply, TriggerError, parse

SEED = 20261215


@pytest.fixture
def cfg(tmp_path) -> FakeCfg:
    return FakeCfg(tmp_path)


@pytest.fixture
def sess(cfg) -> Session:
    return Session(cfg=cfg, mode="server_client", port=7810, player=SELF)


def _noise(rng: random.Random, n: int) -> str:
    alphabet = "0123456789 \t\r\n-.:@#abcXYZ\u00b2\u0663\ufeff\u00a0"
    return "".join(rng.choice(alphabet) for _ in range(n))


# ---- parse_pid_stamps ----------------------------------------------------------


def test_pid_parsing_round_trips_any_table_and_never_raises_on_noise():
    """Whatever `_PID_QUERY` prints for a set of processes comes back as that
    set, with CRLF line ends and blank lines around it; and no text at all
    makes the parser raise or produce a pid outside 0..10**10."""
    rng = random.Random(SEED)
    for _ in range(300):
        table = {
            rng.randrange(0, 2**32): str(rng.randrange(0, 2**63))
            for _ in range(rng.randrange(0, 8))
        }
        lines = [f"{pid} {stamp}" for pid, stamp in table.items()]
        text = "\r\n".join(["", *lines, ""])
        assert session_mod.parse_pid_stamps(text) == table
        assert session_mod.parse_pids(text) == set(table)

        junk = session_mod.parse_pid_stamps(_noise(rng, rng.randrange(0, 80)))
        assert all(0 <= pid < 10**10 for pid in junk)


@pytest.mark.parametrize(
    "line, expected",
    [
        ("4808", {4808: ""}),  # pid only: an unknown stamp
        ("4808 1 extra", {4808: "1"}),
        ("  4808\t99", {4808: "99"}),
        ("\u00b2 5", {}),  # isdigit() is true for it; int() refuses it
        ("\u0663 5", {}),  # an Arabic-Indic digit is not an ASCII pid
        ("12345678901 5", {}),  # eleven digits is no 32-bit pid
        ("-5 5", {}),
        ("", {}),
    ],
)
def test_pid_parsing_takes_only_ascii_decimal_pids(line, expected):
    assert session_mod.parse_pid_stamps(line) == expected


def test_same_process_is_symmetric_and_unknown_matches_anything():
    stamps = ["", None, "1", "2", "133000000000000000"]
    for a in stamps:
        for b in stamps:
            same = session_mod._same_process(a, b)
            assert same == session_mod._same_process(b, a)
            assert same == (not a or not b or a == b)


# ---- the process query, through a real subprocess ---------------------------


def _powershell(tmp_path: Path, body: str) -> Path:
    script = tmp_path / "powershell"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


def test_the_pid_query_reads_a_real_process_and_tells_failure_from_none(tmp_path):
    """`_pid_table` returns None for a query that BROKE and {} for one that
    ran and found nothing - the difference `stop` and `launch` depend on."""
    cfg = FakeCfg(tmp_path)

    cfg.powershell = _powershell(tmp_path, 'printf "4808 100\\r\\n9 \\r\\n"')
    assert session_mod._pid_table(cfg) == {4808: "100", 9: ""}
    assert session_mod._tml_pids(cfg) == {4808, 9}
    assert session_mod._tml_pids_or_empty(cfg) == {4808, 9}

    cfg.powershell = _powershell(tmp_path, "exit 0")
    assert session_mod._pid_table(cfg) == {}  # ran, found nothing

    cfg.powershell = _powershell(tmp_path, 'echo "4808 1"; exit 1')
    assert session_mod._pid_table(cfg) is None  # output from a FAILED query
    with pytest.raises(SessionError, match="query failed"):
        session_mod._tml_pids(cfg)
    assert session_mod._tml_pids_or_empty(cfg) == set()

    cfg.powershell = tmp_path / "no-such-powershell"
    assert session_mod._pid_table(cfg) is None  # OSError from the spawn


# ---- the capture stamp and lock deadline ------------------------------------


def _numbers(rng: random.Random) -> list[str]:
    fixed = ["nan", "-nan", "inf", "-inf", "1e400", "-1e400", "", " ", "x", "1_0"]
    fixed += ["0", "-0.5", "1e-300", "1e300", "\udcff", "1000.999999"]
    return fixed + [repr(rng.uniform(-1e6, 1e6)) for _ in range(200)]


def test_the_stamp_wait_is_always_within_bounds_and_never_raises(tmp_path):
    """Zero to `STAMP_WAIT_MAX` for ANY stamp content and any `now`; and for a
    finite stamp in `now`'s own second, exactly what reaches the next one."""
    rng = random.Random(SEED)
    stamp = tmp_path / "stamp"
    for text in _numbers(rng):
        stamp.write_bytes(text.encode("utf-8", "surrogateescape"))
        for now in (0.0, -5.5, 1e9, rng.uniform(-1e6, 1e6)):
            wait = session_mod._stamp_wait(stamp, now=now)
            assert 0.0 <= wait <= session_mod.STAMP_WAIT_MAX, (text, now)

    for _ in range(200):
        second = rng.randrange(-(10**6), 10**6)
        recorded = second + rng.random()
        now = second + rng.random()
        session_mod._write_stamp(stamp, recorded)
        written = float(stamp.read_text())
        assert session_mod._stamp_wait(stamp, now=now) == pytest.approx(
            math.floor(written) + 1 - now
        )


def test_a_lock_deadline_is_finite_or_none_for_any_content(tmp_path):
    rng = random.Random(SEED)
    lock = tmp_path / "lock"
    for text in _numbers(rng):
        lock.write_bytes(f"17244\n{text}".encode("utf-8", "surrogateescape"))
        got = session_mod._lock_deadline(lock)
        assert got is None or math.isfinite(got), text

    # A deadline survives its own round trip through `_lock_payload`.
    for _ in range(100):
        when = rng.uniform(0, 4e9)
        lock.write_text(session_mod._lock_payload(when))
        assert session_mod._lock_deadline(lock) == pytest.approx(when, abs=1e-6)

    # Unreadable (a directory where the lock should be) is "no deadline".
    lock.unlink()
    lock.mkdir()
    assert session_mod._lock_deadline(lock) is None


# ---- who may clear the trigger -----------------------------------------------


def test_clearing_matches_the_mods_own_addressing_rule():
    """Ours exactly when `parse` reads no target, or one the mod takes for the
    addressee - the rule `DevResponder` applies on its side. Which names are
    one client is written out, as `DevRequest.IsFor` answered on .NET 8:
    `Straße` and `STRASSE` are two, though casefold makes them one."""
    rng = random.Random(SEED)
    client = {
        "n43n": 1,
        "N43N": 1,
        "Other": 2,
        "port7810": 3,
        "Straße": 4,
        "straße": 4,
        "STRASSE": 5,
        "名前": 6,
    }
    names = list(client)
    verbs = ["diag", "shot:full", "", "capture", "say:a@b"]
    for _ in range(500):
        verb = rng.choice(verbs)
        who = rng.choice([None, *names])
        addressee = rng.choice([None, *names])
        payload = verb if who is None else f"{verb}@{who}"
        if rng.random() < 0.2:
            payload += " #r-0123abcd"
        request = parse(payload)
        expected = (
            request is None
            or request.target is None
            or (
                addressee is not None
                and client.get(request.target) == client[addressee]
            )
        )
        assert session_mod._is_ours_to_clear(payload, addressee=addressee) is expected
    assert session_mod._is_ours_to_clear(None, addressee=None) is True


# ---- wait_until's comparisons -------------------------------------------------

_LIVE = [None, True, False, 0, 7, -3, "", "active=4 mutated=0", "NONE", "n43n"]
_VALUES = ["0", "7", "-3", "true", "False", "none", "null", "n43n", "x", " 7 "]


def _outcome(op, live, value):
    try:
        return session_mod._satisfied("f", live, op, value)
    except TriggerError:
        return "refused"


def test_equal_and_not_equal_are_exact_complements():
    """For every reading and value, `!=` is `not ==`, or both are refused -
    never one refused and the other answering."""
    for live in _LIVE:
        for value in _VALUES:
            eq, ne = _outcome("==", live, value), _outcome("!=", live, value)
            if eq == "refused":
                assert ne == "refused", (live, value)
            else:
                assert ne is (not eq), (live, value)


def test_orderings_agree_with_integer_order_and_refuse_what_is_not_a_count():
    for live in _LIVE:
        for value in _VALUES:
            for op, cmp in session_mod._ORDERINGS.items():
                got = _outcome(op, live, value)
                if live is None:
                    assert got is False  # an absence is "not yet", not refused
                elif isinstance(live, bool) or not isinstance(live, int):
                    assert got == "refused", (op, live, value)
                else:
                    try:
                        want = cmp(live, int(value))
                    except ValueError:
                        want = "refused"
                    assert got == want, (op, live, value)


@pytest.mark.parametrize(
    "live, value, expected",
    [
        (True, "TRUE", True),
        (False, "true", False),
        (None, "None", True),
        (None, "0", False),
        ("n43n", "n43n", True),
        ("n43n", "N43N", False),  # text is compared as written
    ],
)
def test_equality_is_by_the_readings_own_type(live, value, expected):
    assert session_mod._satisfied("f", live, "==", value) is expected


def test_a_flag_compared_against_a_non_boolean_word_is_refused():
    with pytest.raises(TriggerError, match="neither `true` nor `false`"):
        session_mod._satisfied("ready", True, "==", "yes")
    assert session_mod._satisfied("ready", True, "==", "true") is True


# ---- capture numbering and the names `shot` keeps -----------------------------


def test_the_next_index_is_past_every_existing_capture_and_names_a_free_file(
    tmp_path,
):
    rng = random.Random(SEED)
    drop = tmp_path / "biomancy-shot-abcd.png"
    for _ in range(40):
        for old in tmp_path.iterdir():
            old.unlink()
        taken = {rng.randrange(1, 2000) for _ in range(rng.randrange(0, 6))}
        for n in taken:
            (tmp_path / f"{drop.stem}-{n:03d}-full{drop.suffix}").write_bytes(b"")
        # Look-alikes that are not captures must not move the count.
        (tmp_path / f"{drop.stem}-x99-full{drop.suffix}").write_bytes(b"")
        (tmp_path / f"{drop.stem}-5000{drop.suffix}").write_bytes(b"")
        index = session_mod._next_capture_index(drop)
        assert index == max(taken, default=0) + 1
        assert not (tmp_path / f"{drop.stem}-{index:03d}-full{drop.suffix}").exists()


@pytest.mark.parametrize(
    "region", ["full", "Top-Left", "TOP LEFT", "a1b2", "---", "Ünïcödé", "名前"]
)
def test_every_kept_capture_is_one_captures_can_find_again(
    sess, cfg, monkeypatch, region
):
    """`shot`'s docstring: a name `capture_pattern` cannot read is a capture
    taken, reported and invisible. Checked against the REAL pattern."""
    drop = cfg.artifact(sess.artifacts.shot, server=False)

    def fake_ask(self, command, *, argument=None, target=None, timeout=60.0):
        drop.write_bytes(_png())
        return Reply(command=command, text="ok")

    monkeypatch.setattr(Session, "ask", fake_ask)

    kept = sess.shot(region, timeout=5.0)

    assert capture_pattern(cfg.mod_name).fullmatch(kept.name), kept.name
    assert kept.read_bytes() == _png()
    assert not drop.exists()


def test_a_refused_shot_or_diag_is_reported_as_the_refusal(sess, monkeypatch):
    monkeypatch.setattr(
        Session,
        "ask",
        lambda self, command, **kw: Reply(command=command, text="REFUSED: no"),
    )
    with pytest.raises(TriggerError, match="refused a shot: REFUSED: no"):
        sess.shot("full", timeout=5.0)
    with pytest.raises(TriggerError, match="refused a diag: REFUSED: no"):
        sess.diag(timeout=5.0)


# ---- character names ---------------------------------------------------------


def test_a_name_is_accepted_exactly_when_a_request_carries_it_intact():
    rng = random.Random(SEED)
    alphabet = "ab Z9@:#-_.\t\u00a0\u3000\u540d\ud800\udfff"
    for _ in range(400):
        name = "".join(rng.choice(alphabet) for _ in range(rng.randrange(0, 6)))
        try:
            name.encode("utf-8")
            encodes = True
        except UnicodeEncodeError:
            encodes = False
        heard = parse(f"diag@{name}")
        intact = heard is not None and heard.target == name
        assert (session_mod._player_problem(name) is None) is (encodes and intact)


# ---- branches the lifecycle suites do not reach ------------------------------


def test_a_stale_lock_that_vanishes_before_the_rename_is_not_claimed_broken(
    tmp_path, monkeypatch
):
    lock = tmp_path / "lock"
    lock.write_text("dead")
    old = time.time() - (session_mod.CAPTURE_LOCK_STALE + 5)
    os.utime(lock, (old, old))

    real_rename = Path.rename

    def released_first(self, target):
        if Path(self) == lock:
            lock.unlink()  # the holder released between stat and rename
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", released_first)
    assert session_mod._break_stale_lock(lock) is None
    monkeypatch.undo()

    # POSITIVE CONTROL: the same stale lock, left alone, is broken.
    lock.write_text("dead")
    os.utime(lock, (old, old))
    assert session_mod._break_stale_lock(lock) is not None
    assert list(tmp_path.iterdir()) == []


def test_a_release_whose_put_back_is_refused_leaves_the_newer_claim(cfg, monkeypatch):
    """`_release_trigger` takes a request it judged ours; if the renamed
    file turns out to be somebody else's it goes back with `os.link`, which
    refuses an occupied name rather than clobbering a newer claim."""
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)
    trigger.write_text(f"diag@{SELF}")
    real_rename = Path.rename

    def swapped(self, target):
        moved = real_rename(self, target)
        if Path(self) == trigger:
            Path(target).write_text("diag@Other")  # what was taken is theirs
            trigger.write_text("diag@Third")  # and a third claimed the name
        return moved

    monkeypatch.setattr(Path, "rename", swapped)
    session_mod._release_trigger(cfg, player=SELF, port=7810)

    assert trigger.read_text() == "diag@Third"
    assert [p.name for p in cfg.root.iterdir()] == [trigger.name]


def test_a_busy_message_survives_the_trigger_vanishing_and_untargeted_requests(
    sess, cfg
):
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)
    assert "vanished while it was being read" in sess._busy_message(trigger, 1.0)
    assert "will not delete it" in sess._busy_message(trigger, 1.0)

    trigger.write_text("diag")  # untargeted: nobody's in particular
    message = sess._busy_message(trigger, 1.0)
    assert "'diag'" in message and "will not delete it" in message

    trigger.write_text(f"diag@{sess.address.upper()}")
    assert "this session's own server" in sess._busy_message(trigger, 1.0)

    trigger.unlink()
    assert "its own request" in sess._claimed_out_of_time_message(trigger, 1.0)


def test_withdrawing_takes_back_only_this_sessions_own_payload(sess, cfg, monkeypatch):
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)

    trigger.write_text("diag@Other")
    assert sess._withdraw_own_claim(trigger, "capture@n43n") is False
    assert trigger.read_text() == "diag@Other"

    trigger.write_text("capture@n43n")
    monkeypatch.setattr(
        Path, "unlink", lambda self, missing_ok=False: (_ for _ in ()).throw(OSError())
    )
    assert sess._withdraw_own_claim(trigger, "capture@n43n") is False
    monkeypatch.undo()

    # POSITIVE CONTROL
    assert sess._withdraw_own_claim(trigger, "capture@n43n") is True
    assert not trigger.exists()


def test_a_file_that_appears_late_is_waited_for(sess, tmp_path, monkeypatch):
    reply = tmp_path / "late.txt"
    _sleep_hook(monkeypatch, lambda n: n == 2 and reply.write_text("OK"))
    assert sess._await_text(reply, timeout=5.0, what="reply") == "OK"


def test_a_heartbeat_locked_mid_read_is_not_ready_yet(tmp_path, monkeypatch):
    beat = tmp_path / "hooks.txt"
    beat.write_text("dedServ: False\nworld-ready: True\n")
    assert session_mod._heartbeat_ready(beat) is True  # positive control

    real_read_text = Path.read_text

    def locked(self, *args, **kwargs):
        if Path(self) == beat:
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", locked)
    assert session_mod._heartbeat_ready(beat) is False


def test_stop_without_a_session_and_with_a_kill_that_cannot_be_issued(cfg, monkeypatch):
    assert session_mod.stop(cfg, None) == []

    session = Session(cfg=cfg, mode="server_client", port=7810, player=SELF)
    session.started = {4808}
    tables = iter([{4808: ""}, {}])
    monkeypatch.setattr(session_mod, "_pid_table", lambda c: next(tables))

    def no_taskkill(cmd, **kw):
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr(session_mod.subprocess, "run", no_taskkill)
    # The kill could not be issued, the table says it is gone anyway: that is
    # the outcome wanted, and it is read off the table, not off the kill.
    assert session_mod.stop(cfg, session, settle=0.05) == [4808]
    assert session.started == set()


def test_stop_keeps_the_session_when_the_verifying_query_breaks(cfg, monkeypatch):
    session = Session(cfg=cfg, mode="server_client", port=7810, player=SELF)
    session.started = {4808}
    tables = iter([{4808: ""}, None])
    monkeypatch.setattr(session_mod, "_pid_table", lambda c: next(tables))
    monkeypatch.setattr(session_mod.subprocess, "run", lambda cmd, **kw: None)

    with pytest.raises(SessionError, match="while verifying the stop"):
        session_mod.stop(cfg, session, settle=0.05)
    assert session.started == {4808}


def test_a_failed_join_that_started_nothing_and_one_whose_cleanup_leaked(
    cfg, monkeypatch
):
    running = Session(cfg=cfg, mode="server_client", port=7810, player=SELF)
    monkeypatch.setattr(session_mod, "_client_is_ready", lambda c, p: False)
    _sleep_hook(monkeypatch, limit=10_000)

    # Nothing new in the table: nothing to stop, the timeout is the error.
    monkeypatch.setattr(session_mod, "_pid_table", lambda c: {})
    monkeypatch.setattr(
        session_mod.subprocess, "Popen", handing_back(lambda cmd, **kw: None)
    )
    with pytest.raises(SessionError, match="did not report") as plain:
        session_mod.join(cfg, running, "Other", timeout=0.05)
    assert not getattr(plain.value, "__notes__", None)

    # A new pid the cleanup cannot verify: the leak is a NOTE on the timeout.
    tables = iter([{}, {99: "1"}, None])
    monkeypatch.setattr(session_mod, "_pid_table", lambda c: next(tables))
    with pytest.raises(SessionError, match="did not report") as leaked:
        session_mod.join(cfg, running, "Other", timeout=0.05)
    assert any("process query failed" in n for n in leaked.value.__notes__)
    # Maybe still running, so the session keeps it: `stop` can check again.
    assert running.joined == [] and running.started == {99}
    assert running.stamps == {99: "1"}


def test_a_spawn_that_never_happened_leaves_no_warning_about_leftovers(
    cfg, monkeypatch
):
    """The note says what the call started may still be running, so it needs a start."""

    def refuses(cmd, **kw):
        raise FileNotFoundError(2, "No such file or directory", str(cfg.dotnet))

    tables = iter([{}, None, {99: "1"}])
    monkeypatch.setattr(session_mod, "_pid_table", lambda c: next(tables))
    running = Session(cfg=cfg, mode="server_client", port=7810, player=SELF)
    monkeypatch.setattr(session_mod.subprocess, "Popen", refuses)
    with pytest.raises(SessionError, match="could not start") as refused:
        session_mod.join(cfg, running, "Other", timeout=0.05)
    assert not getattr(refused.value, "__notes__", None)

    # POSITIVE CONTROL: the same broken query after a real start is reported.
    tables = iter([{}, None])
    monkeypatch.setattr(
        session_mod.subprocess, "Popen", handing_back(lambda cmd, **kw: None)
    )
    monkeypatch.setattr(session_mod, "_client_is_ready", lambda c, p: False)
    with pytest.raises(SessionError, match="did not report") as blind:
        session_mod.join(cfg, running, "Other", timeout=0.0)
    assert blind.value.__notes__ == [session_mod._UNWIND_BLIND]


def test_a_handle_is_held_until_its_process_exits(cfg, monkeypatch):
    class Running:
        def poll(self):
            return None

    alive, new = Running(), Running()
    monkeypatch.setattr(session_mod, "_pid_table", lambda c: {})
    monkeypatch.setattr(session_mod, "_children", [Exited(), alive])
    running = Session(cfg=cfg, mode="server_client", port=7810, player=SELF)
    assert session_mod.stop(cfg, running) == []
    assert session_mod._children == [alive]

    # The next start reaps too, and holds the one it made.
    session_mod._children.append(Exited())
    monkeypatch.setattr(session_mod.subprocess, "Popen", lambda cmd, **kw: new)
    session_mod._spawn(cfg, ["game"])
    assert session_mod._children == [alive, new]


def test_a_join_whose_pids_cannot_be_recorded_says_so(cfg, monkeypatch):
    running = Session(cfg=cfg, mode="server_client", port=7810, player=SELF)
    monkeypatch.setattr(session_mod, "_client_is_ready", lambda c, p: True)
    monkeypatch.setattr(
        session_mod.subprocess, "Popen", handing_back(lambda cmd, **kw: None)
    )
    tables = iter([{}, None])
    monkeypatch.setattr(session_mod, "_pid_table", lambda c: next(tables))

    with pytest.raises(SessionError, match="could record its pid"):
        session_mod.join(cfg, running, "Other", timeout=5.0)
    assert running.joined == []

    # POSITIVE CONTROL: with the query working the client is adopted.
    tables = iter([{}, {77: "5"}])
    session_mod.join(cfg, running, "Other", timeout=5.0)
    assert running.joined == ["Other"] and running.stamps[77] == "5"


def test_a_server_mode_wait_names_a_stale_server_heartbeat(cfg, monkeypatch):
    """`_wait_ready` for a server alone: the stale file is named, and the
    hint is the join's, since no client is missing."""
    beat = cfg.artifact(cfg.artifacts.heartbeat, server=True)
    beat.write_text("dedServ: True\nworld-ready: False\n")
    old = time.time() - 3600
    os.utime(beat, (old, old))
    _sleep_hook(monkeypatch, limit=10_000)

    with pytest.raises(SessionError) as e:
        session_mod._wait_ready(cfg, mode="server", player=SELF, timeout=0.05, port=1)
    assert beat.name in str(e.value)
    assert "suspect the join" in str(e.value)
