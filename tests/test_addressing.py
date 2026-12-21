"""Where an ANSWER is looked for when the request was addressed to somebody else.

Found by running two clients against one server for the first time — the case
the per-player naming exists for, and one no unit test had ever been able to
express. `diag(target='tst2')` from a session whose player is `n43n` timed out
after 60 seconds while `tst2` answered correctly into its own files. The mod
was right; the harness was watching a path nothing writes.

The mechanism: the request became per-player and the reply path did not follow.
It appears at three sites, so a fix to one of them is a tripwire removal rather
than a mechanism removal — hence three tests and three positive controls.

On `master` this worked, and that is the uncomfortable part: every client wrote
one shared reply file, so addressing worked BECAUSE answers were ambiguous.
Removing the ambiguity is what broke it.
"""

from __future__ import annotations

import math
import multiprocessing
import os
import struct
import time
import zlib
from pathlib import Path

import pytest

from tmodloader_mcp import heartbeat
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.session import Session
from tmodloader_mcp.triggers import (
    Reply,
    TriggerError,
    artifacts_for,
    artifacts_for_server,
)

#: The session's own player, and somebody else entirely. Both are real names
#: run through the real token rule rather than hand-spelled filenames, so these
#: tests exercise the naming rule instead of a copy of one player's hashes.
SELF = "n43n"
OTHER = "tst2"


class FakeCfg:
    """The handful of Config fields these paths touch.

    Deliberately the same shape as `test_session_lifecycle.FakeCfg`: `artifact`
    prefixes rather than suffixes for the server side, which is enough to keep
    the two sides apart without pretending to be the real path builder.
    """

    def __init__(self, root: Path, mod_name: str = "Biomancy"):
        self.root = root
        self.mod_name = mod_name
        self.artifacts = artifacts_for(mod_name)

    def artifact(self, name: str, *, server: bool) -> Path:
        return self.root / (f"server-{name}" if server else name)


@pytest.fixture
def cfg(tmp_path) -> FakeCfg:
    return FakeCfg(tmp_path)


@pytest.fixture
def sess(cfg) -> Session:
    """A session belonging to SELF, which is the whole point: it will be asked
    about OTHER, and must not answer for itself by accident."""
    return Session(cfg=cfg, mode="server_client", port=1, player=SELF)


def _publish(cfg: FakeCfg, *, server: bool = False) -> None:
    """A responder's command list, which `ask` composes against.

    Required rather than optional: `compose` checks the verb against what the
    mod PUBLISHED and there is deliberately no fallback list, so without this
    every `ask` here would fail for a reason that has nothing to do with
    addressing.
    """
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
    """A REAL 1x1 PNG. `shot` opens what it is handed and checks the trailer,
    so a placeholder byte string would fail for the wrong reason."""
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(b"\x00\x00"))
        + _chunk(b"IEND", b"")
    )


def _answering_as(cfg: FakeCfg, monkeypatch, who: str, *, png: bool = False):
    """Make `ask` behave like the ADDRESSED client: write under ITS token.

    This is the contract's rule, verified live — a client writes its answers
    under its own player token, never under the requester's. The fixture obeys
    it, so a harness that looks anywhere else finds nothing, which is exactly
    what the live run saw.
    """
    names = artifacts_for(cfg.mod_name, who)

    def fake_ask(
        self, command, *, argument=None, target=None, server=False, timeout=60.0
    ):
        if png:
            cfg.artifact(names.shot, server=False).write_bytes(_png())
        else:
            cfg.artifact(names.diag, server=False).write_text("player: " + who + "\n")
        return Reply(command=command, text="ok")

    monkeypatch.setattr(Session, "ask", fake_ask)


def _replies_when_triggered(monkeypatch, path: Path, text: str) -> None:
    """A client that answers WHEN THE TRIGGER LANDS, at `path`.

    The reply cannot simply be planted before the call: `ask` deletes the reply
    file it is about to wait for — deliberately, so a stale answer cannot be
    read as a fresh one — and would delete the plant along with it. So the
    fixture hangs off the trigger write, which is where a real game's answer
    comes from too.
    """
    real = session_mod._claim_atomically

    def answering(trigger: Path, payload: str) -> None:
        real(trigger, payload)
        path.write_text(text)

    monkeypatch.setattr(session_mod, "_claim_atomically", answering)


# ---- site 1: ask(), the reply file -------------------------------------


def test_a_reply_is_awaited_where_the_ADDRESSEE_writes_it(sess, cfg, monkeypatch):
    """THE DEFECT, at the site that produced the live timeout.

    `ask` computed the reply path from the session's player and ignored
    `target` entirely, so addressing anybody but yourself waited out the full
    timeout at a filename the addressee never touches — while the addressee's
    own answer sat on disk, correct, complete and unread.
    """
    _publish(cfg)
    _replies_when_triggered(
        monkeypatch,
        cfg.artifact(artifacts_for(cfg.mod_name, OTHER).result, server=False),
        "ok",
    )

    reply = sess.ask("diag", target=OTHER, timeout=1.0)

    assert reply.text == "ok", (
        "the answer was written under the addressee's token, where the contract "
        "says it goes, and the harness waited somewhere else"
    )


def test_a_reply_to_an_unaddressed_request_still_comes_to_this_session(
    sess, cfg, monkeypatch
):
    """POSITIVE CONTROL. A NEGATIVE RESULT NEEDS ONE.

    Keying the wait to the target could be got wrong in the other direction
    just as easily — an unaddressed request is for THIS session's player, and
    a fix that always used `target` would send the commonest call in the whole
    surface to a file named for nobody at all.
    """
    _publish(cfg)
    _replies_when_triggered(
        monkeypatch,
        cfg.artifact(artifacts_for(cfg.mod_name, SELF).result, server=False),
        "mine",
    )

    assert sess.ask("diag", timeout=1.0).text == "mine"


def test_a_server_reply_is_never_looked_for_under_a_player(sess, cfg, monkeypatch):
    """The dedicated server has no player, so a PLAYER token must never name
    one of its files - it would be a path nothing writes.

    It does have an address, and its answers carry that; what stays true is
    that `target` cannot change which files a server side reads. This test
    used to assert the server was unsuffixed FULL STOP, which was the right
    assertion while a server had nothing to be named by."""
    _publish(cfg, server=True)
    _replies_when_triggered(
        monkeypatch,
        cfg.artifact(artifacts_for_server(cfg.mod_name, sess.port).result, server=True),
        "server says",
    )

    assert (
        sess.ask("diag", server=True, target=OTHER, timeout=1.0).text == "server says"
    )


def test_two_servers_on_one_save_directory_do_not_share_an_answer_file(cfg):
    """THE OTHER HALF OF THE FIX, and the half that looks fixed without being.

    Addressing alone routes correctly and still loses the answer: server A
    serves the request addressed to A, then writes its reply into the very
    file B is also writing, and B's harness reads A's. That is the collision
    per-player naming removed for clients, surviving behind a routing fix.

    Asserted as a property of the names rather than by running two servers,
    for the reason the staging-file test gives: a race reproduces sometimes,
    and a test that fails sometimes is not a test.
    """
    a = Session(cfg=cfg, mode="server_client", port=7810, player=SELF)
    b = Session(cfg=cfg, mode="server_client", port=7811, player=OTHER)

    for name in ("result", "diag", "heartbeat"):
        mine = a.path(getattr(a._names(server=True), name), server=True)
        theirs = b.path(getattr(b._names(server=True), name), server=True)
        assert mine != theirs, (
            f"both servers write their {name} to {mine.name} - whichever writes "
            "last, both harnesses read"
        )

    # POSITIVE CONTROL, same test: the trigger and the command list are SHARED
    # on purpose and must NOT have separated. A per-server trigger would make
    # addressing meaningless, because neither server would be polling the name
    # a request actually landed under.
    for name in ("trigger", "commands", "capture_lock", "capture_stamp"):
        assert a.path(getattr(a._names(server=True), name), server=True) == b.path(
            getattr(b._names(server=True), name), server=True
        ), f"{name} went per-server, and it is the one thing that must not"


def test_a_server_with_no_port_writes_exactly_what_it_always_did(cfg):
    """Degradation, not breakage. A session with no port to name a server by
    falls back to the unsuffixed names - the old ambiguity, which two sessions
    survived before this existed, rather than a new set of filenames nothing
    on the mod side writes."""
    nameless = Session(cfg=cfg, mode="server_client", port=None, player=SELF)

    assert nameless._names(server=True).result == cfg.artifacts.result
    assert nameless._names(server=True).heartbeat == cfg.artifacts.heartbeat


# ---- site 2: diag(), the dump file --------------------------------------


def test_a_diag_dump_is_read_where_the_ADDRESSEE_writes_it(sess, cfg, monkeypatch):
    """The same mechanism one layer up, which is why fixing `ask` alone is not
    enough. `diag` derives the DUMP path the same wrong way — so even with the
    reply arriving correctly, the dump is deleted and then awaited under the
    requester's name."""
    _answering_as(cfg, monkeypatch, OTHER)

    parsed = sess.diag(target=OTHER, timeout=1.0)

    assert parsed.fields.get("player") == OTHER


def test_an_unaddressed_diag_still_reads_this_sessions_dump(sess, cfg, monkeypatch):
    """POSITIVE CONTROL for the dump path."""
    _answering_as(cfg, monkeypatch, SELF)

    assert sess.diag(timeout=1.0).fields.get("player") == SELF


# ---- site 3: shot(), the drop box ---------------------------------------


def test_a_shot_is_collected_from_the_ADDRESSEES_drop_box(sess, cfg, monkeypatch):
    """The third site. The drop box went per-player in this same change, so a
    shot addressed to another client is written where that client's token says
    and collected from where the requester's token says."""
    _answering_as(cfg, monkeypatch, OTHER, png=True)

    kept = sess.shot("full", target=OTHER, timeout=1.0)

    assert artifacts_for(cfg.mod_name, OTHER).shot.split(".")[0] in kept.name, (
        f"collected {kept.name}, which does not carry the addressee's token"
    )
    assert kept.read_bytes().endswith(b"IEND\xae\x42\x60\x82")


def test_an_unaddressed_shot_still_uses_this_sessions_drop_box(sess, cfg, monkeypatch):
    """POSITIVE CONTROL for the drop box."""
    _answering_as(cfg, monkeypatch, SELF, png=True)

    kept = sess.shot("full", timeout=1.0)

    assert artifacts_for(cfg.mod_name, SELF).shot.split(".")[0] in kept.name


# ---- one budget for a two-wait call ------------------------------------


def _reply_costing(monkeypatch, cfg: FakeCfg, spend: list[float], *, png: bool):
    """A reply that takes `spend[0]` seconds to arrive, and the file it
    promises already on disk when it does.

    The whole point is the SECOND wait, so the first is charged deliberately
    rather than raced for: `spend` is a one-item list so a test can change
    what the reply costs between two calls and use one as the other's
    control.
    """
    names = artifacts_for(cfg.mod_name, SELF)

    def slow_ask(
        self, command, *, argument=None, target=None, server=False, timeout=60.0
    ):
        time.sleep(spend[0])
        if png:
            cfg.artifact(names.shot, server=False).write_bytes(_png())
        else:
            cfg.artifact(names.diag, server=False).write_text("player: " + SELF + "\n")
        return Reply(command=command, text="ok")

    monkeypatch.setattr(Session, "ask", slow_ask)


def _records_the_budget(monkeypatch, method: str, given: list[float]):
    real = getattr(Session, method)

    def watching(self, path, *, timeout, what, tag=None):
        given.append(timeout)
        return real(self, path, timeout=timeout, what=what)

    monkeypatch.setattr(Session, method, watching)


@pytest.mark.parametrize(
    ("call", "method", "png"),
    [
        (lambda s, t: s.diag(timeout=t), "_await_text", False),
        (lambda s, t: s.shot("full", timeout=t), "_await_png", True),
    ],
    ids=["diag", "shot"],
)
def test_a_two_wait_call_spends_one_budget_and_not_two(
    sess, cfg, monkeypatch, call, method, png
):
    """THE DEFECT. Both sites, because a fix to one is a tripwire removal.

    `diag` and `shot` are each two waits - the reply, then the file the reply
    promises - and each handed the caller's WHOLE timeout to both. So a call
    asked to take at most 60s could legitimately take 120, silently, and a
    caller who bounded it to fit their own budget got twice what they asked
    for. The tool text was already the honest version: `shot`'s `timeout`
    reads "seconds to wait for the reply and the PNG", which described neither
    wait alone and nothing at all together.
    """
    spend = [1.2]
    given: list[float] = []
    _reply_costing(monkeypatch, cfg, spend, png=png)
    _records_the_budget(monkeypatch, method, given)

    call(sess, 2.0)

    assert given and given[0] <= 1.0, (
        f"the second wait was given {given[0]:.2f}s after the reply had "
        "already spent 1.2s of a 2.0s budget - so the call can take nearly "
        "twice what the caller asked for"
    )

    # POSITIVE CONTROL, same test: a reply that costs nothing must still leave
    # nearly the whole budget, so this cannot pass by the second wait having
    # been given some small fixed number.
    spend[0] = 0.0
    given.clear()
    call(sess, 2.0)

    assert given and given[0] > 1.5, (
        f"an instant reply left only {given[0]:.2f}s of 2.0s for the second "
        "wait - the budget is being spent somewhere nobody asked it to be"
    )


def test_a_budget_spent_on_the_reply_blames_the_budget_not_the_game(
    sess, cfg, monkeypatch
):
    """Where the remainder goes when there is none left.

    Passing a zero down would let `_await_file` answer instead, and its
    sentence is "no diag dump within 0s ... the game may not be polling -
    check that a world is loaded and the mod is enabled". Every word of that
    is about a game which, on this path, has just answered. The reader is sent
    to restart a world over a timeout that was simply too tight.
    """
    spend = [0.4]
    _reply_costing(monkeypatch, cfg, spend, png=False)

    with pytest.raises(session_mod.TriggerError) as spent:
        sess.diag(timeout=0.3)

    message = str(spent.value)
    assert "budget" in message and "longer timeout" in message
    assert "may not be polling" not in message, (
        "this is `_await_file`'s message, which blames a game that answered"
    )

    # POSITIVE CONTROL: the same call, the same reply cost, a budget that fits.
    assert sess.diag(timeout=5.0).fields.get("player") == SELF


# ---- the shared staging file -------------------------------------------


def test_two_requests_in_flight_do_not_share_one_staging_file(cfg, monkeypatch):
    """THE LOST UPDATE, found by firing two `shot`s at once - what this guards
    now that `_claim_atomically` refuses a taken slot instead of overwriting it.

    `_claim_atomically` staged at `<trigger>.staging`, and the trigger path is
    shared by every client BY DESIGN — so two sessions writing at once shared
    one staging file. Under the old `os.replace`, the last write won its
    contents, the first rename carried them, and the second rename raised
    `FileNotFoundError`: one request silently replaced by the other's payload.
    `os.link` closes that by refusing the second claim outright rather than by
    racing it, which is why this test now frees the slot itself between the
    two requests - see below - instead of letting a second stage-and-rename
    happen unopposed. What still has to hold, and what this test still checks,
    is the property underneath: no two writers may ever stage at the same path.

    Asserted as a property rather than by racing threads: two sessions ask for
    two different things, and no staging path may be written twice. A thread
    race reproduces it only sometimes, and a test that fails sometimes is not
    a test.
    """
    _publish(cfg)
    monkeypatch.setattr(Session, "_await_text", lambda self, p, **kw: "ok")

    staged: list[Path] = []
    real_write_text = Path.write_text

    def spy(self, *args, **kwargs):
        if ".staging" in Path(self).name:
            staged.append(Path(self))
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", spy)

    Session(cfg=cfg, mode="server_client", port=1, player=SELF).ask("diag")

    # THE MOD CONSUMES A REQUEST BEFORE THE NEXT ONE ARRIVES, and the trigger
    # is now CLAIMED rather than overwritten, so the second session can only
    # reach its staged write once the slot is free. Simulating that consumption
    # is more faithful to the protocol than the old version, which could stage
    # twice only because `os.replace` destroyed the first request.
    cfg.artifact(cfg.artifacts.trigger, server=False).unlink()

    Session(cfg=cfg, mode="server_client", port=1, player=OTHER).ask("diag")

    assert len(staged) == 2, "the test is not exercising two staged writes"
    assert staged[0] != staged[1], (
        f"both sessions staged at {staged[0]} — concurrent requests overwrite "
        "each other's payload before either reaches the game"
    )


def test_addressing_this_sessions_own_player_survives_a_different_case(
    sess, cfg, monkeypatch
):
    """A REGRESSION THE ADDRESSEE FIX INTRODUCED, caught reviewing it.

    The mod compares a target to its own name with `OrdinalIgnoreCase`, so it
    answers to `n43n`, `N43N` and `N43n` alike — and then writes under its OWN
    name. The token's four hex characters are the MD5 of the ORIGINAL bytes,
    deliberately, so those three spellings produce three DIFFERENT tokens.

    Before the addressee fix this worked by accident: the wait was pinned to
    the session's player whatever the target said. Keying it to the target
    would have made `diag(target='N43N')` from an `n43n` session time out
    against a client answering perfectly — the exact failure the fix removes,
    reintroduced one case-fold away from it.

    The session knows the canonical spelling of its own player. A target that
    names it, however typed, resolves to that spelling.
    """
    _publish(cfg)
    _replies_when_triggered(
        monkeypatch,
        cfg.artifact(artifacts_for(cfg.mod_name, SELF).result, server=False),
        "mine",
    )

    assert sess.ask("diag", target=SELF.upper(), timeout=1.0).text == "mine"


# ---- the claim itself ----------------------------------------------------


def test_a_claim_refuses_a_slot_that_is_already_taken(cfg):
    """THE LOST UPDATE, at the primitive that allowed it.

    `os.replace` succeeds unconditionally, so the second of two concurrent
    requests overwrote the first and its caller waited out a full timeout with
    nothing on disk to explain why. `os.link` is atomic in exactly the same way
    and additionally refuses an occupied name.

    The positive control is in the same test deliberately: a claim that refused
    EVERYTHING would pass the first assertion while making the tool useless.
    """
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)

    session_mod._claim_atomically(trigger, "diag@n43n")
    assert trigger.read_text() == "diag@n43n", "the free slot was not claimed"

    with pytest.raises(session_mod.SlotBusy):
        session_mod._claim_atomically(trigger, "diag@tst2")

    assert trigger.read_text() == "diag@n43n", (
        "the pending request was overwritten - which is the entire defect"
    )


def test_a_claim_leaves_no_staging_file_behind(cfg):
    """`os.replace` CONSUMED the staging name; `os.link` does not - it leaves a
    second name for the same inode. Forgetting the unlink would litter the
    directory the game reads with one file per request.

    Checked after both a successful claim and a refused one, because the
    refused path is the one that returns early.
    """
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)

    session_mod._claim_atomically(trigger, "diag@n43n")
    assert not list(cfg.root.glob("*.staging")), "staging file left after a claim"

    with pytest.raises(session_mod.SlotBusy):
        session_mod._claim_atomically(trigger, "diag@tst2")
    assert not list(cfg.root.glob("*.staging")), "staging file left after a refusal"


def test_a_claim_never_writes_into_the_polled_path(cfg, monkeypatch):
    """The guarantee that must SURVIVE the change: the game polls the trigger,
    so a payload written there in place is readable half-finished, and a
    truncated command word is not an error on that side - it parses as unknown
    and is discarded, and the harness then waits out its timeout for a reply to
    a request the game threw away.
    """
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)
    written: list[Path] = []
    real_write_text = Path.write_text

    def spy(self, *args, **kwargs):
        written.append(Path(self))
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", spy)
    session_mod._claim_atomically(trigger, "diag@n43n")

    assert written, "nothing was written - the test is not exercising the claim"
    assert trigger not in written, (
        "the payload was written straight into the file the game polls"
    )
    assert written[-1].parent == trigger.parent, (
        "staged outside the trigger's directory - a link only works within one "
        "filesystem, and the save directory is on /mnt/c"
    )


def test_a_blocked_claim_waits_for_the_slot_rather_than_failing(sess, cfg, monkeypatch):
    """Contention is NORMAL and sub-second, not a fault.

    Two developers on one machine will collide routinely, and the slot frees
    within one of the mod's poll ticks. Failing on contact would turn an
    invisible wait into a visible error for a condition that resolves itself.

    The slot is freed from inside the sleep, which is where a real consumption
    would land, and makes the test deterministic instead of racing a thread.
    """
    _publish(cfg)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)
    session_mod._claim_atomically(trigger, "diag@somebody-else")

    def freeing_sleep(_seconds):
        trigger.unlink(missing_ok=True)

    monkeypatch.setattr(session_mod.time, "sleep", freeing_sleep)
    _replies_when_triggered(
        monkeypatch,
        cfg.artifact(artifacts_for(cfg.mod_name, SELF).result, server=False),
        "mine",
    )

    assert sess.ask("diag", timeout=5.0).text == "mine"


def test_a_claim_that_never_clears_names_what_is_holding_it(sess, cfg, monkeypatch):
    """A NEGATIVE RESULT NEEDS A POSITIVE CONTROL, and the control here is the
    test above: the wait must end, but only when the slot genuinely never frees.

    The message has to name the pending request, because the caller's own
    request is fine and the game is fine - neither of the things they would
    otherwise go and check.
    """
    _publish(cfg)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)
    session_mod._claim_atomically(trigger, "shot:full@somebody-else")

    monkeypatch.setattr(session_mod.time, "sleep", lambda _s: None)

    with pytest.raises(TriggerError) as refused:
        sess.ask("diag", timeout=0.2)

    message = str(refused.value)
    assert "somebody-else" in message, f"does not name what is holding it: {message}"
    assert trigger.read_text() == "shot:full@somebody-else", (
        "the blocked claim deleted another session's request, which is the "
        "overwrite this whole change removes"
    )


def test_a_blocked_claim_does_not_assert_an_ownership_it_cannot_know(
    sess, cfg, monkeypatch
):
    """FIX ROUND 3, IMPORTANT 2: the message named a culprit it never checked.

    Nothing validates that an addressed target names a LIVE client, and the
    mod leaves a request it is not addressed by exactly where it is - so one
    typo'd `target`, or a client that has not loaded a character, parks a
    request no client will ever consume. Every later call from BOTH sessions
    then failed with "Another session's request is pending", which about a
    caller's own typo is simply false, and sends them to look at a session
    that may not exist.

    What is observable is the payload and its age. That is what it may say.
    """
    _publish(cfg)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)
    session_mod._claim_atomically(trigger, "diag@nobody-by-that-name")

    monkeypatch.setattr(session_mod.time, "sleep", lambda _s: None)

    with pytest.raises(TriggerError) as refused:
        sess.ask("diag", timeout=0.2)

    message = str(refused.value)
    assert "Another session's request is pending" not in message, (
        f"asserts whose request it is, which nothing here checked: {message}"
    )
    # POSITIVE CONTROL, in the same test: a message that had gone vague to
    # satisfy the assertion above would be worse than the one it replaced.
    # What IS observable still has to be in it.
    assert "nobody-by-that-name" in message, (
        f"does not name the payload that is actually in the way: {message}"
    )


def test_a_blocked_claim_on_this_sessions_own_request_names_the_remedy(
    sess, cfg, monkeypatch
):
    """The self-inflicted half, which the caller can actually act on.

    A request addressed to THIS session's own player that no client has taken
    means no client of that name is polling - the commonest cause being a
    client that has not loaded a character, whose name is empty and matches no
    target. Saying "another session's" about that is the wrong owner AND the
    wrong remedy.
    """
    _publish(cfg)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)
    session_mod._claim_atomically(trigger, f"diag@{SELF}")

    monkeypatch.setattr(session_mod.time, "sleep", lambda _s: None)

    with pytest.raises(TriggerError) as refused:
        sess.ask("diag", timeout=0.2)

    message = str(refused.value)
    assert "this session's own player" in message, (
        f"does not say the pending request is the caller's own: {message}"
    )
    assert "`launch`" in message, (
        f"does not name the remedy - a fresh launch clears this session's own "
        f"pending request, and nothing else in the message tells them so: "
        f"{message}"
    )
    assert "may belong to another session" not in message, (
        f"hedges about an owner it can see is the caller themselves: {message}"
    )


def test_the_claim_wait_spends_the_callers_timeout_not_a_second_budget(
    sess, cfg, monkeypatch
):
    """A caller passing timeout=N asked for an ANSWER within N seconds.

    Giving the claim its own N and the reply another N would mean a caller
    blocked for the whole budget then waits the whole budget again - and the
    error they finally get names a silent game, when the game was never
    involved.
    """
    _publish(cfg)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)
    session_mod._claim_atomically(trigger, "diag@somebody-else")

    slept: list[float] = []

    def counting_sleep(seconds):
        slept.append(seconds)
        if len(slept) >= 3:
            trigger.unlink(missing_ok=True)

    monkeypatch.setattr(session_mod.time, "sleep", counting_sleep)

    seen: list[float] = []
    real_await = Session._await_text

    def spy(self, path, *, timeout, what, tag=None):
        seen.append(timeout)
        return real_await(self, path, timeout=timeout, what=what, tag=tag)

    monkeypatch.setattr(Session, "_await_text", spy)
    _replies_when_triggered(
        monkeypatch,
        cfg.artifact(artifacts_for(cfg.mod_name, SELF).result, server=False),
        "mine",
    )

    sess.ask("diag", timeout=5.0)

    assert seen, "the reply was never awaited"
    assert seen[0] < 5.0, (
        f"the reply got the full {seen[0]}s after the claim had already spent "
        "part of the budget - that is two budgets, not one"
    )


def test_a_claim_that_succeeds_on_its_last_tick_still_fails_as_a_claim(
    sess, cfg, monkeypatch
):
    """A claim can SUCCEED and still have nothing left to wait with.

    `_claim` used to return whatever was left of `timeout` unconditionally, so
    a claim that only went through on the final poll returned ~0s of budget
    for the reply. `_await_text(timeout=0)` then failed on its first check and
    raised a message about the GAME not polling - which was never asked, and
    was never what was slow. The budget was spent entirely by contention for
    the slot, and the failure has to say so.

    A first fix reused `_busy_message` here, which is wrong in a different way:
    by the time the floor fires the claim has ALREADY SUCCEEDED, so the
    trigger holds this session's own request, not somebody else's. Telling the
    caller "another session's request is pending... remove the file by hand"
    describes a request that is neither - it is theirs, it is live, and
    deleting it would destroy the very thing they just asked for. The message
    under test here has to say the opposite: the claim went through, the game
    may still answer it, and the remedy is a longer timeout - not a deletion.

    The clock is faked rather than raced: `time.monotonic` and `time.sleep`
    are both replaced with a hand-advanced counter, so the claim succeeds at a
    deterministic instant with less than one `CLAIM_POLL` of budget left,
    rather than hoping real wall-clock timing lands there.
    """
    _publish(cfg)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)
    session_mod._claim_atomically(trigger, "diag@somebody-else")

    clock = [0.0]
    calls = [0]

    def advancing_sleep(seconds):
        calls[0] += 1
        clock[0] += seconds
        if calls[0] >= 2:
            trigger.unlink(missing_ok=True)

    monkeypatch.setattr(session_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(session_mod.time, "sleep", advancing_sleep)

    with pytest.raises(TriggerError) as refused:
        sess.ask("diag", timeout=0.25)

    message = str(refused.value)
    assert "polling" not in message, (
        f"blamed the game for a budget the claim spent: {message}"
    )
    assert "Another session's request is pending" not in message, (
        f"describes the caller's own live claim as somebody else's: {message}"
    )
    assert "remove the file by hand" not in message, (
        f"told the caller to delete a request that is their own and still "
        f"live: {message}"
    )
    assert "may still answer" in message, (
        f"does not say the claim went through and the game may still serve "
        f"it: {message}"
    )
    assert "retry" in message.lower(), (
        f"does not point the caller at the actual remedy - a longer timeout: {message}"
    )


def _claim_worker(trigger: str, payload: str, result_path: str) -> None:
    """Multiprocessing target: attempt one real claim, record the outcome.

    Module-level so it can be sent to a child process (`multiprocessing`
    pickles the target by qualified name), and so it works the same way under
    both `fork` and `spawn`.
    """
    from tmodloader_mcp import session as worker_session_mod

    try:
        worker_session_mod._claim_atomically(Path(trigger), payload)
    except worker_session_mod.SlotBusy:
        Path(result_path).write_text("busy")
    else:
        Path(result_path).write_text("ok")


def test_a_claim_under_real_process_contention_admits_exactly_one(tmp_path):
    """Real kernel-level exclusion, not a mocked clock.

    Every other test in this module fakes `time.sleep` and reasons about
    `_claim_atomically` from a single process, which never actually exercises
    the guarantee the whole design rests on: several processes racing
    `os.link` onto the same name, with the KERNEL - not this codebase -
    deciding which one wins. This runs several real OS processes against one
    trigger path and checks that exactly one wins and every other gets
    `SlotBusy`.

    `tmp_path` here is a real (if ordinary) filesystem, not the production
    save directory, which is DrvFs under WSL2 - `os.link`'s atomicity there
    was separately confirmed to hold when `_claim_atomically` was written.

    The payload left on disk is checked against the recorded winner in the
    same test, so a harness bug that let every worker report failure (and
    thus vacuously pass a "not more than one winner" check) could not pass
    this one: nothing would be on disk to match against.
    """
    trigger = tmp_path / "biomancy-capture.trigger"
    workers = 8
    procs: list[multiprocessing.Process] = []
    result_paths: list[Path] = []

    for i in range(workers):
        result_path = tmp_path / f"result-{i}.txt"
        result_paths.append(result_path)
        proc = multiprocessing.Process(
            target=_claim_worker,
            args=(str(trigger), f"diag@worker-{i}", str(result_path)),
        )
        procs.append(proc)

    try:
        for proc in procs:
            proc.start()
        for proc in procs:
            proc.join(timeout=10)

        assert all(not proc.is_alive() for proc in procs), "a worker never finished"
    finally:
        # A hung or crashed child must not outlive a failing run - terminate
        # whatever is still alive rather than leaking a background process.
        for proc in procs:
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=5)

    outcomes = [p.read_text() for p in result_paths]
    assert outcomes.count("ok") == 1, f"expected exactly one winner, got {outcomes}"
    assert outcomes.count("busy") == workers - 1, (
        f"expected every other worker refused, got {outcomes}"
    )

    winner = outcomes.index("ok")
    assert trigger.read_text() == f"diag@worker-{winner}", (
        "the payload on disk does not belong to the recorded winner - a run "
        "where every worker failed could not have produced this either"
    )
    assert not list(tmp_path.glob("*.staging")), "a staging file was left behind"


def test_an_unaddressed_request_is_addressed_to_this_sessions_player(
    sess, cfg, monkeypatch
):
    """THE COIN FLIP, removed at its source.

    `IsFor` returns true for EVERY client when a payload names no `@player`, so
    with two clients up whichever polled first deleted the shared trigger and
    answered. Measured: run twice in a row, a different client answered each
    time. The harness knows its own session's player, so leaving the payload
    unaddressed delegated the choice to a race.
    """
    _publish(cfg)
    seen: list[str] = []
    real = session_mod._claim_atomically

    def spy(path, text):
        seen.append(text)
        return real(path, text)

    monkeypatch.setattr(session_mod, "_claim_atomically", spy)
    _replies_when_triggered(
        monkeypatch,
        cfg.artifact(artifacts_for(cfg.mod_name, SELF).result, server=False),
        "mine",
    )

    sess.ask("diag", timeout=1.0)

    assert seen == [f"diag@{SELF}"], f"composed {seen}, not an addressed payload"


def test_the_server_side_is_addressed_by_its_port(sess, cfg, monkeypatch):
    """THE DEFECT, at the site that produced it.

    This test used to assert the opposite - that a server request goes out
    UNADDRESSED - on the grounds that a dedicated server has no local player,
    so `IsFor` returns false for any non-empty target and addressing it would
    silence it for good. That was a true statement about the mod and the wrong
    conclusion drawn from it: what followed was that two sessions each driving
    their own server out of one save directory wrote indistinguishable
    requests to one server-side trigger. The request went to whichever polled
    first, and either session's `launch` or `stop` could destroy the other's
    in flight. `DevArtifacts.ServerAddress` gives a server something to match,
    so the conclusion no longer follows.
    """
    _publish(cfg, server=True)
    seen: list[str] = []
    real = session_mod._claim_atomically

    def spy(path, text):
        seen.append(text)
        return real(path, text)

    monkeypatch.setattr(session_mod, "_claim_atomically", spy)
    _replies_when_triggered(
        monkeypatch,
        cfg.artifact(artifacts_for_server(cfg.mod_name, sess.port).result, server=True),
        "server says",
    )

    sess.ask("diag", server=True, timeout=1.0)

    assert seen == [f"diag@port{sess.port}"], (
        f"composed {seen}, which the other server cannot tell from its own"
    )


def test_a_server_with_no_port_falls_back_to_an_unaddressed_request(cfg, monkeypatch):
    """POSITIVE CONTROL for the address, and the degradation rule.

    A session with no port has nothing to name its server by, and must write
    the untargeted request it always did rather than inventing an address.
    That is the OLD ambiguity - survivable, and what every server did before
    this - where a made-up address would be two servers claiming to be one.
    """
    _publish(cfg, server=True)
    nameless = Session(cfg=cfg, mode="server_client", port=None, player=SELF)
    seen: list[str] = []
    real = session_mod._claim_atomically

    def spy(path, text):
        seen.append(text)
        return real(path, text)

    monkeypatch.setattr(session_mod, "_claim_atomically", spy)
    _replies_when_triggered(
        monkeypatch, cfg.artifact(cfg.artifacts.result, server=True), "server says"
    )

    nameless.ask("diag", server=True, timeout=1.0)

    assert seen == ["diag"]


#: The address vectors, spelled here as literals rather than computed. The mod
#: asserts the identical strings in `DevArtifactsTests.ThePortIsTheAddress`,
#: and there is no shared code between the two languages - nothing at runtime
#: would notice them drifting apart, because each side would compose its own
#: spelling and simply never meet. Same arrangement `PlayerTokenTests` holds
#: for the player token.
SERVER_ADDRESS_VECTORS = [(7810, "port7810"), (7777, "port7777"), (1, "port1")]


@pytest.mark.parametrize(("port", "expected"), SERVER_ADDRESS_VECTORS)
def test_the_address_is_spelled_the_way_the_mod_spells_it(port, expected):
    assert session_mod.server_address(port) == expected


def test_an_addressed_server_heartbeat_is_still_not_read_as_a_clients(tmp_path):
    """`heartbeat.client_files` tells a client's heartbeat from the dedicated
    server's by matching PLAYER_TOKEN_GRAMMAR, and excludes the server BY
    CONSTRUCTION rather than by a special case: `server` does not end in a dash
    and four hex characters.

    A port CAN end that way - `7810` is four hex digits - so giving the server
    a name is exactly the change that could have broken this, and it is the
    diagnosis the walk exists to keep straight.
    """
    prefix = "biomancy"
    # The REAL discovery walk over REAL files, not a regex asserted against
    # itself: the grammar lives in one module and the exclusion this is about
    # lives in another, and only running the walk exercises both.
    for port in (7810, 7777, 1234, 65535):
        stem = artifacts_for_server(prefix, port).heartbeat.removesuffix(".txt")
        (tmp_path / f"{stem}-server.txt").write_text("hooks-seen: PostUpdateWorld\n")

    # POSITIVE CONTROL, same test: a real client heartbeat in the same
    # directory IS found, so this cannot pass by the walk having stopped
    # finding anything at all.
    client = artifacts_for(prefix, SELF).heartbeat
    (tmp_path / client).write_text("hooks-seen: PostUpdateInput\n")

    found = [p.name for p in heartbeat.client_files(tmp_path, prefix)]

    assert found == [client], (
        f"the walk reported {found} as clients - a dedicated server's heartbeat "
        "is in there, which is the one thing this discovery exists to keep apart"
    )


def test_only_one_of_the_four_possible_server_spellings_would_have_broken_that(
    tmp_path,
):
    """WHICH GUARD IS ACTUALLY HOLDING, measured rather than asserted in prose.

    Two independent choices decide the server heartbeat's name: whether the
    side suffix goes before or after the token, and whether the address carries
    the `port` prefix. `server_address`'s docstring first claimed the prefix
    was what kept the walk above honest. It is not - the composition order
    alone is enough, and so is the prefix alone. Only doing BOTH the other way
    round produces a name the walk reads as a client.

    That is worth a test rather than a comment for two reasons: it is the sort
    of claim that reads as obviously true in either direction, and it is what
    says which of the two guards may be dropped if anybody wants to. The
    shipped spelling is the first entry.
    """
    spellings = {
        "biomancy-hooks-port7810-server.txt": False,  # shipped
        "biomancy-hooks-7810-server.txt": False,  # token first, bare port
        "biomancy-hooks-server-port7810.txt": False,  # side first, prefixed
        "biomancy-hooks-server-7810.txt": True,  # side first, bare - THE BAD ONE
    }

    read_as_client = {}
    for name in spellings:
        for existing in tmp_path.iterdir():
            existing.unlink()
        (tmp_path / name).write_text("hooks-seen: PostUpdateWorld\n")
        read_as_client[name] = bool(heartbeat.client_files(tmp_path, "biomancy"))

    assert read_as_client == spellings, (
        f"the guards do not hold where they were thought to: {read_as_client}"
    )


def test_a_launch_does_not_destroy_the_OTHER_servers_pending_request(cfg):
    """THE HARM, stated as the residual stated it: A's cleanup takes B's
    in-flight server-side request.

    `_release_trigger` deletes a pending request only where it is this
    session's to take back, and the ONLY signal is the address the payload
    carries. With server requests untargeted, every one of them read as
    "belongs to whoever polls first, and this session is a whoever" - so a
    second session launching or stopping deleted a request the first was
    still waiting on the answer to. The client side never had this, because a
    client request has always carried a name.
    """
    trigger = cfg.artifact(cfg.artifacts.trigger, server=True)

    # B's request, in flight on the shared server-side trigger.
    trigger.write_text("diag@port7811")

    session_mod._release_trigger(cfg, player=SELF, port=7810)

    assert trigger.is_file(), (
        "A's cleanup deleted a request addressed to B's server, which B is "
        "still waiting for the answer to"
    )

    # POSITIVE CONTROL, same test: A's OWN pending request IS cleared. Without
    # this the assertion above passes on a `_release_trigger` that never
    # deletes anything - and leaving your own stale request behind wedges the
    # slot for both sessions, which is the opposite failure.
    trigger.write_text("diag@port7810")
    session_mod._release_trigger(cfg, player=SELF, port=7810)

    assert not trigger.exists(), (
        "this session left its own pending server request on the shared "
        "trigger, where it blocks the next request from either session"
    )


def test_a_sessions_own_server_leftovers_are_cleared_at_launch(cfg):
    """The other side of giving the server a name: `_clear_stale_artifacts`
    has to know it.

    A reply or heartbeat left by a DEAD run is what lets a readiness check
    pass against a process that is gone - the whole reason that function
    exists. Once a server's answers carry its port, clearing only the
    unsuffixed server names leaves the previous run's `-port7810-server`
    files exactly where the next run on the same port will read them.
    """
    names = artifacts_for_server(cfg.mod_name, 7810)
    mine = [
        cfg.artifact(names.heartbeat, server=True),
        cfg.artifact(names.result, server=True),
    ]
    for path in mine:
        path.write_text("left over from a run that is gone")

    # Another session's server, on another port. Not this session's to delete
    # - the same rule that leaves other players' files alone.
    theirs = cfg.artifact(
        artifacts_for_server(cfg.mod_name, 7811).heartbeat, server=True
    )
    theirs.write_text("a live server on another port")

    session_mod._clear_stale_artifacts(cfg, player=SELF, port=7810)

    assert not any(p.exists() for p in mine), (
        f"{[p.name for p in mine if p.exists()]} survived the launch that "
        "cleared them - a readiness check can pass against a dead server"
    )
    assert theirs.is_file(), "another session's live server heartbeat was deleted"


def test_launch_refuses_a_character_name_padded_with_whitespace(monkeypatch):
    """`parse` TRIMS the target, so a name padded with whitespace is not the
    name a request will actually carry.

    `@` and `:` were the first hypothesis for what this guard needed to catch,
    and they were wrong - measured, not assumed: `player` is only ever placed
    in the payload's TERMINAL field, and `parse` takes everything after the
    first `@` verbatim with no further splitting, so those two characters
    survive the round trip intact, in both this module's `parse` and the
    mod's own `DevCommands.Parse`. What `parse` actually changes is
    whitespace: a leading or trailing space reads back trimmed, which looks
    identical to a valid name in any log or config - exactly why catching it
    once at launch beats failing on every request this session ever sends.

    The positive control is in the same test deliberately: a guard that
    refused every name would pass the assertion below while making `launch`
    unusable for anybody.
    """
    cfg = FakeCfg(Path("/nonexistent"))
    monkeypatch.setattr(session_mod, "_pid_table", lambda c: {})

    # An ordinary name has nothing for `parse` to trim, so the guard must let
    # it through - what stops `launch` here is `FakeCfg` lacking the rest of a
    # real `Config` (`world_win` and friends), not the character name.
    with pytest.raises(AttributeError):
        session_mod.launch(cfg, "server_client", player=SELF)

    with pytest.raises(session_mod.SessionError) as refused:
        session_mod.launch(cfg, "server_client", player="n43n ")

    assert "n43n " in str(refused.value), (
        f"refused without naming the character: {refused.value}"
    )


def test_what_counts_as_a_capture_is_asked_of_the_parser():
    """The lock has to cover what the MOD will do, not what the caller typed.

    `DevResponder.cs:429`: an unreadable or bare payload is "the historical
    bare-trigger behaviour, a capture". Matching the literal string "capture"
    would miss it. Matching the parser cannot.
    """
    assert session_mod._will_capture("capture")
    assert session_mod._will_capture("capture@n43n")
    assert session_mod._will_capture("  CAPTURE  ")  # trimmed and lowercased

    # The bare payload. `compose` will not let this session EMIT one - every
    # command is validated against the published set - so this is the
    # predicate being right rather than a path being reachable. It is written
    # down because the rule belongs to the mod, and the mod can be driven by
    # something other than this harness.
    assert session_mod._will_capture("")
    assert session_mod._will_capture("   ")

    # POSITIVE CONTROL: the predicate must also say NO, or a lock taken
    # around every request would pass every assertion above while
    # serialising the entire protocol.
    assert not session_mod._will_capture("diag")
    assert not session_mod._will_capture("shot:full@n43n")

    # Malformed is not a capture: `DevCommands.Parse` maps what it cannot
    # read to Unknown and does nothing, so nothing is written and nothing
    # collides.
    assert not session_mod._will_capture("capture@")
    assert not session_mod._will_capture("@n43n")


# ---- the capture lock's age -----------------------------------------------


def test_a_lock_older_than_any_real_capture_is_broken(tmp_path):
    """A crash mid-capture must not wedge captures for everybody.

    Seen failing before the fix: the assertion below is that the stale lock
    is GONE, and nothing removed it.

    Breaking this lock wrongly costs a collision, which is the behaviour that
    shipped in 0.3.0 - so the downside of being wrong here is bounded at "no
    worse than before". That does NOT hold for the trigger claim, where
    breaking wrongly destroys a request, and this rule must not be carried
    over to it.
    """
    lock = tmp_path / "biomancy-capture.lock"
    lock.write_text("")
    old = time.time() - (session_mod.CAPTURE_LOCK_STALE + 5)
    os.utime(lock, (old, old))

    broke = session_mod._break_stale_lock(lock)

    assert broke is not None and broke.age > session_mod.CAPTURE_LOCK_STALE
    assert not broke.by_deadline, "an empty lock records no deadline to blame"
    assert not lock.exists()

    # POSITIVE CONTROL, same test: a fresh lock survives. Without this, an
    # implementation that unlinked unconditionally would pass everything
    # above while destroying every live capture on the machine.
    lock.write_text("")
    assert session_mod._break_stale_lock(lock) is None
    assert lock.exists()

    # And an absent lock is not an error - the ordinary case.
    lock.unlink()
    assert session_mod._break_stale_lock(lock) is None


def test_a_lock_inside_its_holders_own_deadline_survives_the_age_bound(tmp_path):
    """A live capture must not be broken just for taking longer than 60s.

    THIS IS THE DEFECT. `trigger`'s own docstring tells a caller to raise the
    timeout for work on a large world, and doing so used to make their lock
    breakable while they were still holding it - a second session would take
    it and capture into the same second, which is the collision the lock
    exists to prevent, reached through a supported parameter with no warning.

    Seen failing before the fix: the lock was unlinked and `_break_stale_lock`
    returned an age, because age was the only thing it looked at.
    """
    lock = tmp_path / "biomancy-capture.lock"
    lock.write_text(session_mod._lock_payload(time.time() + 60))
    old = time.time() - (session_mod.CAPTURE_LOCK_STALE + 30)
    os.utime(lock, (old, old))

    assert session_mod._break_stale_lock(lock) is None
    assert lock.exists(), "a holder still inside its own deadline was broken"


def test_a_lock_past_its_holders_deadline_goes_before_the_age_bound(tmp_path):
    """The bound tightens as well as loosens, and that is the point.

    A capture given a short timeout that dies used to wedge the other session
    for a full minute regardless. The holder said when it would be gone; once
    that moment passes there is nothing left to protect.

    Seen failing before the fix: the lock survived, because 5 seconds is not
    60 and nothing else was consulted.
    """
    lock = tmp_path / "biomancy-capture.lock"
    lock.write_text(session_mod._lock_payload(time.time() - 10))
    recent = time.time() - 5
    os.utime(lock, (recent, recent))

    broke = session_mod._break_stale_lock(lock)

    assert broke is not None
    assert not lock.exists()

    # POSITIVE CONTROL, same test: a deadline still in the future survives at
    # the same age, so this cannot pass by an implementation that stopped
    # checking anything at all.
    lock.write_text(session_mod._lock_payload(time.time() + 30))
    os.utime(lock, (recent, recent))
    assert session_mod._break_stale_lock(lock) is None
    assert lock.exists()


def test_the_grace_margin_is_honoured_either_side_of_the_deadline(tmp_path):
    """A holder gets its `finally` finished before anybody takes the name.

    The margin is slop rather than safety - see `CAPTURE_LOCK_GRACE` - so
    what is pinned here is only that it exists in both directions: just past
    the deadline is still protected, well past it is not.

    Each lock is aged CONSISTENTLY with the budget it records - mtime is the
    claim, so a lock claiming a 60s budget is stamped 60s before its deadline.
    An mtime unrelated to the deadline is an artifact no claim can produce,
    and `CAPTURE_LOCK_MAX` rightly refuses to believe one.
    """
    lock = tmp_path / "biomancy-capture.lock"

    def claimed_with(deadline: float, budget: float = 60.0) -> None:
        lock.write_text(session_mod._lock_payload(deadline))
        claim = deadline - budget
        os.utime(lock, (claim, claim))

    claimed_with(time.time() - 0.1)
    assert session_mod._break_stale_lock(lock) is None, "inside the grace"

    claimed_with(time.time() - session_mod.CAPTURE_LOCK_GRACE - 1)
    assert session_mod._break_stale_lock(lock) is not None, "past the grace"


def test_a_deadline_too_far_out_to_believe_is_capped(tmp_path):
    """An impossible promise costs a bounded wait, not a permanent outage.

    A lock claimed while the clock ran ahead - or edited by hand - records a
    budget nobody meant. Honouring it literally would protect that lock for as
    long as the error lasts, wedging captures for BOTH sessions until somebody
    deletes a file: this mechanism's bounded failure, a collision, traded for
    an unbounded one. `CAPTURE_LOCK_MAX` is the same guard `STAMP_WAIT_MAX`
    puts on the stamp, for the same reason.
    """
    lock = tmp_path / "biomancy-capture.lock"
    claim = time.time() - session_mod.CAPTURE_LOCK_MAX - 60

    # A holder claiming a full day, from a claim older than the cap.
    lock.write_text(session_mod._lock_payload(claim + 86_400))
    os.utime(lock, (claim, claim))

    assert session_mod._break_stale_lock(lock) is not None, (
        "an uncapped deadline protects this lock for the next day"
    )

    # POSITIVE CONTROL, same test: the same absurd budget on a lock claimed
    # JUST NOW is still protected, so the cap is a ceiling on how long a
    # deadline is believed rather than a rule that discards big ones outright.
    fresh = time.time()
    lock.write_text(session_mod._lock_payload(fresh + 86_400))
    os.utime(lock, (fresh, fresh))
    assert session_mod._break_stale_lock(lock) is None
    assert lock.exists()


@pytest.mark.parametrize(
    "content",
    [
        "",
        "17244",
        "17244\n",
        "17244\nnot-a-number",
        "17244\nnan",
        "17244\ninf",
        "\udcff\udcfe",
    ],
    ids=[
        "empty",
        "pid-only",
        "trailing-newline",
        "garbage",
        "nan",
        "inf",
        "undecodable",
    ],
)
def test_a_deadline_nobody_can_read_falls_back_to_the_age_bound(tmp_path, content):
    """Every way the content can be wrong lands on the OLD contract.

    A lock written by an older version holds a bare pid; one caught mid-write
    holds half a line; one edited by hand holds anything at all. `nan` and
    `inf` are singled out because `float()` accepts both: a NaN compares false
    against everything and would silently disable the bound, and an infinity
    would protect the lock forever.

    None of these may raise, and none may be treated as a promise - they mean
    "this holder said nothing", which is exactly the situation
    `CAPTURE_LOCK_STALE` was written for.
    """
    lock = tmp_path / "biomancy-capture.lock"
    lock.write_bytes(content.encode("utf-8", "surrogateescape"))
    old = time.time() - (session_mod.CAPTURE_LOCK_STALE + 5)
    os.utime(lock, (old, old))

    assert session_mod._break_stale_lock(lock) is not None
    assert not lock.exists()

    # POSITIVE CONTROL, same test: the same unreadable content on a FRESH
    # lock survives. Without it, an implementation that unlinked whenever it
    # failed to parse would pass everything above.
    lock.write_bytes(content.encode("utf-8", "surrogateescape"))
    assert session_mod._break_stale_lock(lock) is None
    assert lock.exists()


# ---- the capture stamp -----------------------------------------------------


def test_the_stamp_pushes_the_next_capture_out_of_the_recorded_second(tmp_path):
    """Serialising the requests is not enough on its own.

    A completes at 18:12:01.05 and B writes at 18:12:01.95: they never
    overlap and they still collide, because Terraria stamps the filename to
    the second. The wait is what makes the second differ.
    """
    stamp = tmp_path / "biomancy-capture.stamp"
    session_mod._write_stamp(stamp, 1000.25)

    # Same second as the stamp: wait out what is left of it.
    assert session_mod._stamp_wait(stamp, now=1000.25) == pytest.approx(0.75)
    assert session_mod._stamp_wait(stamp, now=1000.90) == pytest.approx(0.10)

    # POSITIVE CONTROL: a stamp whose second has already passed costs
    # nothing. Without this a solo session would pay on every capture, which
    # is the whole reason the wait was pushed onto the contender.
    assert session_mod._stamp_wait(stamp, now=1001.0) == 0.0
    assert session_mod._stamp_wait(stamp, now=9999.0) == 0.0


def test_a_stamp_that_cannot_be_trusted_never_blocks_a_capture(tmp_path):
    """The stamp is an optimisation, and an optimisation may not become an
    outage.

    A clock that ran ahead - or a file somebody edited - would otherwise park
    every future capture for as long as the difference. One second is all
    this wait can ever legitimately need, so one second is the cap.
    """
    stamp = tmp_path / "biomancy-capture.stamp"

    assert session_mod._stamp_wait(stamp, now=1000.0) == 0.0  # absent

    stamp.write_text("not a number")
    assert session_mod._stamp_wait(stamp, now=1000.0) == 0.0

    stamp.write_text("")
    assert session_mod._stamp_wait(stamp, now=1000.0) == 0.0

    # From the future, by a lot. Capped, not obeyed.
    session_mod._write_stamp(stamp, 50_000.0)
    assert session_mod._stamp_wait(stamp, now=1000.0) == session_mod.STAMP_WAIT_MAX

    # POSITIVE CONTROL: a legitimate stamp still produces a real wait, so
    # this cannot pass by the function having become "always zero".
    session_mod._write_stamp(stamp, 1000.5)
    assert session_mod._stamp_wait(stamp, now=1000.5) == pytest.approx(0.5)


# ---- claiming the capture lock ---------------------------------------------


def test_a_held_capture_lock_blocks_a_second_capture_until_it_is_released(sess, cfg):
    """The claim waits rather than failing, exactly as the trigger claim does.

    One behaviour to learn, and a capture round trip was 1.2s live - so a
    waiting caller usually gets its picture instead of an error.
    """
    lock = cfg.artifact(cfg.artifacts.capture_lock, server=False)
    stamp = cfg.artifact(cfg.artifacts.capture_stamp, server=False)

    session_mod._claim_atomically(lock, "held")

    with pytest.raises(session_mod.TriggerError) as blocked:
        sess._claim_capture(lock, stamp, timeout=0.3)

    assert "another session" in str(blocked.value).lower()
    assert lock.exists(), (
        "a blocked claim removed the lock it lost - the holder is mid-capture "
        "and just had its exclusivity taken away"
    )

    # POSITIVE CONTROL, same test: released, the same call succeeds. Without
    # it, a `_claim_capture` that always raised would pass everything above.
    lock.unlink()
    remaining, note = sess._claim_capture(lock, stamp, timeout=5.0)
    assert remaining > 0
    assert note is None, "nothing was stale here - there is nothing to report"
    assert lock.exists()


def test_claiming_the_capture_lock_spends_the_callers_budget(sess, cfg):
    """N seconds asked for is N seconds spent, not N to claim plus N to hear."""
    lock = cfg.artifact(cfg.artifacts.capture_lock, server=False)
    stamp = cfg.artifact(cfg.artifacts.capture_stamp, server=False)

    session_mod._write_stamp(stamp, time.time())
    remaining, _note = sess._claim_capture(lock, stamp, timeout=5.0)

    assert 0 < remaining < 5.0, (
        "the claim handed back the full budget, so the boundary wait it just "
        "slept through will be spent a second time by the reply"
    )


def test_a_caller_whose_capture_broke_a_stale_lock_is_told(sess, cfg, monkeypatch):
    """Silence here would hand back a picture taken after clearing somebody
    else's wreckage, with nothing to say a lock was ever broken.

    That matters because breaking is a JUDGEMENT - the lock was assumed dead
    from its age alone - and a judgement nobody records is one nobody can
    check afterwards.
    """
    _publish(cfg)
    lock = cfg.artifact(cfg.artifacts.capture_lock, server=False)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)
    session_mod._claim_atomically(lock, "a dead session")
    old = time.time() - (session_mod.CAPTURE_LOCK_STALE + 5)
    os.utime(lock, (old, old))

    def answer(self, result, *, timeout, what, tag=None):
        # Stands in for the game reading and discarding the trigger it just
        # answered - see `test_a_capture_holds_the_lock_and_a_diag_does_not`,
        # which names why: nothing else in this fake environment ever does,
        # and without it the second `ask` below finds the first request still
        # on disk and times out claiming a slot that is, in reality, this
        # session's own abandoned one.
        trigger.unlink(missing_ok=True)
        return "PNG: C:\\x.png"

    monkeypatch.setattr(session_mod.Session, "_await_text", answer)

    reply = sess.ask("capture", timeout=5.0)

    # The lock above holds "a dead session" - no deadline anybody can read -
    # so the AGE bound is what decided it, and the note has to say so rather
    # than imply the holder made and broke a promise.
    assert reply.note is not None
    assert "no deadline" in reply.note
    assert f"{session_mod.CAPTURE_LOCK_STALE:g}s age bound" in reply.note
    assert reply.text == "PNG: C:\\x.png", "the note leaked into the reply body"

    # THE OTHER BOUND, same test, because a note that always said the same
    # thing would satisfy every assertion above. A holder that recorded a
    # deadline and blew through it is a stronger claim, and it reads
    # differently.
    session_mod._claim_atomically(lock, session_mod._lock_payload(time.time() - 30))
    stale = time.time() - (session_mod.CAPTURE_LOCK_STALE + 5)
    os.utime(lock, (stale, stale))

    deadline_note = sess.ask("capture", timeout=5.0).note

    assert deadline_note is not None
    assert "its holder's own deadline had passed" in deadline_note
    assert "no deadline" not in deadline_note

    # POSITIVE CONTROL, same test: an ordinary capture carries no note, so
    # this cannot pass by every reply having grown one.
    lock.unlink(missing_ok=True)
    assert sess.ask("capture", timeout=5.0).note is None

    # SECOND POSITIVE CONTROL: a non-capture request never even reaches the
    # code that could set a note - `note` is assigned only inside `ask`'s
    # `if capturing:` branch - and until now nothing in the suite asserted
    # that beyond inspection. Every other `.ask("diag", ...)` call in this
    # file ignores `.note` entirely, so this is the one place it is pinned.
    assert sess.ask("diag", timeout=5.0).note is None


def test_a_lock_that_keeps_coming_back_stale_still_honours_the_deadline(
    sess, cfg, monkeypatch
):
    """The break path used to `continue` straight past the deadline check.

    A lock that keeps reappearing stale - a crashed run whose supervisor
    restarts it, two harnesses breaking each other's - would then spin here
    for as long as it kept happening, with the caller's timeout consulted on
    no cycle at all. `_claim` checks on every cycle; this now does too.
    """
    lock = cfg.artifact(cfg.artifacts.capture_lock, server=False)
    stamp = cfg.artifact(cfg.artifacts.capture_stamp, server=False)
    breaks = 0

    def always_taken(path, text):
        raise session_mod.SlotBusy(str(path))

    def always_stale(path):
        nonlocal breaks
        breaks += 1
        if breaks > 200:
            # Nothing the fix needs - a bound, so the unfixed loop ends in a
            # failure that names itself rather than hanging the suite. At the
            # sleep below, 200 breaks is 2s against a 0.2s budget.
            raise RuntimeError("the claim loop never looked at its deadline")
        time.sleep(0.01)
        return session_mod.CAPTURE_LOCK_STALE + 1

    monkeypatch.setattr(session_mod, "_claim_atomically", always_taken)
    monkeypatch.setattr(session_mod, "_break_stale_lock", always_stale)

    started = time.monotonic()
    with pytest.raises(session_mod.TriggerError) as gave_up:
        sess._claim_capture(lock, stamp, timeout=0.2)
    spent = time.monotonic() - started

    assert breaks > 1, "the break path was never taken, so nothing was exercised"
    assert spent < 1.0, f"a 0.2s budget spent {spent:.1f}s breaking locks"

    # The lock is gone - this call broke it - so the message must not name a
    # session holding it. That claim is the one `_busy_message` refuses to
    # make about the trigger for the same reason.
    assert "another session is capturing" not in str(gave_up.value)
    assert "contended for" in str(gave_up.value)


# ---- wiring: `ask` and the capture lock -------------------------------------


def test_a_capture_holds_the_lock_and_a_diag_does_not(sess, cfg, monkeypatch):
    """The lock covers captures, not the whole protocol.

    Locking every request would serialise two sessions completely - which is
    the thing 0.3.0 exists to have stopped.
    """
    _publish(cfg)  # `compose` validates against the published set
    lock = cfg.artifact(cfg.artifacts.capture_lock, server=False)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)
    seen = []

    def watch(self, result, *, timeout, what, tag=None):
        # `self` here is bound to `sess`: this replaces a class attribute,
        # not an instance one, and Python's descriptor protocol hands the
        # instance to the first positional slot on every call through it.
        seen.append(lock.exists())
        # Stands in for the game reading and discarding the trigger it just
        # answered - nothing else in this fake environment ever does, and
        # without it the second `ask` finds the first request still on disk
        # and times out claiming a slot that is, in reality, this session's
        # own abandoned one.
        trigger.unlink(missing_ok=True)
        return "OK"

    monkeypatch.setattr(session_mod.Session, "_await_text", watch)

    sess.ask("capture", timeout=5.0)
    sess.ask("diag", timeout=5.0)

    assert seen == [True, False], (
        f"lock held during [capture, diag] was {seen} - a capture must hold "
        "it and a diag must not"
    )


def test_the_capture_lock_is_released_even_when_the_reply_never_comes(
    sess, cfg, monkeypatch
):
    """A timeout must not wedge captures for both sessions.

    Seen failing before the fix by removing the `finally`.
    """
    _publish(cfg)
    lock = cfg.artifact(cfg.artifacts.capture_lock, server=False)
    stamp = cfg.artifact(cfg.artifacts.capture_stamp, server=False)

    def never(self, result, *, timeout, what, tag=None):
        raise session_mod.TriggerError("no reply")

    monkeypatch.setattr(session_mod.Session, "_await_text", never)

    with pytest.raises(session_mod.TriggerError):
        sess.ask("capture", timeout=1.0)

    assert not lock.exists(), "a failed capture kept the lock"
    assert stamp.exists(), (
        "no stamp was written, so the next capture will not know to miss "
        "this second - and Terraria may well have written a PNG regardless "
        "of whether the reply arrived"
    )


# ---- releasing the capture lock ---------------------------------------------


def _answers_a_capture(monkeypatch, cfg: FakeCfg, text: str = "PNG: C:\\x.png"):
    """A game that serves the request and takes it off the trigger.

    Nothing else in this fake environment consumes a trigger, so without this
    a second `ask` in the same test blocks on the first one's abandoned
    request rather than on whatever the test is about.
    """

    def answer(self, result, *, timeout, what, tag=None):
        cfg.artifact(cfg.artifacts.trigger, server=False).unlink(missing_ok=True)
        cfg.artifact(cfg.artifacts.trigger, server=True).unlink(missing_ok=True)
        return text

    monkeypatch.setattr(session_mod.Session, "_await_text", answer)


def _lock_will_not_go(monkeypatch, lock: Path) -> None:
    """A lock whose unlink refuses - a Windows share that lost its handle, a
    permission the save directory picked up. Scoped to the ONE path, so the
    staging files and the reply file this call also removes are untouched."""
    real = Path.unlink

    def refusing(self, *args, **kwargs):
        if Path(self) == lock:
            raise PermissionError(13, "Permission denied", str(lock))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refusing)


def test_the_stamp_is_written_before_the_lock_is_freed(sess, cfg, monkeypatch):
    """THE ORDER, asserted as the race it protects rather than as an ordering.

    Reversed, the two statements in `_release_capture` still both run and
    every existing test still passes: the stamp is written, the lock is
    released, the capture answers. What changes is invisible from one session
    - the unlink frees the name, and a session already polling for it takes
    the lock in that instant and reads a stamp belonging to the capture
    BEFORE this one. Its boundary wait returns 0.0 and both PNGs land in the
    same second, which is the collision this whole mechanism exists to stop,
    arrived at through the release.

    So the test does what that session would do, at the only moment it could
    matter: it tries to claim the lock from inside the stamp write. Blocked is
    the answer that means the order is right, and it is the real claim
    primitive being refused rather than a peek at the file's existence.
    """
    _publish(cfg)
    lock = cfg.artifact(cfg.artifacts.capture_lock, server=False)
    _answers_a_capture(monkeypatch, cfg)

    interloper: list[str] = []
    real_stamp = session_mod._write_stamp

    def racing(stamp, when):
        try:
            session_mod._claim_atomically(lock, "the next session")
            interloper.append("took it")
        except session_mod.SlotBusy:
            interloper.append("blocked")
        real_stamp(stamp, when)

    monkeypatch.setattr(session_mod, "_write_stamp", racing)

    sess.ask("capture", timeout=5.0)

    assert interloper == ["blocked"], (
        f"the next session {interloper} while this one was still writing its "
        "stamp - so it would wait out a second belonging to the capture before "
        "this one, and land in this one"
    )


def test_a_lock_that_will_not_go_is_reported_rather_than_raised(sess, cfg, monkeypatch):
    """A failed unlink must not eat the answer to a capture that worked.

    `lock.unlink` sat unguarded in `ask`'s `finally`, and an exception raised
    there does not join whatever is in flight - it REPLACES it. So a capture
    that took its picture, got its reply and did everything right came back to
    the caller as a PermissionError about a lock file.
    """
    _publish(cfg)
    lock = cfg.artifact(cfg.artifacts.capture_lock, server=False)
    _answers_a_capture(monkeypatch, cfg)

    # POSITIVE CONTROL FIRST, before the unlink is broken: the same call
    # answers with nothing to report, so neither assertion below can pass by
    # every capture having grown a note.
    clean = sess.ask("capture", timeout=5.0)
    assert clean.text == "PNG: C:\\x.png"
    assert clean.note is None

    _lock_will_not_go(monkeypatch, lock)
    reply = sess.ask("capture", timeout=5.0)

    assert reply.text == "PNG: C:\\x.png", (
        "the capture's own answer was replaced by its housekeeping"
    )
    assert reply.note is not None and str(lock) in reply.note, (
        f"note was {reply.note!r} - a lock that will not go is the one thing "
        "on this path a human can act on, and it went unsaid"
    )


def test_a_lock_that_will_not_go_does_not_replace_the_error_in_flight(
    sess, cfg, monkeypatch
):
    """The same guard on the other branch, and the more damaging one.

    A capture that timed out has an error worth reading - the game is not
    polling, the world is not loaded. Swapping it for a PermissionError about
    a lock sends the reader to the filesystem for a problem that is in the
    game.
    """
    _publish(cfg)
    lock = cfg.artifact(cfg.artifacts.capture_lock, server=False)

    def never(self, result, *, timeout, what, tag=None):
        # Consumed before the raise, standing in for the mod, which deletes a
        # trigger before dispatching it and so has taken this one whether or
        # not the answer ever comes back. Without it the SECOND call below
        # fails claiming the trigger - a real error, but not this one.
        cfg.artifact(cfg.artifacts.trigger, server=False).unlink(missing_ok=True)
        raise session_mod.TriggerError("no reply came")

    monkeypatch.setattr(session_mod.Session, "_await_text", never)

    # POSITIVE CONTROL, again first: the error arrives as itself while the
    # unlink still works.
    with pytest.raises(session_mod.TriggerError, match="no reply came"):
        sess.ask("capture", timeout=5.0)

    _lock_will_not_go(monkeypatch, lock)

    with pytest.raises(session_mod.TriggerError, match="no reply came"):
        sess.ask("capture", timeout=5.0)


def test_an_interrupt_in_the_boundary_wait_does_not_keep_the_lock(
    sess, cfg, monkeypatch
):
    """Ctrl-C during the boundary sleep must not leave a lock behind.

    This is the one place the lock outlives its session by DESIGN rather than
    by crash. A crash takes the process with it and the next session's
    deadline check tidies up; here the process survives, holding a name it
    will never return to, and the caller who pressed Ctrl-C has no idea they
    now own a file that blocks both sessions' captures.

    `_claim_capture` spends nearly all its wall clock inside that sleep, so
    "narrow" describes the code and not the odds.
    """
    _publish(cfg)
    lock = cfg.artifact(cfg.artifacts.capture_lock, server=False)
    stamp = cfg.artifact(cfg.artifacts.capture_stamp, server=False)

    # A capture that finished at the top of this second, so there IS a
    # boundary to wait out. Without it the sleep below is never reached and
    # this test would pass against code that releases nothing.
    session_mod._write_stamp(stamp, math.floor(time.time()))

    slept: list[float] = []
    held: list[bool] = []

    def interrupted(seconds):
        slept.append(seconds)
        held.append(lock.exists())
        raise KeyboardInterrupt

    monkeypatch.setattr(session_mod.time, "sleep", interrupted)

    with pytest.raises(KeyboardInterrupt):
        sess.ask("capture", timeout=30.0)

    assert slept and 0 < slept[0] <= session_mod.STAMP_WAIT_MAX, (
        f"the interrupt landed on some other sleep ({slept}) - the claim loop's "
        "retry, say - and not on the boundary wait this test is about"
    )
    assert held == [True], (
        "the lock was never taken, so its absence afterwards proves nothing"
    )
    assert not lock.exists(), (
        "an interrupted capture kept the lock, and the process it belongs to "
        "is still alive and will never come back for it"
    )


def test_a_capture_aimed_at_the_dedicated_server_takes_no_lock(sess, cfg, monkeypatch):
    """The `and not server` half of the predicate, which nothing covered.

    A dedicated server has no graphics device and refuses `capture` outright,
    so there is no picture to serialise. Worse than useless: the lock it would
    take is a DIFFERENT, `-server` suffixed file, so it serialises against
    nothing while still charging the caller a boundary wait and still able to
    block on itself.
    """
    _publish(cfg, server=True)
    _publish(cfg)
    _answers_a_capture(monkeypatch, cfg, text="REFUSED: capture on a server")

    client_lock = cfg.artifact(cfg.artifacts.capture_lock, server=False)
    server_lock = cfg.artifact(cfg.artifacts.capture_lock, server=True)

    claimed: list[Path] = []
    real_claim = session_mod.Session._claim_capture

    def counting(self, lock, stamp, *, timeout):
        claimed.append(lock)
        return real_claim(self, lock, stamp, timeout=timeout)

    monkeypatch.setattr(session_mod.Session, "_claim_capture", counting)

    sess.ask("capture", server=True, timeout=5.0)

    assert claimed == [], "the server side serialised against a lock nobody shares"
    assert not server_lock.exists()

    # POSITIVE CONTROL, same test: the same verb on the client side does take
    # one, so this cannot pass by the predicate having been broken outright.
    sess.ask("capture", timeout=5.0)

    assert claimed == [client_lock]


def test_a_budget_eaten_by_the_boundary_wait_leaves_no_request_behind(
    sess, cfg, monkeypatch
):
    """The boundary wait must not buy a capture nobody is serialising.

    Reproduced with ONE session and no contention at all: a stamp from a
    capture that just finished, then `ask("capture", timeout=0.4)`. The
    boundary wait ate the whole budget, `_claim_capture` handed back a 0.0
    remainder anyway, and `_claim(timeout=0.0)` wrote the request to the
    trigger and only THEN raised for having no time to wait on it. The
    `finally` released the capture lock with that request still sitting on
    the trigger - and the mod deletes a trigger before dispatching it, so the
    game goes on to serve it and Terraria writes a PNG WITH NO LOCK HELD.
    Another session can take the freed lock, wait out a stamp written before
    that PNG existed, and land in the same second: the exact collision this
    branch exists to remove, reached through the branch's own mechanism.

    The assertion that matters is the trigger one. A test that only checked
    for a raise passed on the broken code, because the broken code raised.
    """
    _publish(cfg)
    lock = cfg.artifact(cfg.artifacts.capture_lock, server=False)
    stamp = cfg.artifact(cfg.artifacts.capture_stamp, server=False)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)

    # A capture that finished at the top of this second, so the boundary wait
    # is most of a second - more than the budget below.
    session_mod._write_stamp(stamp, math.floor(time.time()))

    with pytest.raises(session_mod.TriggerError) as spent:
        sess.ask("capture", timeout=0.4)

    assert not trigger.exists(), (
        f"the trigger holds {trigger.read_text()!r} after a capture that "
        "reported failure - the game will serve it with no capture lock held, "
        "which is the unserialised capture this branch removed"
    )
    assert not lock.exists(), "the capture lock outlived the request it was taken for"

    message = str(spent.value)
    assert "NOTHING OF THIS REQUEST IS ON DISK" in message
    assert "may still answer" not in message, (
        "this borrowed `_claimed_out_of_time_message`, which promises the game "
        "may still serve a request that was never written"
    )

    # POSITIVE CONTROL, same test: with a budget that outlasts the boundary
    # wait the same call succeeds, so this cannot pass by every capture
    # having become an error.
    served = []

    def answer(self, result, *, timeout, what, tag=None):
        served.append(trigger.read_text())
        trigger.unlink(missing_ok=True)
        return "PNG: C:\\x.png"

    monkeypatch.setattr(session_mod.Session, "_await_text", answer)
    session_mod._write_stamp(stamp, math.floor(time.time()))
    reply = sess.ask("capture", timeout=5.0)

    assert reply.text == "PNG: C:\\x.png"
    assert served and "capture" in served[0]


def test_a_session_waiting_for_the_capture_lock_holds_no_trigger(
    sess, cfg, monkeypatch
):
    """The property that makes two locks safe, asserted rather than assumed.

    If `ask` claimed the trigger first and the lock second, two captures
    would deadlock: each holding what the other waits for.
    """
    _publish(cfg)
    lock = cfg.artifact(cfg.artifacts.capture_lock, server=False)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)

    session_mod._claim_atomically(lock, "held by somebody else")

    # Matched against `_capture_busy_message`'s own wording, not just
    # `TriggerError` - any early refusal (an unpublished command, a bad
    # target) raises the same exception type, and would let this test pass
    # having never reached the lock at all. Pinning the message pins the
    # test to the lock-contention path specifically.
    with pytest.raises(session_mod.TriggerError, match="another session is capturing"):
        sess.ask("capture", timeout=0.3)

    assert not trigger.exists(), (
        "a session blocked on the capture lock had already claimed the "
        "trigger - two captures in this order deadlock"
    )


def _grab_capture_lock(save_dir, results, index, inside, peak, everyone_tried):
    """One OS process trying to hold the capture lock, reporting what it saw.

    `inside` counts the processes holding the lock right now and `peak` keeps
    its maximum, so overlap is MEASURED rather than inferred from how many
    processes ever held it. A winner holds until every process has made its
    attempt (`everyone_tried`, a barrier), so the test does not depend on how
    fast the machine starts processes: under load a 0.2 s hold let a second
    process legitimately acquire after the first released, and the old count
    of holders called that a collision.
    """
    from tmodloader_mcp import session as worker_session_mod

    lock = Path(save_dir) / "biomancy-capture.lock"
    try:
        worker_session_mod._claim_atomically(lock, str(index))
    except worker_session_mod.SlotBusy:
        results.append(("blocked", index))
        everyone_tried.wait()
        return

    with inside.get_lock():
        inside.value += 1
        peak.value = max(peak.value, inside.value)
    results.append(("held", index))
    try:
        everyone_tried.wait()
    finally:
        with inside.get_lock():
            inside.value -= 1
        lock.unlink(missing_ok=True)


def test_eight_processes_contend_for_the_capture_lock_and_one_wins(tmp_path):
    """Eight real processes, not eight threads.

    The GIL can hide a race that two OS processes expose, and two OS
    processes is exactly the arrangement this feature exists for.

    No clock is involved. The winner holds the lock until all eight have
    tried, so with a working lock exactly one holds it and seven are refused
    on any machine, however loaded; with no lock, all eight are inside at
    once and `peak` says so.
    """
    procs = []
    inside = multiprocessing.Value("i", 0)
    peak = multiprocessing.Value("i", 0)
    everyone_tried = multiprocessing.Barrier(8, timeout=60)
    with multiprocessing.Manager() as manager:
        results = manager.list()
        try:
            for i in range(8):
                p = multiprocessing.Process(
                    target=_grab_capture_lock,
                    args=(str(tmp_path), results, i, inside, peak, everyone_tried),
                )
                procs.append(p)
            for p in procs:
                p.start()
            for p in procs:
                p.join(timeout=90)
        finally:
            for p in procs:
                if p.is_alive():
                    p.terminate()
                    p.join(timeout=5)

        outcomes = list(results)

    held = [i for kind, i in outcomes if kind == "held"]
    assert len(outcomes) == 8, f"a process died without reporting: {outcomes}"
    assert peak.value == 1, (
        f"{peak.value} processes held the capture lock at once - which is the "
        "collision this feature exists to prevent"
    )
    # POSITIVE CONTROL: the processes really contended. One held it and the
    # other seven were refused while it did, so the exclusion above was
    # exercised rather than passed by processes that never met.
    assert len(held) == 1, f"expected one winner and seven refusals: {outcomes}"
    assert not (tmp_path / "biomancy-capture.lock").exists()


def _hold_lock_with_deadline(save_dir, seconds_from_now, ready, done):
    """Hold the capture lock in ANOTHER process, promising to be gone at a time.

    Module-level for the same reason `_grab_capture_lock` is: a child process
    has to be able to import the target.
    """
    from tmodloader_mcp import session as worker_session_mod

    lock = Path(save_dir) / "biomancy-capture.lock"
    worker_session_mod._claim_atomically(
        lock, worker_session_mod._lock_payload(time.time() + seconds_from_now)
    )
    ready.set()
    done.wait(timeout=30)
    lock.unlink(missing_ok=True)


@pytest.mark.parametrize(
    ("seconds_from_now", "survives"),
    [(300.0, True), (-300.0, False)],
    ids=["deadline-ahead", "deadline-passed"],
)
def test_a_deadline_written_by_another_process_is_read_by_this_one(
    tmp_path, seconds_from_now, survives
):
    """The deadline crosses a process boundary intact, both ways.

    The unit tests above write the lock and read it back inside one
    interpreter, which cannot fail on the things a real pair of sessions can:
    text encoding, a write not yet flushed when the reader stats the file, a
    payload format that only round-trips because one process built both ends.
    Two sessions on one save directory is the entire case this lock exists
    for, so the rule that decides whether to break it gets tested that way.

    Both parameters age the lock PAST `CAPTURE_LOCK_STALE`, so the old rule
    would break it every time - that is the bound being overridden, and a run
    where age still decided would pass `deadline-passed` while failing
    `deadline-ahead`. It stays well inside `CAPTURE_LOCK_MAX`, because a claim
    older than the cap is one the reader is entitled to disbelieve, and this
    test is about the deadline rather than about the ceiling over it.
    """
    lock = tmp_path / "biomancy-capture.lock"
    ready = multiprocessing.Event()
    done = multiprocessing.Event()
    holder = multiprocessing.Process(
        target=_hold_lock_with_deadline,
        args=(str(tmp_path), seconds_from_now, ready, done),
    )
    holder.start()
    try:
        assert ready.wait(timeout=30), "the holder never claimed the lock"

        stale = time.time() - (session_mod.CAPTURE_LOCK_STALE + 30)
        os.utime(lock, (stale, stale))

        broke = session_mod._break_stale_lock(lock)

        if survives:
            assert broke is None, "a holder still inside its deadline was broken"
            assert lock.exists()
        else:
            assert broke is not None
            assert broke.by_deadline, "age decided this, and the deadline should have"
            assert not lock.exists()
    finally:
        done.set()
        holder.join(timeout=30)
        if holder.is_alive():
            holder.terminate()
            holder.join(timeout=5)


# ---- breaking a lock takes the lock it judged, not whatever holds the name --


def test_breaking_puts_back_a_fresh_lock_that_replaced_the_stale_one(
    tmp_path, monkeypatch
):
    """THE RECOVERY PATH'S OWN RACE. Two waiters judge one stale lock
    expired; A breaks it and immediately re-claims; B's removal then lands on
    A's brand-new, valid lock - and both sessions capture at once, the very
    same-second collision the lock exists to prevent, produced by its own
    recovery. The break is a rename now, verified against the mtime the
    judgement was made on, and a lock that turns out to be somebody else's
    fresh claim goes back where its holder believes it is."""
    lock = tmp_path / "biomancy-capture.lock"
    lock.write_text("1234\nnot-a-deadline")
    old = time.time() - 300
    os.utime(lock, (old, old))

    fresh_payload = session_mod._lock_payload(time.time() + 60.0)
    real_deadline = session_mod._lock_deadline

    def holder_swaps_between_stat_and_rename(path):
        value = real_deadline(path)
        # After this call's stat: the other waiter breaks the stale lock and
        # re-claims - a new inode, mtime NOW, sitting at the same name.
        path.unlink()
        path.write_text(fresh_payload)
        return value

    monkeypatch.setattr(
        session_mod, "_lock_deadline", holder_swaps_between_stat_and_rename
    )

    broke = session_mod._break_stale_lock(lock)

    assert broke is None, "this call claimed a break it did not perform"
    assert lock.is_file(), "the fresh lock was stolen out from under its holder"
    assert lock.read_text() == fresh_payload
    assert not list(tmp_path.glob("*.breaking")), "the rename-aside leaked"


def test_a_genuinely_stale_lock_still_breaks(tmp_path):
    """POSITIVE CONTROL for the verify: same age, nobody racing."""
    lock = tmp_path / "biomancy-capture.lock"
    lock.write_text("1234\nnot-a-deadline")
    old = time.time() - 300
    os.utime(lock, (old, old))

    broke = session_mod._break_stale_lock(lock)

    assert broke is not None and not broke.by_deadline
    assert not lock.exists()
    assert not list(tmp_path.glob("*.breaking"))


# ---- a capture claim that wins too late withdraws itself --------------------


def test_a_capture_claim_with_no_budget_left_takes_its_request_back(
    sess, cfg, monkeypatch
):
    """The out-of-time residual: `_claim` wrote the request and raised, and
    `ask`'s finally then released the lock and stamped NOW - so the game
    served the request LATER, with no lock held, in a second past the stamp.
    For a capture the claim withdraws its own request instead: nothing on
    disk, nothing unserialised."""
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)

    with pytest.raises(TriggerError, match="withdrawn"):
        sess._claim(trigger, "capture@n43n", timeout=0.05, withdraw_if_late=True)

    assert not trigger.exists(), "the request stayed behind with the lock released"


def test_an_ordinary_claim_with_no_budget_left_still_leaves_its_request(sess, cfg):
    """POSITIVE CONTROL - the asymmetry is the design. A non-capture request
    already on disk is one the game may still serve, and withdrawing it would
    be the lost update; only a capture pays the unserialised-PNG cost."""
    trigger = cfg.artifact(cfg.artifacts.trigger, server=False)

    with pytest.raises(TriggerError, match="may still answer"):
        sess._claim(trigger, "diag@n43n", timeout=0.05)

    assert trigger.exists(), "a non-capture claim was withdrawn"
    assert trigger.read_text() == "diag@n43n"


# ---- the PNG wait tolerates the writer's share lock --------------------------


def test_a_png_mid_write_under_a_share_lock_is_waited_out_not_crashed(
    sess, cfg, monkeypatch
):
    """The responder writes the drop box with FileShare.None and DrvFs
    enforces Windows share modes, so a read landing inside the write window
    is EACCES - "still being written" wearing an exception. It used to escape
    as a raw PermissionError, failing shots that completed milliseconds
    later."""
    drop = cfg.artifact(artifacts_for(cfg.mod_name, SELF).shot, server=False)
    drop.write_bytes(_png())

    denials = {"left": 2}
    real_read = Path.read_bytes

    def share_locked(self):
        if self == drop and denials["left"] > 0:
            denials["left"] -= 1
            raise PermissionError(13, "Permission denied", str(self))
        return real_read(self)

    monkeypatch.setattr(Path, "read_bytes", share_locked)

    sess._await_png(drop, timeout=5.0, what="shot PNG")

    assert denials["left"] == 0, "the reader never hit the share lock at all"


def test_a_server_request_with_a_target_is_written_to_the_servers_own_address(
    cfg, monkeypatch
):
    """The payload, not only the reply path: `diag@tst2` on the server's
    trigger is a request no server matches, and it holds the slot for good."""
    _publish(cfg, server=True)
    written = []

    def claim(trigger, payload):
        written.append((trigger, payload))
        cfg.artifact(
            artifacts_for_server(cfg.mod_name, session.port).result, server=True
        ).write_text("ok")

    monkeypatch.setattr(session_mod, "_claim_atomically", claim)
    trigger = cfg.artifact(cfg.artifacts.trigger, server=True)

    session = Session(cfg=cfg, mode="server_client", port=7810, player=SELF)
    session.ask("diag", server=True, timeout=5.0)
    session.ask("diag", server=True, target=OTHER, timeout=5.0)
    assert written == [(trigger, "diag@port7810")] * 2

    # A session with no address for its server sends the untargeted request it
    # always did, rather than one addressed to a player.
    written.clear()
    session = Session(cfg=cfg, mode="server_client", port=0, player=SELF)
    session.ask("diag", server=True, target=OTHER, timeout=5.0)
    assert written == [(trigger, "diag")]


@pytest.mark.parametrize("timeout", [-1.0, 0.0, session_mod.CLAIM_POLL / 2])
def test_a_budget_no_reply_could_fit_in_writes_nothing(sess, cfg, monkeypatch, timeout):
    """`_claim` needs CLAIM_POLL left over to wait at all, so each of these
    always ended in an error - with the request already on the trigger."""
    _publish(cfg)
    written = []

    def claim(trigger, payload):
        written.append(payload)
        cfg.artifact(artifacts_for(cfg.mod_name, SELF).result, server=False).write_text(
            "ok"
        )

    monkeypatch.setattr(session_mod, "_claim_atomically", claim)

    with pytest.raises(TriggerError, match="the request was not sent"):
        sess.ask("diag", timeout=timeout)
    assert written == []

    # POSITIVE CONTROL: the same call with a budget is sent and answered.
    assert sess.ask("diag", timeout=5.0).text == "ok"
    assert written == [f"diag@{SELF}"]
