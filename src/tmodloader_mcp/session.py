"""Launching, driving and tearing down a tModLoader session.

WHAT MAKES THIS FIDDLY

tModLoader runs as a WINDOWS process even when driven from WSL, so processes are
listed and killed through `tasklist.exe` / `taskkill.exe` rather than POSIX
signals. And a teardown must kill ONLY what this session started: a developer
usually has their own game open, and a harness that killed every tModLoader it
could find would take that with it.

The pid diff is how that is decided. It is not elegant, and the alternative —
trusting a launched handle — does not survive the launcher being a shell that
exits immediately.
"""

from __future__ import annotations

import contextlib
import math
import operator
import os
import re
import subprocess
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, NamedTuple

from . import commands as commands_mod
from . import inventory
from .commands import CommandSet
from .config import Config
from .diag import Diag
from .diag import parse as parse_diag
from .diag import sections as diag_sections
from .triggers import (
    Artifacts,
    Reply,
    TriggerError,
    artifacts_for,
    artifacts_for_server,
    compose,
    heartbeat_is_live,
    parse,
    same_address,
    server_address,
    world_is_ready,
)

#: PowerShell that returns one pid per line for every tModLoader process.
#:
#: NOT a tasklist name grep. tModLoader runs as `dotnet.exe`, so a grep for
#: "tmodloader" in the process NAME matches nothing at all - which is silent and
#: much worse than noisy: the already-running guard never fires, and teardown
#: computes an empty set and reports killing nothing AS SUCCESS, leaving orphans
#: that hold a lock on the .tmod and break the next build.
#:
#: Nor is it a grep for `dotnet.exe`, which matches Roslyn's VBCSCompiler idling
#: after any dotnet build and would report the game running while it is closed.
#: The COMMAND LINE is the only thing that distinguishes them, and only CIM
#: exposes it. Both of these are lessons the shell harness had already learned
#: and written down; this reimplemented them wrongly before reading it.
#: One line per process: the pid, a space, then the creation time as a Windows
#: FILETIME. The creation time is what pins a kill to the PROCESS rather than
#: to the number: Windows recycles pids aggressively, so a session's client
#: that died on its own could hand its pid to the developer's own hand-started
#: game, and a `stop` that matched on the number alone would taskkill it - the
#: one outcome this module's docstring promises against.
_PID_QUERY = (
    "Get-CimInstance Win32_Process -Filter \"Name='dotnet.exe'\" | "
    "Where-Object { $_.CommandLine -like '*tModLoader.dll*' } | "
    'ForEach-Object { "$($_.ProcessId) $($_.CreationDate.ToFileTimeUtc())" }'
)

#: The eight bytes every PNG begins with.
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

#: The twelve bytes every PNG ends with - an empty IEND chunk, whose CRC is
#: therefore a constant. BOTH ends are checked, and the second is the one that
#: matters: a file caught mid-write already has a perfectly valid signature, so
#: a check that read only the head would promote half a picture.
_PNG_TRAILER = b"\x00\x00\x00\x00IEND\xaeB`\x82"

#: A Windows pid: a 32-bit number, so ASCII digits, at most 10 of them. Not
#: `str.isdigit()`, which is also true for `²` and for runs longer than the
#: 4300 digits `int()` will convert - both of which `int()` refuses.
_PID = re.compile(r"[0-9]{1,10}")


def parse_pid_stamps(text: str) -> dict[int, str]:
    """Pull (pid, creation stamp) pairs out of the query's output.

    Split out so the parsing is testable without Windows. A line holding only
    a pid - the old query's format, or a process whose CreationDate could not
    be read - carries an EMPTY stamp, which `_same_process` treats as
    matching anything: an unknown creation time weakens the pin back to the
    old pid-only behaviour rather than refusing to kill what this session
    genuinely started.
    """
    stamps: dict[int, str] = {}
    for line in text.replace("\r", "").split("\n"):
        parts = line.split()
        if parts and _PID.fullmatch(parts[0]):
            stamps[int(parts[0])] = parts[1] if len(parts) > 1 else ""
    return stamps


def parse_pids(text: str) -> set[int]:
    """Just the pids, for callers that only ask WHETHER something runs."""
    return set(parse_pid_stamps(text))


def _same_process(recorded: str | None, current: str | None) -> bool:
    """Whether a pid seen now is the process this session recorded.

    True when either stamp is unknown - an old-format record, a CreationDate
    the query could not read - because the pin exists to stop a WRONG kill,
    and refusing a right one on missing metadata would leave orphans holding
    the .tmod against the next build.
    """
    if not recorded or not current:
        return True
    return recorded == current


#: Terraria has no headless singleplayer entry point. Measured, not assumed:
#: `-join -player <name> -skipselect` lands at the MAIN MENU under both
#: -savedirectory and -tmlsavedirectory, with and without a Worlds folder, and
#: regardless of which character is used.
NO_HEADLESS_SINGLEPLAYER = (
    "tModLoader cannot start a singleplayer world headlessly - `-join -player "
    "-skipselect` lands at the main menu, which is measured rather than assumed. "
    "Load a world yourself, then every other tool here will drive it: the mod "
    "polls its trigger file the same way in singleplayer as in multiplayer. "
    "This is refused rather than silently launched as something else, because a "
    "harness that quietly tested the wrong netmode is how a singleplayer-only "
    "bug shipped here before."
)

#: An EMPTY dedicated server does not tick, so the mod never polls and never
#: answers. Measured 2026-08-07 on ONE server process, changing only whether a
#: client was attached to it:
#:
#:   alone, 90s          -> no artifact anywhere on disk, while tModLoader's own
#:                          log showed the mod loaded and the world open
#:   client joins, +30s  -> the SAME process wrote its heartbeat, reporting
#:                          `polls: 1` and
#:                          `hooks-seen: PostUpdateEverything,PostUpdateWorld`
#:
#: So it is not that the mod is broken on a server. The server runs no update
#: hooks at all until somebody connects, and a mode whose readiness can never
#: arrive is worth refusing rather than waiting five minutes for.
NO_EMPTY_SERVER = (
    "a dedicated server alone never becomes ready, so this mode is refused "
    "rather than left to time out. An empty server runs no update hooks, so the "
    "mod never polls and never answers - measured by attaching a client to a "
    "server that had been silent for 90s, whose heartbeat then appeared within "
    "30s. Use `server_client`, which joins one for you. If you want a server to "
    "join yourself, start it outside this tool: what cannot be honoured here is "
    "the promise that `launch` returns something able to answer."
)


#: How long a killed process may take to leave the process table, in seconds.
#: Long enough that a slow exit is not mistaken for a refused kill, short
#: enough that a genuinely stuck process is reported while the caller is still
#: paying attention.
KILL_SETTLE = 10.0

#: How often the settle poll asks the process table again. Capped by whatever
#: is left of the settle, so a caller passing a bound shorter than this gets the
#: bound it asked for rather than one poll's worth of overshoot.
SETTLE_POLL = 0.5

#: How often a blocked claim retries for the trigger slot. Much shorter than
#: SETTLE_POLL: a slot is normally freed within one of the mod's poll ticks, so
#: this is the resolution at which "already gone" is noticed, not a settle.
CLAIM_POLL = 0.1

#: When a held capture lock stops being believable. A capture is bounded by
#: the mod's own settle window - `SettleTicks = 900`, about 15s at 60fps -
#: plus the round trip; the observed live capture took 1.2s. Four times the
#: WORST case, not the observed one, because the observed one was lucky.
CAPTURE_LOCK_STALE = 60.0

#: The most a stamp may ever delay a capture. Crossing one second boundary is
#: all the rule needs; anything longer means the stamp is wrong - a clock that
#: ran ahead, a hand-edited file - and a wrong stamp must cost a moment, not
#: an outage.
STAMP_WAIT_MAX = 1.0

#: Slop allowed past a holder's own recorded deadline before its lock may be
#: broken. SLOP, NOT SAFETY: it covers the holder's own `finally` - write the
#: stamp, unlink the lock - and the offset between the two clocks this rule
#: compares. It does NOT make an early break safe; that is what the deadline
#: itself is for.
#:
#: MEASURED 2026-08-15 on this DrvFs save directory, rather than guessed: a
#: file written at `time.time()` lands with an mtime 0.446-0.463s AHEAD of it,
#: five writes running, and two writes 10ms apart differ by 19ms. So the
#: resolution is fine, and the skew is one-directional and small - `age` reads
#: about half a second YOUNGER than the truth, which errs toward keeping a
#: lock rather than breaking it. Two seconds leaves roughly 4x headroom over
#: the skew actually observed.
CAPTURE_LOCK_GRACE = 2.0

#: The longest a holder's own recorded deadline is believed. Ten minutes is
#: far past any capture anybody has run - the slowest observed was 8s under
#: contention - and it is a BACKSTOP rather than the rule: without it a lock
#: claimed while the clock was running ahead records a budget nobody meant,
#: and nothing would ever break it. That trades this feature's bounded
#: failure, a collision, for an unbounded one: captures wedged for both
#: sessions until somebody deletes a file by hand. Capped for the same reason
#: STAMP_WAIT_MAX is capped, and the reasoning there is worth reading twice -
#: a wrong value in a shared file must cost a moment, not an outage.
CAPTURE_LOCK_MAX = 600.0


class SessionError(RuntimeError):
    """The game could not be launched, reached, or shut down."""


class SlotBusy(RuntimeError):
    """Another request already holds the name being claimed.

    Not an error the caller sees. Both callers catch it and wait, because a
    slot held by a request the game is about to consume is a normal,
    sub-second condition rather than a fault.

    Named for the SLOT rather than the trigger because there are two: the
    trigger a request is written to, and the capture lock that keeps two
    captures out of one wall-clock second.
    """


def _refuse_nan(error: type[RuntimeError], **bounds: float) -> None:
    """Refuse a NaN time bound before anything is written, spawned or killed.

    Every wait in this module ends on `remaining <= 0` or `now < deadline`,
    and NaN compares false against everything. So a NaN bound is not a short
    or a long wait but a broken one: a claim on a busy slot slept forever,
    `stop` polled a survivor forever, a free slot took the request and then
    failed for having "no time left", and `launch` spawned a game only to kill
    it. It reaches here from MCP, whose float parsing accepts `NaN` and
    `"nan"`. Infinity is NOT refused: "wait as long as it takes" is a
    meaning a caller can have, and NaN has none.

    `error` is the entry point's own type - `TriggerError` for the driving
    calls, `SessionError` for the lifecycle ones - so a caller catching what
    the function already raises catches this too.
    """
    for name, value in bounds.items():
        if math.isnan(value):
            raise error(
                f"`{name}` is NaN, which is not a number of seconds: no wait "
                "can ever end against it. Nothing was written, started or "
                "killed. Pass a number."
            )


def _pid_table(cfg: Config) -> dict[int, str] | None:
    """Every tModLoader pid Windows currently reports, with creation stamps -
    or None when the QUERY broke, which is a different answer from "none".

    None matters because an empty set is ambiguous by nature, and treating a
    broken query as an empty one is how `stop` once became a no-op reported
    as success: aimed at nothing, killing nothing, releasing a session that
    left a running game owned by nobody. `parse_pids`'s old docstring said
    callers that need to tell those apart must have a positive control; this
    IS that control, moved to where every caller gets it.
    """
    try:
        done = subprocess.run(
            [str(cfg.powershell), "-NoProfile", "-Command", _PID_QUERY],
            # Not the server's stdin: that is the JSON-RPC channel, and every
            # byte the child reads from it is a request the server never sees.
            stdin=subprocess.DEVNULL,
            capture_output=True,
            # A localised Windows writes its errors in the console's code page,
            # not UTF-8, and a failed query must reach the exit-code check
            # below rather than die as a codec error. The pids and stamps are
            # ASCII, which this cannot damage.
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    # An empty pid list is a legitimate answer (no game running), but only
    # from a query that RAN. PowerShell exits non-zero when the pipeline
    # itself failed, and parsing that as "no games" is the silent no-op above.
    if done.returncode != 0:
        return None

    return parse_pid_stamps(done.stdout)


def _tml_pids(cfg: Config) -> set[int]:
    """Every tModLoader pid, or a refusal naming the broken query.

    Raises rather than returning empty on failure, because every caller of
    THIS form goes on to act on the answer - refuse a launch, kill a pid,
    copy a save - and acting on "no games" when the truth is "no answer" is
    worse than stopping: see `_pid_table`.
    """
    table = _pid_table(cfg)
    if table is None:
        raise SessionError(
            "the tModLoader process query failed, so whether a game is "
            "running is unknown. Nothing was acted on. Check that "
            "powershell.exe is reachable from this environment and retry."
        )
    return set(table)


def _tml_pids_or_empty(cfg: Config) -> set[int]:
    """The tolerant form, for cleanup paths already handling a worse failure.

    A launch that failed is being unwound when this runs; raising here would
    REPLACE the error that explains why. The cost is bounded: at worst the
    unwind kills nothing, which is exactly what the strict form's raise would
    have done, minus the shadowed diagnosis.
    """
    return set(_pid_table(cfg) or {})


def _next_capture_index(drop: Path) -> int:
    """The next free capture number in the directory the drop box lives in.

    Asked of the filesystem because the filesystem is what the answer has to be
    true about. Anything held in memory is scoped to one session and cannot
    know what an earlier one already wrote there.
    """
    pattern = re.compile(rf"{re.escape(drop.stem)}-(\d+)-.*")

    highest = 0
    for existing in drop.parent.glob(f"{drop.stem}-*{drop.suffix}"):
        found = pattern.fullmatch(existing.stem)
        if found:
            highest = max(highest, int(found.group(1)))

    return highest + 1


def _claim_atomically(path: Path, text: str) -> None:
    """Put `text` at `path` without `path` ever holding a fragment of it, and
    ONLY IF NOBODY ELSE HAS IT.

    The game POLLS the trigger path, so a write in place is readable by it
    half-finished, and a truncated command word is not an error on that side:
    `DevCommands.Parse` maps anything it does not recognise to Unknown and does
    nothing at all. The harness then waits out its timeout for a reply to a
    request that was thrown away, and reports a hang.

    Staged under a name nothing watches and linked into place, so the polled
    name only ever refers to a finished payload. The staging file is a sibling
    deliberately: a hard link only works within one filesystem, and the save
    directory is on /mnt/c while a temp dir would not be.

    THE STAGING NAME IS UNIQUE PER WRITE, and it has to be. It used to be
    `<path>.staging` - one name, derived from the polled path, which every
    client shares BY DESIGN. So two requests in flight at once shared one
    staging file: the last write won its contents, the first rename carried
    them, and the second rename raised `FileNotFoundError` having already lost
    its payload. One request silently replaced by another's - a lost update, in
    the one place this project exists to make unambiguous.

    Found by firing two captures at once, which is a thing this project could
    not produce until two clients could run at once. Per-write rather than
    per-session, because two threads driving one session collide identically
    and a per-player name would fix only the case that happened to be found.

    THE CLAIM IS THE POINT, and it is free. `os.replace` succeeded whatever was
    already there, so two sessions sharing this path meant the second silently
    replaced the first: measured as one capture answering in 1.2s while the
    other timed out at 120s having never had a request on disk. `os.link` is
    atomic in exactly the same way and refuses an occupied name, so exclusivity
    costs no second file to keep consistent with this one.
    """
    staged = path.with_name(f"{path.name}.{uuid.uuid4().hex[:12]}.staging")
    try:
        # UTF-8 by name, not by locale: the C# side reads these bytes as
        # UTF-8, and `write_text`'s default is whatever the environment says.
        # On WSL those coincide; a non-UTF-8 locale plus a non-ASCII target
        # would compose a request no client's comparison ever matches - a
        # wedged slot with nothing visibly wrong in it.
        staged.write_text(text, encoding="utf-8")
        try:
            os.link(staged, path)
        except FileExistsError as taken:
            raise SlotBusy(str(path)) from taken
    finally:
        # `os.replace` consumed the staging name; `os.link` leaves it as a
        # second name for the same inode, so this is now the ordinary path
        # rather than only the failure path.
        staged.unlink(missing_ok=True)


def _pending_payload(trigger: Path) -> str | None:
    """What the trigger holds, or None if there is nothing there.

    None means "no such file", and only that: a request some client is waiting
    on an answer to is exactly what it is not.

    READ THE WAY THE MOD READS, which is what `errors="replace"` is doing here
    and it is not error tolerance. `_is_ours_to_clear` treats an unreadable
    payload as this session's to delete, justified entirely by "the mod cannot
    read it either, so no client will ever consume it" - and the mod's
    `File.ReadAllText` does not have this side's failure mode. It never throws
    on bad UTF-8; it substitutes U+FFFD and parses what is left. Bytes that
    are invalid only inside the VERB therefore still yield a clean target over
    there. Giving up on them here would call another client's live request
    ours and delete it. Substituting the same way they do is what makes the
    two sides reach the same verdict on the same bytes.
    """
    try:
        return trigger.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _will_capture(payload: str) -> bool:
    """Whether this payload makes the game take a picture.

    Asked of `parse` rather than of the string, because the answer is the
    mod's and `parse` is this side's model of the mod's parser. Two rules
    come free that a string comparison would get wrong: a bare payload IS a
    capture (`DevResponder.cs:429` - the behaviour predates commands), and a
    malformed one is not, since `DevCommands.Parse` maps what it cannot read
    to Unknown and does nothing at all.
    """
    request = parse(payload)
    return request is not None and request.command == "capture"


class Broken(NamedTuple):
    """A lock this call removed: how old it was, and which rule said so."""

    age: float
    #: True when the holder's own recorded deadline had passed. False when the
    #: lock said nothing readable and `CAPTURE_LOCK_STALE` decided instead -
    #: a materially weaker claim, and the caller tells them apart in the note
    #: because "your picture waited on a guess" and "the last holder promised
    #: to be gone and was not" send a reader to different places.
    by_deadline: bool


def _break_stale_lock(lock: Path) -> Broken | None:
    """Remove a capture lock no live capture could still be holding, and say
    how old it was and why. `None` when nothing was broken.

    THE HOLDER'S OWN DEADLINE IS THE BOUND, and age is the fallback for a
    holder that did not record one. Age alone was a guess in both directions:
    it broke a live capture whose caller had legitimately asked for longer
    than 60s - reachable straight from `trigger`'s own advice about large
    worlds - and it made a dead capture with a five-second timeout wedge the
    other session for a full minute. A deadline the holder wrote itself is
    true by construction, because `ask` spends one budget across all three of
    its waits and cannot outlive it.

    Breaking wrongly costs a collision, which is exactly what shipped in
    0.3.0; breaking the TRIGGER claim wrongly destroys a request somebody is
    waiting on. That asymmetry is why this rule exists here and must not be
    carried over there.

    THE RETURN IS "DID THIS CALL REMOVE IT", not merely "was it stale". The
    holder may release between the stat and the removal - a race this function
    WINS by doing nothing further - so the removal's own outcome decides the
    answer, not just the stat that preceded it.

    THE REMOVAL IS A RENAME, VERIFIED, AND ONLY THEN A DELETE - not a bare
    unlink, because unlink-by-name breaks whatever holds the name NOW rather
    than the lock this call judged. Two waiters both stat one stale lock and
    both decide "expired"; A unlinks and immediately re-claims; B's unlink
    then removes A's brand-new, valid lock, and both sessions capture at once
    - the very same-second collision the lock exists to prevent, produced by
    its own recovery path. The rename takes exactly the inode that was at the
    name, atomically; the mtime check then answers "is this the lock I
    judged", which a fresh claim can never pass, its mtime being now and the
    judgement requiring old.

    One residual, documented rather than closed: when the verify says "not
    mine" the fresh lock is put back with `os.link`, which refuses an
    occupied name - and if a third session claimed the freed name in that
    same instant, the fresh lock cannot go back without clobbering theirs.
    That interleaving needs a stale lock, three contenders and sub-millisecond
    timing, and costs the bounded failure - one collision - which is the
    price this mechanism already accepts everywhere else.
    """
    try:
        judged = lock.stat().st_mtime
    except OSError:
        return None

    age = time.time() - judged
    deadline = _lock_deadline(lock)
    if deadline is None:
        expired = age > CAPTURE_LOCK_STALE
    else:
        # CAPPED AGAINST THE LOCK'S OWN AGE, for the reason STAMP_WAIT_MAX is
        # capped. The comparison itself needs no cap - both deadlines are
        # written by harness processes on one kernel, reading one clock. What
        # needs one is a deadline that is simply WRONG: claimed while the
        # clock ran ahead, or edited by hand. Uncapped, such a lock is
        # protected for as long as the error lasts and captures wedge for both
        # sessions until somebody deletes a file - trading this mechanism's
        # bounded failure, a collision, for an unbounded one. The cap is
        # anchored to the mtime rather than to now, because an anchor that
        # moves with the reader can always be outrun. The mtime is the one
        # already read above, NOT a second stat: the holder can release
        # between the two, and the second stat's FileNotFoundError escaped
        # this function as a raw exception on the exact race it documents
        # itself winning.
        expired = time.time() > (
            min(deadline, judged + CAPTURE_LOCK_MAX) + CAPTURE_LOCK_GRACE
        )

    if not expired:
        return None

    condemned = lock.with_name(f"{lock.name}.{uuid.uuid4().hex[:12]}.breaking")
    try:
        lock.rename(condemned)
    except OSError:
        # Gone already (the holder released, or another breaker won), or some
        # other failure - either way this call did not perform the break, so
        # it does not get to claim one. `_claim_capture`'s retry is
        # unaffected: retrying is correct on both branches.
        return None

    try:
        held = condemned.stat().st_mtime
    except OSError:
        held = None

    if held is not None and held != judged:
        # Not the lock this call judged: somebody else broke the stale one and
        # re-claimed between the stat and the rename. Put the fresh lock back
        # where its holder believes it is - link refuses an occupied name, so
        # a put-back can never clobber a newer claim (the residual above).
        with contextlib.suppress(OSError):
            os.link(condemned, lock)
        condemned.unlink(missing_ok=True)
        return None

    condemned.unlink(missing_ok=True)
    return Broken(age=age, by_deadline=deadline is not None)


def _lock_payload(deadline: float) -> str:
    """What a capture lock holds: who took it, and when they promise to be gone.

    The pid is a breadcrumb - nothing reads it, and a developer staring at a
    wedged directory wants to know which process to look for. The deadline is
    load-bearing: it is what lets the NEXT session decide whether this holder
    can still be alive, instead of guessing from age.

    WALL CLOCK, not `time.monotonic()`, and the reason is the reader. A
    monotonic value means nothing to a process that did not start the clock,
    and the two other things anyone compares against this file - the stamp and
    the lock's own mtime - are already wall clock. One protocol file with two
    clocks in it is a trap for whoever reads it next.
    """
    return f"{os.getpid()}\n{deadline:.6f}"


def _lock_deadline(lock: Path) -> float | None:
    """When the holder said it would be gone, or None if it did not say.

    NEVER RAISES, for the same reason `_pending_payload` reads with
    `errors="replace"`: this file is read by a process that did not write it,
    and every way it can be wrong - absent, empty, truncated mid-write, hand
    edited, written by an older version that stored only a pid - has to arrive
    as "no deadline here" rather than as an exception on a path whose whole
    job is deciding whether somebody else is alive.

    A deadline that cannot be read is not an error, it is the OLD contract:
    the caller falls back to `CAPTURE_LOCK_STALE`.
    """
    try:
        lines = lock.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None

    if len(lines) < 2:
        return None

    try:
        deadline = float(lines[1])
    except ValueError:
        return None

    # A NaN compares false against everything, so it would neither break a
    # lock nor protect one - it would silently disable the bound. Infinity is
    # worse: it protects the lock forever. Both are reachable from `float()`
    # on text somebody wrote by hand, so neither counts as a deadline.
    if not math.isfinite(deadline):
        return None

    return deadline


def _write_stamp(stamp: Path, when: float) -> None:
    """Record when a capture's reply arrived, for whoever captures next.

    Best effort on purpose: a stamp that cannot be written costs a possible
    collision, and raising here would cost a capture that already succeeded.
    """
    with contextlib.suppress(OSError):
        stamp.write_text(f"{when:.6f}", encoding="utf-8")


def _release_capture(lock: Path, stamp: Path, *, when: float) -> OSError | None:
    """Give up a held capture lock, and say so if the lock would not go.

    THE ORDER IS THE PROTOCOL, not a reading preference. The stamp is written
    BEFORE the lock is unlinked, and reversing the two statements is a silent
    hole rather than a slower path: the unlink frees the name, a session
    already polling for it claims it in the same breath, and `_stamp_wait`
    then reads whatever the PREVIOUS capture left behind - a second that
    passed long ago - so the boundary wait returns 0.0 and both captures land
    in one second. That is this feature's entire failure mode, reached through
    the release rather than through the claim, and nothing about how the two
    statements look says which order they belong in.

    THE UNLINK'S FAILURE IS RETURNED, NOT RAISED, because the only caller runs
    this from a `finally`. An OSError escaping from there REPLACES whatever
    the caller was about to receive: the reply to a capture that worked, or
    the exception explaining one that did not. Trading the answer for the
    housekeeping is the wrong way round in both directions - and the lock left
    behind is bounded anyway, since it carries its holder's own deadline and
    the next session breaks it on that.

    Not swallowed either. The caller folds it into the note, because a lock
    that will not go is the one thing on this path a human can act on: until
    its deadline passes, every capture from either session waits on it.
    """
    _write_stamp(stamp, when)
    try:
        lock.unlink(missing_ok=True)
    except OSError as stuck:
        return stuck
    return None


def _stamp_wait(stamp: Path, *, now: float) -> float:
    """How long to wait before capturing, so as not to land in the stamped
    second.

    `now` is passed in rather than read here so the boundary arithmetic can
    be tested without sleeping through it.

    ZERO IS THE DEFAULT ANSWER for everything doubtful - no stamp, an
    unreadable one, one that does not parse, one whose second has passed.
    This is an optimisation for a case that has to be observed to matter, and
    it is never a reason to refuse or to stall.

    A STATED ASSUMPTION rather than a guarantee: the second being missed is
    TERRARIA's - a Windows process reading Windows wall clock - while `now`
    is WSL's. Waiting to the next `time.time()` boundary crosses a Windows
    second boundary only insofar as the two clocks' fractional offsets align,
    and that alignment is unmeasured (the ~0.45s figure in
    CAPTURE_LOCK_GRACE is DrvFs MTIME skew, a different clock again). A
    fractional offset shrinks the wait this buys; the miss costs one
    collision, the bounded failure this whole mechanism accepts, so the
    guarantee is probabilistic and is priced accordingly.
    """
    try:
        recorded = float(stamp.read_text(encoding="utf-8", errors="replace").strip())
    except (OSError, ValueError):
        return 0.0

    # `float()` PARSES `nan` and `inf` (and rounds `1e400` to inf), and
    # `math.floor` then raises on both - ValueError and OverflowError - out of
    # the capture path, so one such value in this SHARED file failed every
    # capture from either session until somebody deleted it. Doubtful, so
    # zero, the same verdict `_lock_deadline` reaches on the same text.
    if not math.isfinite(recorded):
        return 0.0

    remaining = (math.floor(recorded) + 1) - now
    if remaining <= 0:
        return 0.0
    return min(remaining, STAMP_WAIT_MAX)


def _is_ours_to_clear(payload: str | None, *, addressee: str | None) -> bool:
    """Whether a trigger holding `payload` is this session's to delete.

    THE SHARED SLOT IS NOT THIS SESSION'S PROPERTY. One trigger file is polled
    by every client sharing a save directory - deliberately, because seeing a
    request is how a client learns one is aimed at somebody else - so deleting
    it wholesale is the same lost update `_claim_atomically` exists to prevent,
    committed by the housekeeping rather than by the write. `launch` and `stop`
    both did exactly that, which meant one developer starting a game destroyed
    the other's in-flight request while their game was still polling for it.

    The rule is the mod's own, and stating it identically on both sides is the
    point: `DevResponder` leaves a request it is not addressed by exactly where
    it is, so the intended client finds it on its own next poll. This side
    leaves alone precisely what that client would still collect.

    AN UNREADABLE OR MALFORMED PAYLOAD IS OURS, and that is not a shortcut. The
    mod's parser will not get a target out of it either, so no client will ever
    consume it - and a request nobody can consume, sitting in a slot that holds
    one request, wedges that slot for everybody. Same for one carrying no
    address: it belongs to whoever polls first, and this session is a whoever.

    Compared by `same_address`, the mod's own case-insensitive rule - `n43n` and
    `N43N` are one client, however it was typed, and `Straße` and `STRASSE` are
    two.

    THE ADDRESS IS THE ONLY SIGNAL, and `addressee` is whatever this side is
    addressed by on the trigger being examined - a character name on the
    client's, a `port7810` address on the dedicated server's. It used to be
    called `player`, and that name was the bound: two sessions each driving
    their own DEDICATED SERVER out of one save directory wrote unaddressed
    requests to the server-side trigger and were indistinguishable here, so
    either session's `launch` or `stop` destroyed the other's in-flight
    request. A server has an address now, so both sides separate by the same
    rule.
    """
    if payload is None:
        return True
    request = parse(payload)
    if request is None or request.target is None:
        return True
    return addressee is not None and same_address(request.target, addressee)


def _release_trigger(cfg: Config, *, player: str | None, port: int | None) -> None:
    """Give up the shared trigger on both sides, where it is ours to give up.

    Called instead of unlinking it, by everything that used to unlink it. See
    `_is_ours_to_clear` for which of the two cases each side falls into.

    EACH SIDE IS ASKED ABOUT ITS OWN ADDRESS. Passing the player for both would
    make every server-side request unclaimable - a `port7810` target matching
    no character name - so this session would leave its OWN pending server
    request behind on every launch, which is the opposite failure to the one
    the address was added to fix.

    WITHDRAWN BY RENAME, RE-CHECKED, ONLY THEN DELETED. The plain shape -
    read, decide, unlink - has a window between the decision and the unlink
    in which the game can consume the request and ANOTHER session claim the
    slot, so the unlink lands on a fresh request that was never this
    session's: the lost update `_claim_atomically` exists to prevent,
    reintroduced by the cleanup. The rename takes exactly one inode
    atomically; re-reading the RENAMED file re-asks the ownership question of
    the thing actually taken, and one that turns out to be somebody else's
    goes back via `os.link`, which refuses an occupied name rather than
    clobbering a newer claim. Same shape, same residual, and same bounded
    cost as `_break_stale_lock`'s put-back.
    """
    addressees = {False: player, True: server_address(port)}
    for server in (False, True):
        trigger = cfg.artifact(cfg.artifacts.trigger, server=server)
        if not _is_ours_to_clear(
            _pending_payload(trigger), addressee=addressees[server]
        ):
            continue

        condemned = trigger.with_name(
            f"{trigger.name}.{uuid.uuid4().hex[:12]}.releasing"
        )
        try:
            trigger.rename(condemned)
        except OSError:
            # Gone already - consumed by the game, or the other session's
            # cleanup won. Either way there is nothing left to release.
            continue

        if not _is_ours_to_clear(
            _pending_payload(condemned), addressee=addressees[server]
        ):
            with contextlib.suppress(OSError):
                os.link(condemned, trigger)

        condemned.unlink(missing_ok=True)


#: The orderings, keyed as a caller writes them.
_ORDERINGS = {
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
}

#: Every comparison `wait_until` understands, in the order a refusal lists them.
OPERATORS = ("==", "!=", "<", "<=", ">", ">=", "contains", "changed")

#: How a caller spells a boolean. `diag` hands booleans back as bools - see the
#: `_BOOLEAN` note there for why they are not left as text - so a value arriving
#: over MCP as a string has to come back the same way it went in.
_BOOLEAN_WORDS = {"true": True, "false": False}

#: How a caller spells the mod's absence markers, which `diag` turns into None.
#: `NONE`, `N/A (never sent to clients)` and `N/A (no local player)` are all one
#: state by the time they get here, so there is one spelling for it.
_ABSENT_WORDS = frozenset({"none", "null"})

#: Distinguishes "no reading yet" from a reading of None, which is a real value
#: the mod writes deliberately.
_UNREAD = object()


@dataclass(frozen=True)
class Watch:
    """What a `wait_until` saw, whether or not it got what it waited for.

    `last` is the reason this is a record rather than a bool. A wait that
    reports only "timed out" makes the caller take another diag to find out
    why - against a state that has moved on since, so the reading that explains
    the timeout is precisely the one they can no longer get.
    """

    matched: bool
    elapsed: float
    polls: int
    last: Any
    #: Set only when the LAST poll was cut off by the budget rather than
    #: answered. Without it that case is indistinguishable from a condition
    #: that simply did not come true, which is a game not responding wearing
    #: the disguise of a game that is.
    note: str | None = None


def _check_comparison(op: str, value: str | None) -> None:
    """Refuse a request no state of the game could satisfy, before asking it.

    Both of these used to be expressible and would have run the whole clock
    out, and a timeout blames the game: it sends the reader to look at a game
    that was never asked anything it could answer.
    """
    if op not in OPERATORS:
        raise TriggerError(
            f"{op!r} is not a comparison this understands. The operators are "
            f"{', '.join(OPERATORS)}."
        )

    if op == "changed":
        if value is not None:
            raise TriggerError(
                "`changed` takes no value - it baselines on its first reading "
                f"and fires when a later one differs. {value!r} reads as "
                '"changed to", which is `==` and can be asked directly.'
            )
    elif value is None:
        raise TriggerError(f"`{op}` needs a value to compare the field against")


def _unknown_field_message(field: str, fields: dict[str, Any], *, server: bool) -> str:
    """Name the fields that DO exist, which is what makes this actionable.

    A misspelled field is the commonest reason a wait never matches, and the
    real names are right there in the dump that was just read - so a refusal
    that withheld them would send the reader to take the diag by hand that this
    call already took.

    `server` is the side the caller ASKED, not one guessed from the dump: a
    client's dump carries a `side` line too, so its presence named the server
    for every client misspelling.
    """
    return (
        f"the {'server' if server else 'client'} reports no field named "
        f"{field!r}, so no amount of waiting will produce one. It reports: "
        f"{', '.join(sorted(fields))}. Indented list bodies (`records`) are not "
        "fields and cannot be waited on."
    )


def _satisfied(field: str, live: Any, op: str, value: str) -> bool:
    """Does this reading satisfy the comparison, and could it ever?

    THE LINE BETWEEN FALSE AND A REFUSAL is the whole of this function. A
    composite string will never become an integer, so ordering one is refused.
    An ABSENCE is different in kind - `strain-readout: NONE` is the mod saying
    "nothing showing right now", and the next poll may well show something - so
    that is a plain False and the wait goes round again. Refusing it would make
    this useless for the wait it is most obviously for.
    """
    if op in _ORDERINGS:
        if live is None:
            return False
        if isinstance(live, bool) or not isinstance(live, int):
            raise TriggerError(
                f"{field!r} cannot be ordered: it reads {live!r}, which is not a "
                f"count. `{op}` needs a number, and this field will not become "
                "one - use `contains` for a composite line, or `==` for a "
                "boolean or a name."
            )
        return _ORDERINGS[op](live, _as_number(field, value))

    if op == "contains":
        if live is None:
            return False
        if not isinstance(live, str):
            raise TriggerError(
                f"{field!r} cannot be searched for text: it reads {live!r}. "
                "`contains` is for the composite lines the mod writes whole - "
                "use `==` or an ordering for a count."
            )
        return value in live

    equal = _equals(field, live, value)
    return equal if op == "==" else not equal


def _as_number(field: str, value: str) -> int:
    try:
        return int(value)
    except ValueError:
        raise TriggerError(
            f"{value!r} is not a number, so it cannot be compared against the "
            f"count {field!r}"
        ) from None


def _equals(field: str, live: Any, value: str) -> bool:
    """Compare against the reading's OWN type, not against its text.

    `diag` types its values on purpose: a counter comes back as an int and a
    heartbeat flag as a bool, because `"10" < "9"` and the truthiness of
    `"False"` are the two bugs that typing removed. Comparing as text here
    would reintroduce both at the last possible moment, in the one place
    nothing downstream can catch it.
    """
    if live is None:
        return value.casefold() in _ABSENT_WORDS

    if isinstance(live, bool):
        want = _BOOLEAN_WORDS.get(value.casefold())
        if want is None:
            raise TriggerError(
                f"{field!r} is a flag reading {str(live).lower()!r}, and "
                f"{value!r} is neither `true` nor `false`"
            )
        return live is want

    if isinstance(live, int):
        return live == _as_number(field, value)

    return live == value


@dataclass
class Session:
    """One driven game. Holds the pids it started so teardown can be surgical."""

    cfg: Config
    mode: str
    port: int
    player: str
    #: The world this session actually loaded, RESOLVED - the caller's argument
    #: if they gave one, and `cfg.world_win` if they did not. Storing the raw
    #: argument would record `None` for the commonest case and lose which world
    #: is running, which is the thing worth knowing.
    #:
    #: Kept because `launch` took `world`, used it, and forgot it. `status`
    #: could therefore report the mode, port and player of a session while
    #: staying silent about the only field that says WHICH WORLD - and anything
    #: relaunching from a session's own parameters would quietly substitute the
    #: configured default for the world that was asked for.
    world: str | None = None
    started: set[int] = field(default_factory=set)
    #: Creation stamps for `started`, as {pid: FILETIME string}, recorded at
    #: adoption. What lets `stop` tell "the pid this session started" from
    #: "the same number, recycled onto somebody else's game" - see _PID_QUERY.
    #: A pid with no stamp here matches anything, which is the old behaviour.
    stamps: dict[int, str] = field(default_factory=dict)
    #: Characters brought in by `join`, in the order they arrived. NOT
    #: including `player`, which is this session's own and came up with
    #: `launch` - the two are different things to a reader, and folding them
    #: together would lose which client the session was started for.
    #:
    #: Names rather than pids because a name is what a caller addresses. The
    #: pids go into `started`, where `stop` already looks, so teardown needs
    #: no knowledge of this at all.
    joined: list[str] = field(default_factory=list)

    # ---- artifacts -------------------------------------------------------

    def path(self, name: str, *, server: bool) -> Path:
        return self.cfg.artifact(name, server=server)

    @property
    def artifacts(self) -> Artifacts:
        """This session's names, carrying its player.

        `cfg.artifacts` has no player and stays the right answer for the
        dedicated server and for anything reading off disk without a session.
        """
        return artifacts_for(self.cfg.mod_name, self.player)

    @property
    def address(self) -> str | None:
        """What this session's dedicated server answers to, or None.

        The client side's equivalent is `self.player`, which is required and
        cannot be absent; this can be, and only because a `Session` may carry a
        port for a mode that has no server at all.
        """
        return server_address(self.port)

    @property
    def clients(self) -> tuple[str, ...]:
        """Every character this session runs a client for: its own, then `joined`."""
        return (self.player, *self.joined)

    def _names(self, server: bool, player: str | None = None) -> Artifacts:
        """Per-addressee names: the client's player token, the server's address.

        THE SERVER USED TO GET UNSUFFIXED NAMES, on the grounds that it has no
        player and a token would rename files under names nothing reads. True
        of a PLAYER token and false of the conclusion: two sessions each
        driving their own server out of one save directory wrote every answer -
        result, diag, heartbeat - to one set of filenames, so each read the
        other's. That is the collision per-player naming removed for clients,
        surviving on the axis nothing had covered. The server's address does
        the same job here.

        Only the answers take it. The trigger, the command list and the two
        capture files stay shared, which `Artifacts` gets right for free: the
        token is applied by `_named`, and those four names do not go through it.

        `player` IS THE ADDRESSEE, and defaults to this session's own. That
        distinction is the whole of a live failure: an answer is written by the
        client the request NAMED, under ITS token, so the path to wait at is a
        function of who was addressed rather than of who asked. This used to
        read `self.player` unconditionally, so `diag(target='somebody else')`
        waited out its full timeout at a filename that client never touches -
        while the answer sat on disk beside it, correct and unread. The
        session's player is only the DEFAULT addressee.

        It worked before answers were per-player, and that is the uncomfortable
        part: every client wrote one shared reply file, so addressing worked
        BECAUSE answers were ambiguous. Removing the ambiguity is what broke it.

        A TARGET NAMING THIS SESSION'S OWN PLAYER RESOLVES TO ITS SPELLING,
        whatever case it was typed in. The mod compares a target to its own
        name case-insensitively and then writes under its OWN name, while the
        token's four hex characters are the MD5 of the ORIGINAL bytes - so
        `n43n` and `N43N` are one client and two filenames. Keying the wait to
        the target as typed would have made `diag(target='N43N')` time out
        against a client answering perfectly: the very failure this fix exists
        to remove, one case-fold away from it.

        For any OTHER player there is no canonical spelling to resolve to - the
        only account of that client's name is the client's own - so the target
        must match the character name exactly. Inherent rather than an
        oversight: the digest distinguishes names that differ ONLY by case,
        which is the point of digesting the original bytes.
        """
        if server:
            # `target` is ignored here on purpose, the way it always was: a
            # server-side request is addressed to THE server this session
            # launched and to nothing else, so there is no other addressee whose
            # files this could mean.
            return artifacts_for_server(self.cfg.mod_name, self.port)

        if player is None or same_address(player, self.player):
            player = self.player

        return artifacts_for(self.cfg.mod_name, player)

    def commands(self, *, server: bool = False) -> CommandSet:
        """What this side's mod says it serves.

        Read fresh rather than cached at launch. A mod reload republishes the
        list, and a set remembered from before one would describe a responder
        that no longer exists — the same staleness the heartbeat has, where the
        file outlives what wrote it. It is one small file; re-reading costs less
        than being wrong about it.

        Raises `CommandsMissing` when nothing published one, which is a
        different answer from a timeout: nothing is on its way.
        """
        return commands_mod.read(self.path(self.cfg.artifacts.commands, server=server))

    # ---- driving ---------------------------------------------------------

    def _busy_message(self, trigger: Path, timeout: float) -> str:
        """Why a claim gave up, describing ONLY what is observable.

        The caller's own request is fine and so is the game, so a timeout that
        described either would send them to check the two things that are not
        wrong.

        IT USED TO SAY "Another session's request is pending", WHICH IS AN
        OWNERSHIP CLAIM THIS SIDE NEVER CHECKED. Nothing validates that an
        addressed target names a live client, and the mod deliberately leaves a
        request it is not addressed by exactly where it is - so a typo'd
        `target`, or a client that has not loaded a character (its name is
        empty, so it matches no target), parks a request no client will ever
        consume. Every later call from BOTH sessions then failed with that
        sentence, which about the caller's own typo names the wrong culprit and
        sends them looking for a session that may not exist. Under `os.replace`
        the next request simply flattened it; the claim removed that accident,
        and this message is where the missing remedy is handed back.

        So: the payload, its age, and - when it is addressed to something this
        session answers for - that it is theirs and how to be rid of it. That
        case is the self-inflicted one and the only one this side can be sure
        about.

        EVERY ADDRESS OF THIS SESSION'S IS CHECKED: its player, the clients it
        joined, and its server. Only the player was, which was right while a
        server-side request could not carry an address at all; now that it can,
        checking the player alone would send somebody hunting another session
        over a request their own server left on its own trigger.
        """
        try:
            pending = trigger.read_text(encoding="utf-8", errors="replace").strip()
            age = time.time() - trigger.stat().st_mtime
            held = f"{pending!r}, {age:.0f}s old"
        except OSError:
            pending = None
            held = "a request that vanished while it was being read"

        request = parse(pending) if pending is not None else None
        mine = None
        if request is not None and request.target is not None:
            for what, address in (
                ("player", self.player),
                *(("joined client", name) for name in self.joined),
                ("server", self.address),
            ):
                if address is not None and same_address(request.target, address):
                    mine = (what, address)
                    break

        if mine is not None:
            what, address = mine
            unpolled = (
                "no dedicated server on that port is polling: either none "
                "is running, or one is running that was started without the "
                "`-port` it would read its own address from"
                if what == "server"
                else "no client of that name is polling: either none is running, or "
                "one is running without a loaded character, whose name is empty "
                "and matches no target"
            )
            # `launch` knows no joined clients, so only `stop` releases theirs.
            clears = "`stop`" if what == "joined client" else "A fresh `launch`"
            tail = (
                f"It is addressed to this session's own {what} ({address!r}), so "
                f"it is nobody else's to collect - and nothing has collected it, "
                f"which means {unpolled}. {clears} clears a pending "
                f"request addressed to this session; so does deleting the file."
            )
        else:
            tail = (
                "Whose request that is cannot be read off the trigger beyond the "
                "address it carries, so this session will not delete it - it may "
                "belong to another session still waiting for the answer, and "
                "deleting it would be the overwrite this claim exists to "
                "prevent. If the client it names is gone, remove the file by hand."
            )

        return f"the trigger at {trigger} still holds {held} after {timeout:g}s. {tail}"

    def _claimed_out_of_time_message(self, trigger: Path, timeout: float) -> str:
        """Why a claim that WON still has to fail: the game may still answer it.

        Deliberately not `_busy_message`. That one describes a request the
        caller never got - another session's, still in the way, safe to leave
        alone and safe to retry against immediately. This one describes a
        request the caller DID get: it is this session's own, it is sitting on
        the trigger the game polls, and the game will most likely serve it.
        What ran out was this call's own time to keep waiting, not the game's
        silence - so the fix is a longer timeout, not a check on the game or a
        deletion of anything.

        The trigger is left claimed rather than withdrawn - see `_claim` - so a
        retry issued right away may find this same request of its own still
        sitting there. That is the expected shape of a retry here, not a stall.
        """
        try:
            pending = trigger.read_text(encoding="utf-8", errors="replace").strip()
            held = f"{pending!r}"
        except OSError:
            held = "its own request"

        return (
            f"the trigger at {trigger} now holds {held}, this session's own "
            f"claim, with none of the {timeout:g}s timeout left to wait for a "
            "reply. The game may still answer it - what ran out was this "
            "call's own time, not the game's silence. Retry with a longer "
            "timeout; a retry started right away may find this same request "
            "of its own still pending, which is expected rather than stuck."
        )

    def _claim(
        self,
        trigger: Path,
        payload: str,
        *,
        timeout: float,
        withdraw_if_late: bool = False,
    ) -> float:
        """Take the trigger slot, and return what is LEFT of `timeout`.

        Returning the remainder rather than swallowing it is the whole point:
        the caller asked for an answer within `timeout`, not for `timeout`
        waiting to ask plus `timeout` waiting to hear.

        A claim that only succeeds once the budget is essentially gone is
        still a WIN, not a loss - the trigger now holds the caller's own
        request rather than somebody else's. Handing that case `_busy_message`
        would tell the caller to go remove their own live request by hand, so
        it gets its own message and its own trigger is left exactly as claimed.

        EXCEPT FOR A CAPTURE, which is what `withdraw_if_late` says. Leaving
        the request claimed is right for everything else - the game may still
        serve it, and withdrawing would be the lost update. For a capture it
        is the unserialised-capture hole: the caller's `finally` is about to
        release the lock and stamp NOW, and a request served later produces a
        PNG with no lock held, in a second past the stamp. So a capture claim
        that wins with no budget left takes its own request back off the
        trigger - its own payload, verified before the unlink - and fails
        saying nothing is on disk. The verify-then-unlink window (the game
        consumes, another session claims, all inside microseconds against a
        0.5s poll) is the residual, and its cost is the other session's
        timeout-and-retry rather than a collision.
        """
        deadline = time.monotonic() + timeout
        while True:
            try:
                _claim_atomically(trigger, payload)
            except SlotBusy:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TriggerError(self._busy_message(trigger, timeout)) from None
                time.sleep(min(CLAIM_POLL, remaining))
                continue
            remaining = max(0.0, deadline - time.monotonic())
            if remaining < CLAIM_POLL:
                if not withdraw_if_late:
                    raise TriggerError(
                        self._claimed_out_of_time_message(trigger, timeout)
                    )

                withdrawn = self._withdraw_own_claim(trigger, payload)
                raise TriggerError(
                    f"the {timeout:g}s timeout ran out in the instant after the "
                    "trigger claim won, leaving no time to wait for a reply. "
                    + (
                        "The request was withdrawn: NOTHING of it is on disk, "
                        "no picture will be taken, and the capture lock is "
                        "released on the way out. Retry with a longer timeout."
                        if withdrawn
                        else "The game consumed the request before it could be "
                        "withdrawn, so a picture may still land - its second "
                        "is stamped on the way out, and the next capture "
                        "waits it out as usual. Retry with a longer timeout."
                    )
                )
            return remaining

    def _withdraw_own_claim(self, trigger: Path, payload: str) -> bool:
        """Take this session's own just-claimed request back, if it is still
        there to take. True when the trigger held `payload` and was removed."""
        if _pending_payload(trigger) != payload:
            return False
        try:
            trigger.unlink()
        except OSError:
            return False
        return True

    def _capture_busy_message(self, lock: Path, timeout: float) -> str:
        try:
            age = time.time() - lock.stat().st_mtime
            contention = (
                f"another session is capturing and holds {lock}, {age:.0f}s old"
            )
        except OSError:
            # No lock to describe. Either the holder released between the loop
            # giving up and this message being built, or this call had just
            # broken a stale one - and naming a holder that is demonstrably not
            # there is a guess of exactly the kind `_busy_message` refuses to
            # make about the trigger.
            contention = f"the capture lock at {lock} was contended for"

        return (
            f"{contention}, and the {timeout:g}s timeout ran out waiting for it. "
            "Captures are serialised because Terraria names the file it writes "
            "after the second it wrote it in, so two at once produce one picture "
            "and two callers told it is theirs. Retry with a longer timeout."
        )

    def _capture_out_of_time_message(self, timeout: float, waited: float) -> str:
        """Why a capture lock that WAS taken still has to fail.

        Deliberately not `_claimed_out_of_time_message`. That one describes a
        request the caller's own claim put on the trigger, which the game will
        most likely still serve - so it says "the game may still answer it"
        and leaves the file alone. Here nothing was ever asked: the budget
        went on the lock and the previous capture's second, the trigger was
        never written, and the lock is released on the way out. Reusing that
        message would promise an answer to a request that does not exist.
        """
        boundary = (
            f", {waited:.2f}s of it waiting out the previous capture's second"
            if waited
            else ""
        )
        return (
            f"the {timeout:g}s timeout went on taking the capture lock{boundary}, "
            "leaving nothing to ask the game with. NOTHING OF THIS REQUEST IS ON "
            "DISK: no trigger was written, no picture was taken, and the capture "
            "lock has been released. Retry with a longer timeout - a capture needs "
            "one big enough for the lock, up to a second of boundary wait, and the "
            "round trip after that."
        )

    def _claim_capture(
        self, lock: Path, stamp: Path, *, timeout: float
    ) -> tuple[float, str | None]:
        """Take the capture lock, wait out the previous capture's second, and
        return what is LEFT of `timeout` and a note for the caller.

        TAKEN BEFORE THE TRIGGER, always, and that ordering is the whole
        reason two locks are safe: a session waiting here is by construction
        not holding the trigger, so whoever does hold the trigger always
        finishes. Claiming them the other way round would let A hold the
        trigger while waiting for the lock B holds while waiting for the
        trigger.

        The stamp wait happens HERE rather than in the caller because it must
        happen under the lock - it is the previous holder's second being
        waited out, and a second claimant arriving mid-wait would otherwise
        skip it.

        RAISES WHEN THE SURVIVING BUDGET IS BELOW `CLAIM_POLL`, the same rule
        `_claim` applies to itself, because the remainder returned here is
        what funds the trigger claim that comes next. This paragraph used to
        argue the opposite - that a lock with no budget left "is released
        moments later by `ask`'s `finally` and leaves nothing behind". Both
        halves were false, and one session with a stamp and no contention at
        all was enough to show it: `ask` sets `held` from this function's
        RETURN, so a raise here reaches no `finally`; and a 0.0 remainder
        leaves plenty behind, because `_claim(timeout=0.0)` writes the
        request to the trigger and only THEN raises for having no time to
        wait on it. The caller got an error, the game got the request anyway,
        and the PNG was written with the lock already released - the
        unserialised capture this whole function exists to prevent.

        The stamp wait is charged AFTER the loop's last deadline check, which
        is why the check has to be repeated here rather than trusted from up
        there.

        THE ASYMMETRY WITH `_claim` IS REAL AND IS ABOUT THE SLOT, not about
        whether to raise. `_claim` leaves the trigger claimed on its way out,
        because a request already on disk is one the game may still serve and
        withdrawing it would be the lost update. This one unlinks the lock,
        because nothing was asked: a lock held for a request that does not
        exist blocks the other session for nothing.

        THE NOTE IS EARNED, NOT INFERRED FROM `SlotBusy`. Only
        `_break_stale_lock` returning an age means THIS call broke a lock; a
        `SlotBusy` that resolves any other way - the lock was never stale, or
        it vanished under a race `_break_stale_lock` recognises as somebody
        else's release - retries silently, same as before Task 8.
        """
        broke: Broken | None = None
        deadline = time.monotonic() + timeout

        # TWO CLOCKS, ON PURPOSE, and they measure different things. This
        # one is monotonic because it bounds THIS call's own waiting, where a
        # wall clock that steps sideways would hand out a wrong remainder.
        # The one written into the lock is wall clock because another process
        # reads it - see `_lock_payload`.
        #
        # It is `timeout` rather than the claim's share of it because the
        # holder's whole `ask` is bounded by one budget: this function returns
        # the remainder, `_claim` takes that, `_await_text` takes what is left.
        # So a lock taken now cannot outlive now + timeout, which is exactly
        # the promise the next session needs.
        expiry = time.time() + timeout
        while True:
            try:
                _claim_atomically(lock, _lock_payload(expiry))
            except SlotBusy:
                removed = _break_stale_lock(lock)
                if removed is not None:
                    broke = removed
                # EVERY cycle checks the deadline, including one that just
                # broke a lock. The break used to `continue` straight past
                # this: a lock somebody kept recreating stale would then loop
                # here for as long as they kept doing it, with the caller's
                # timeout never consulted again.
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TriggerError(
                        self._capture_busy_message(lock, timeout)
                    ) from None
                # No sleep after a break: that branch freed the name itself, so
                # it retries at once rather than sleeping on a lock it knows is
                # no longer there.
                if removed is None:
                    time.sleep(min(CLAIM_POLL, remaining))
                continue
            break

        # THE LOCK IS HELD FROM HERE, and every way out of this block has to
        # give it back. Released HERE rather than by `ask`'s `finally`, which
        # only runs for a lock this function RETURNED.
        #
        # The `except` is not decoration for the `raise` below it - that path
        # could unlink for itself. It is for the exits no statement in here
        # mentions: a KeyboardInterrupt or a signal handler's exception landing
        # inside the boundary sleep, which is where this function spends nearly
        # all of its wall clock. That is the one way the lock outlives its
        # session by DESIGN rather than by crash. A crash takes the process
        # with it and the next session's deadline check tidies up after it;
        # this leaves a live process holding a name it will never come back
        # for, and the caller who pressed Ctrl-C has no idea they now own a
        # file. `BaseException` for exactly that reason: `Exception` does not
        # catch the interrupt this exists for.
        #
        # No stamp on any of these paths, unlike `_release_capture`: nothing
        # reached the trigger, so there is no picture whose second the next
        # capture has to miss.
        try:
            wait = _stamp_wait(stamp, now=time.time())
            if wait:
                time.sleep(wait)

            remaining = max(0.0, deadline - time.monotonic())
            if remaining < CLAIM_POLL:
                # Nothing was written to the trigger, so the caller gets one
                # honest error instead of an error plus a capture nothing is
                # serialising.
                raise TriggerError(self._capture_out_of_time_message(timeout, wait))
        except BaseException:
            lock.unlink(missing_ok=True)
            raise

        # THE NOTE NAMES WHICH BOUND FIRED, because the two are worth very
        # different amounts to whoever reads it. A holder that recorded a
        # deadline and blew through it is a fact about that session; a lock
        # broken on age alone said nothing at all, and the 60s that decided it
        # is a guess about how long a capture can take. A reader chasing a
        # collision needs to know which of those they are looking at.
        note = (
            (
                f"a capture lock {broke.age:.0f}s old was broken to take this "
                "capture: its holder's own deadline had passed"
                if broke.by_deadline
                else f"a capture lock {broke.age:.0f}s old was broken to take "
                f"this capture: it recorded no deadline, so the "
                f"{CAPTURE_LOCK_STALE:g}s age bound decided it"
            )
            if broke is not None
            else None
        )
        return remaining, note

    def ask(
        self,
        command: str,
        *,
        target: str | None = None,
        argument: str | None = None,
        server: bool = False,
        timeout: float = 60.0,
    ) -> Reply:
        """Fire a trigger and wait for the reply file.

        The result file is REMOVED FIRST. Without that, a reply left over from a
        previous request is indistinguishable from a fresh one, and the caller
        reads a stale answer as a current one.

        The command is checked against WHAT THIS SIDE PUBLISHED, which is why
        the list is read here rather than passed in. A client and a dedicated
        server run different builds of nothing in particular but do answer
        different commands, and each publishes its own list — so asking the
        server for a client-only command is refused with the server's list
        rather than a client's.

        `target` names a CLIENT, so with `server` it is ignored - see `_names`.
        """
        # ADDRESSED BY DEFAULT, because unaddressed means "whoever polls
        # first". The mod accepts an untargeted request at every client, so
        # with two clients up the answer went to a race - measured as a
        # different client answering on each of two consecutive attempts. This
        # side knows its own player, so leaving that to chance was a choice.
        #
        # A client that has not yet loaded a character has an EMPTY name, so
        # it matches no target either and cannot be asked anything through
        # this path. `heartbeat` is how that client is reached instead - it
        # reads off disk and needs no cooperation from the game.
        #
        # THE DEDICATED SERVER IS ADDRESSED TOO, by its port. This paragraph
        # used to end "NOT for the dedicated server: it has no local player, so
        # any target matches nothing and it would fall silent for good", which
        # was a true statement about the mod and the wrong conclusion. What
        # followed from it was that every server-side request was untargeted -
        # so two sessions each driving their own server out of one save
        # directory were indistinguishable on that trigger, the request went to
        # whichever polled first, and either session's cleanup could destroy
        # the other's. `DevArtifacts.ServerAddress` gives the server something
        # to match, so it is addressed like anything else.
        #
        # A session with no port to name a server by falls back to untargeted,
        # which is the old ambiguity rather than a new failure.
        #
        # ITS ADDRESS EVEN WHEN A `target` IS GIVEN. `_names` ignores `target`
        # for a server, and this did not: `diag@tst2` on the server's trigger
        # is a request the server never matches and never removes, so it
        # blocked every later server-side request too.
        _refuse_nan(TriggerError, timeout=timeout)

        # BEFORE THE REQUEST IS WRITTEN, because one the game may act on cannot
        # be taken back. `_claim` needs CLAIM_POLL left over to wait for a
        # reply, so a budget that starts below that always ended in an error,
        # with the request already on disk for the game to carry out.
        if timeout < CLAIM_POLL:
            raise TriggerError(
                f"the timeout of {timeout:g}s is too short to wait for any reply "
                f"(the least is {CLAIM_POLL:g}s), so the request was not sent: "
                "nothing was written for the game to act on. Pass a longer "
                "timeout."
            )

        if server:
            target = self.address
        elif target is None:
            target = self.player

        # A REQUEST ID, WHEN THE RESPONDER SAYS IT ECHOES ONE. The reply file
        # is named per player, not per request, so without a correlator a
        # reply arriving late - to a request that timed out after the mod
        # consumed its trigger - lands on the very file the NEXT request
        # waits at, and that caller reads the previous answer as its own.
        # Gated on the published capability rather than sent always, because
        # an older vendored responder would read the suffix as part of a
        # target and the request would match nobody - see CommandSet.
        published = self.commands(server=server)
        request_id = f"r-{uuid.uuid4().hex[:12]}" if published.tagged_replies else None

        payload = compose(
            command,
            target=target,
            argument=argument,
            commands=published,
            request_id=request_id,
        )

        trigger = self.path(self.cfg.artifacts.trigger, server=server)
        result = self.path(self._names(server, target).result, server=server)

        result.unlink(missing_ok=True)

        # SERIALISED, because Terraria names the file it writes after the
        # second it wrote it in and nothing downstream can undo that. Two
        # captures inside one second produce ONE picture and two callers each
        # told it is theirs - watched happen, live, with two clients.
        #
        # The lock comes BEFORE the trigger claim and that order is load
        # bearing: a session waiting here holds no trigger, so the trigger's
        # holder always finishes.
        # Client side only: `CaptureNow` refuses on a dedicated server, and a
        # server-side lock would be a DIFFERENT file (`-server` suffixed) that
        # serialises against nothing.
        capturing = _will_capture(payload) and not server
        lock = self.path(self.cfg.artifacts.capture_lock, server=server)
        stamp = self.path(self.cfg.artifacts.capture_stamp, server=server)

        # Set before the `try`: a non-capture request never claims the lock,
        # so nothing downstream ever assigns this, and `Reply` still needs a
        # value to pass.
        note = None
        held = False
        stuck = None
        try:
            if capturing:
                timeout, note = self._claim_capture(lock, stamp, timeout=timeout)
                held = True

            remaining = self._claim(
                trigger, payload, timeout=timeout, withdraw_if_late=capturing
            )
            text = self._await_text(
                result,
                timeout=remaining,
                what=f"reply to {payload!r}",
                tag=request_id,
            )
        finally:
            if held:
                # Stamped even on failure: Terraria may have written a PNG
                # whether or not the reply arrived, and a second nobody
                # recorded is a second the next capture will land in. The
                # stamp-then-unlink order is load bearing - see
                # `_release_capture`, which is where it is stated once rather
                # than being two adjacent lines here that look interchangeable.
                stuck = _release_capture(lock, stamp, when=time.time())

        if stuck is not None:
            # Reported rather than raised, and reported HERE rather than inside
            # the `finally`, where it would have replaced this reply. A caller
            # whose capture worked still needs to know their next one will
            # block, and this is the only thing on the whole path they can do
            # something about.
            failed = (
                f"this capture's lock could not be released ({stuck}) and is "
                f"still at {lock}. Captures from either session block on it "
                "until its recorded deadline passes, or until it is deleted"
            )
            note = f"{note}; {failed}" if note else failed

        return Reply(command=command, text=text.strip(), note=note)

    def diag(
        self, *, server: bool = False, target: str | None = None, timeout: float = 60.0
    ) -> Diag:
        """Ask a side for its state and return it PARSED, both halves.

        The diag file is removed before asking for the same reason the reply file
        is: an old dump reads exactly like a new one.

        BOTH halves, because the dump has two and only one used to survive. The
        scalars said `npcs: active=6 mutated=1`; the indented per-NPC lines under
        them said which six, and were parsed and thrown away — so a caller could
        learn that six existed and never what any of them was.

        ONE BUDGET ACROSS BOTH WAITS — see `_left_of`.
        """
        _refuse_nan(TriggerError, timeout=timeout)
        deadline = time.monotonic() + timeout
        dump = self.path(self._names(server, target).diag, server=server)
        dump.unlink(missing_ok=True)

        reply = self.ask("diag", target=target, server=server, timeout=timeout)
        if not reply.ok:
            raise TriggerError(f"the game refused a diag: {reply.text}")

        text = self._await_text(
            dump,
            timeout=self._left_of(deadline, timeout, what="diag dump"),
            what="diag dump",
        )
        return Diag(fields=parse_diag(text), records=diag_sections(text))

    def shot(
        self, region: str, *, target: str | None = None, timeout: float = 60.0
    ) -> Path:
        """Capture a region of the frame and return the PNG path.

        Region is REQUIRED and has no default - see the README. The reply is
        checked before the file is waited for, so a refusal (bad region name, a
        dedicated server with no back buffer) is reported as itself rather than
        as a timeout.

        THE RETURNED PATH IS UNIQUE PER CAPTURE, and it has to be. The mod
        writes one fixed filename, so this used to hand that same path back
        every time: three regions in a row returned three references to one
        file, each capture silently overwriting the last, and the caller ended
        up holding only whichever it took last. Nothing failed - every call
        reported OK and returned a path that existed - which is exactly why it
        survived a live run and was only caught by opening the images.

        So the fixed name is treated as what it is: a drop box the game writes
        into, which this moves out of before the next capture can land on it.

        The number comes from the DIRECTORY, not from a counter on this object.
        A counter fixed the collision within one session and reintroduced it
        between two: a session ends when the game stops, the save directory
        does not, and a second session began numbering at 001 again and landed
        on the first one's captures. Same silent loss, wearing the fix as a
        disguise - the path handed back was unique among the calls that made
        it, which is not the property anybody needed.

        ONE BUDGET ACROSS BOTH WAITS — see `_left_of`.
        """
        _refuse_nan(TriggerError, timeout=timeout)
        deadline = time.monotonic() + timeout
        drop = self.path(self._names(False, target).shot, server=False)
        drop.unlink(missing_ok=True)

        reply = self.ask("shot", argument=region, target=target, timeout=timeout)
        if not reply.ok:
            raise TriggerError(f"the game refused a shot: {reply.text}")

        self._await_png(
            drop,
            timeout=self._left_of(deadline, timeout, what="shot PNG"),
            what="shot PNG",
        )

        # Numbered first so a listing sorts into capture order, and the region
        # kept so a directory of these is readable without a log beside it.
        #
        # THE REGION IS SLUGGED THE WAY THE MOD SLUGS IT - separators dropped,
        # lowercased - not written as typed. The mod accepts `top-left` and
        # `TOP LEFT` as spellings of `topleft`, but `capture_pattern` reads the
        # trailing field as `[a-z]+`, so a filename carrying the raw spelling
        # was a capture `captures`/`read_capture` could never see again: taken,
        # reported, and invisible - a silent disappearance, not an error.
        slug = re.sub(r"[^a-z]+", "", region.lower()) or "region"
        index = _next_capture_index(drop)
        kept = drop.with_name(f"{drop.stem}-{index:03d}-{slug}{drop.suffix}")
        drop.replace(kept)
        return kept

    def wait_until(
        self,
        field: str,
        op: str,
        value: str | None = None,
        *,
        server: bool = False,
        target: str | None = None,
        timeout: float = 60.0,
        poll: float = 2.0,
    ) -> Watch:
        """Poll `diag` until one of its fields satisfies a comparison.

        WHAT THIS REPLACES: every caller driving this server has written the
        same loop by hand - send a trigger, sleep a number the author guessed,
        take a diag, check a field, give up or go round again. A guessed sleep
        is wrong in both directions, and the short one is the dangerous one: the
        assertion reads the state BEFORE the thing happened, which looks exactly
        like the feature being broken.

        THE FIELD IS TOP-LEVEL AND NOTHING FURTHER. `diag` splits `key: value`
        and stops, so `npcs` is the whole string `active=4 mutated=0` - there is
        no `npcs.active`, and asking for one is refused rather than waited out.
        `contains` is how a composite line is waited on, and it has to be: the
        mod owns that formatting, and splitting it here would put this server
        back in the business of parsing it badly.

        A TIMEOUT RETURNS RATHER THAN RAISES, carrying the last reading it took.
        The condition not coming true is an ANSWER - often the one being tested
        for - and it is the caller's to interpret. A diag that fails inside the
        budget still raises, because that is nobody having been asked.

        ONE BUDGET ACROSS EVERY POLL, the same rule as `_left_of` one layer
        down: `timeout` is what the whole call may take, not what each poll may.
        """
        _check_comparison(op, value)
        _refuse_nan(TriggerError, timeout=timeout, poll=poll)
        # Before the first diag, so the verdict on the argument does not depend
        # on what the game happens to answer. Zero is allowed: it means "ask
        # again at once", and each diag already waits on the game.
        if poll < 0:
            raise TriggerError(
                f"`poll` is {poll}, and a wait cannot sleep a negative number of "
                "seconds between polls. The game was not asked anything. Pass "
                "zero or more."
            )

        began = time.monotonic()
        deadline = began + timeout
        polls = 0
        last: Any = _UNREAD
        baseline: Any = _UNREAD
        note: str | None = None

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break

            polls += 1
            try:
                dump = self.diag(server=server, target=target, timeout=remaining)
            except TriggerError as failed:
                # A refusal or a silence INSIDE the budget is a real failure and
                # is the caller's to see. At the very end of it, it is this
                # call's own doing - the last poll is handed whatever is left,
                # so a tight budget makes it time out on purpose - and raising
                # there would report a game that is not responding, about a game
                # that answered every earlier poll.
                if time.monotonic() < deadline:
                    raise
                note = f"the last poll was cut short by the timeout: {failed}"
                break

            if field not in dump.fields:
                raise TriggerError(
                    _unknown_field_message(field, dump.fields, server=server)
                )
            last = dump.fields[field]

            if op == "changed":
                if baseline is _UNREAD:
                    baseline = last
                elif last != baseline:
                    return Watch(True, time.monotonic() - began, polls, last)
            # `value` is not None for any other operator - `_check_comparison`
            # refused that before the first poll - and the empty string it
            # falls back to would compare identically anyway.
            elif _satisfied(field, last, op, value or ""):
                return Watch(True, time.monotonic() - began, polls, last)

            left = deadline - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(poll, left))

        return Watch(
            matched=False,
            elapsed=time.monotonic() - began,
            polls=polls,
            last=None if last is _UNREAD else last,
            note=note,
        )

    # ---- waiting ---------------------------------------------------------

    def _left_of(self, deadline: float, timeout: float, *, what: str) -> float:
        """What is left of ONE call's budget, or an error saying where it went.

        `diag` and `shot` are each TWO waits — the reply, and then the file the
        reply promises — and both used to be handed the caller's whole
        `timeout`. So a call asked to take at most 60s could legitimately take
        120, and a caller who bounded this to fit their own budget was quietly
        given twice what they asked for. The tool text was already the honest
        version and the code was not: `shot`'s own `timeout` argument reads
        "seconds to wait for the reply AND the PNG", which was true of neither
        wait alone and of nothing at all together.

        The remainder is RAISED ON rather than passed on as a zero, because
        `_await_file(timeout=0)` reports "no shot PNG within 0s ... the game
        may not be polling" — it blames the game for a wait this side never
        made, and sends the reader to look at a game that answered perfectly.

        `ask` already spends one budget across its own three waits, and this
        is the same rule one layer up.
        """
        left = deadline - time.monotonic()
        if left <= 0:
            raise TriggerError(
                f"the whole {timeout:.0f}s budget went on getting the reply, "
                f"leaving none to wait for the {what}. The game DID answer, so "
                f"the {what} is most likely on its way and this is a budget "
                "that was too tight rather than a game that is not responding "
                "— ask again with a longer timeout."
            )
        return left

    def _await_file(self, path: Path, *, timeout: float, what: str) -> None:
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            if path.is_file():
                return
            time.sleep(min(0.5, left))

        raise TriggerError(
            f"no {what} within {timeout:.0f}s at {path}. The game may not be "
            f"polling - check that a world is loaded and the mod is enabled."
        )

    def _await_png(self, path: Path, *, timeout: float, what: str) -> None:
        """Wait until the file is a WHOLE PNG, not until it exists.

        `shot` used to wait for existence and rename, and never opened the file.
        So whatever landed on that name was promoted into the capture directory
        and its path returned as a picture - and the caller found out one round
        trip later and somewhere else, where the error names their image reader
        rather than the capture that was never taken. The README recorded the
        absent guarantee rather than implying one; this is it arriving.

        Both ends are checked, and only the trailer answers the question that
        matters. A file appears when it is CREATED, so a capture big enough to
        be worth taking is big enough to be read mid-write - and a truncated PNG
        has an entirely valid signature. This is the race `_await_text` was
        written to close, reaching the one artifact nobody was reading.

        Incompleteness is WAITED OUT and a wrong signature is not. A short file
        is a writer still working, and refusing it on sight would turn a slow
        write into a failure. Bytes that are not a PNG at all will never become
        one, so waiting the full timeout on them buys nothing and costs the
        caller a minute before it says the obvious - the mod dropping a refusal
        on this name is exactly how that happens.
        """
        deadline = time.monotonic() + timeout
        self._await_file(path, timeout=timeout, what=what)

        while time.monotonic() < deadline:
            try:
                data = path.read_bytes()
            except OSError:
                # The writer opens this file with FileShare.None, and DrvFs
                # enforces Windows share modes - so a read landing inside the
                # write window is EACCES here, not a short read. That is "still
                # being written" wearing an exception, and it is waited out the
                # same way a truncated PNG is; escaping raw, it failed shots
                # that completed milliseconds later.
                time.sleep(0.2)
                continue

            if data.startswith(_PNG_SIGNATURE):
                if data.endswith(_PNG_TRAILER):
                    return
            elif not _PNG_SIGNATURE.startswith(data):
                # A writer appends, so every partial read of a real PNG is a
                # PREFIX of the signature - empty included. Bytes that are not
                # one can never become a PNG however short they are; this used
                # to wait for eight of them first, so `nope` sat out the whole
                # timeout and was then called "an incomplete PNG".
                raise TriggerError(
                    f"the {what} at {path} is not a PNG - it begins {data[:8]!r}. "
                    "Something wrote to the capture drop box that was not a "
                    "picture, so no capture was taken; the bytes are left there "
                    "to be read rather than renamed into the captures."
                )
            time.sleep(0.2)

        raise TriggerError(
            f"the {what} at {path} was still an incomplete PNG after "
            f"{timeout:.0f}s - it starts like one and has no end. The write "
            "never finished, so promoting it would hand back a truncated "
            "picture that opens as a broken one."
        )

    def _await_text(
        self, path: Path, *, timeout: float, what: str, tag: str | None = None
    ) -> str:
        """Read a file once it has STOPPED CHANGING, not once it exists.

        A file appears when it is created, not when it is written, so this used
        to sleep 0.4s first - a race with a timer on it. The timer does not make
        the write finish; it makes it usually finish, and "usually" moves with
        the machine and the size of the dump.

        A short read is not a visible failure either, which is what makes it
        worth a loop rather than a longer sleep: `Reply.ok` reads a truncated
        `REFUSED...` as success, and half a diag parses into believable fields
        with some keys simply absent.

        An empty file is treated as still being written rather than as an empty
        answer. The mod has no command that legitimately replies with nothing,
        so emptiness here means the writer got as far as creating the file - and
        returning "" would be the same torn read wearing different clothes.

        `tag` is the request id this reply must ECHO, or None for a file that
        carries no correlation - the diag dump, and every reply from a
        responder that does not tag. With one, a stable answer whose first
        line is not `#<tag>` is STALE rather than wrong: the late reply to an
        earlier timed-out request, landing on the per-player file this call
        is watching. It is waited past, not returned - the responder
        overwrites the whole file when it answers the request actually being
        waited on - and a timeout that saw one says so, because "the game
        answered somebody else" and "the game said nothing" send a reader to
        different places.
        """
        deadline = time.monotonic() + timeout
        self._await_file(path, timeout=timeout, what=what)

        expected = None if tag is None else f"#{tag}"
        stale_seen = False
        unreadable = False

        def read() -> str | None:
            # NONE FOR A READ THAT FAILED, which is never stable. The file can
            # be unlinked between polls - the next `ask` to this player clears
            # its result file before claiming - or refused by the writer's
            # share mode on DrvFs (see `_await_png`). Both are "not an answer
            # yet"; escaping raw, the OSError was a crash at the MCP layer and
            # slipped past `wait_until`, which catches TriggerError.
            nonlocal unreadable
            try:
                return path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                unreadable = True
                return None

        previous = read()
        while time.monotonic() < deadline:
            time.sleep(0.2)
            current = read()
            if current is not None and current == previous and current != "":
                if expected is None:
                    return current
                head, _, rest = current.partition("\n")
                if head == expected:
                    # The echo is transport, not answer: stripped here so no
                    # caller ever parses `ok` off a line the mod prepended.
                    return rest
                stale_seen = True
            previous = current

        overheard = (
            " A stable reply carrying a DIFFERENT request id sat there during "
            "the wait - an earlier timed-out request's answer arriving late - "
            "and was not returned as this one's."
            if stale_seen
            else ""
        )
        vanished = (
            " At least one read failed - the file could not be read, because "
            "it was removed or locked while this call waited on it."
            if unreadable
            else ""
        )
        raise TriggerError(
            f"the {what} at {path} was still being written after {timeout:.0f}s "
            "(its contents kept changing, or it stayed empty). Nothing there is "
            f"safe to read as an answer.{overheard}{vanished}"
        )


def _player_problem(player: str) -> str | None:
    """Why this character name cannot be addressed, or None if it can.

    EVERY request is addressed, so a name `parse` cannot read back intact
    fails on every call rather than only on targeted ones. Asked once, where
    the answer names the character, instead of arriving as a refusal on a
    request the caller thought was simple.

    WHAT THIS ACTUALLY CATCHES: whitespace, not `@` or `:`. `player` is only
    ever placed in the TARGET position, the payload's terminal field - `parse`
    takes everything after the first `@` as the target VERBATIM and never
    re-splits it, so a name holding `@` or `:` reads back unchanged. Measured
    against both this module's `parse` and the mod's own `DevCommands.Parse`
    (responder/DevCommands.cs), which use the identical rule - a first
    hypothesis for this guard checked those two characters directly and was
    wrong, because neither one actually breaks anything. What `parse` DOES
    change is whitespace: both sides trim the target, so a name with a leading
    or trailing space - or one that is empty or whitespace-only - reads back
    shorter than it was typed, or as no name at all. That is
    indistinguishable from an ordinary name in a log or a config file, which
    is exactly why it is worth catching once rather than as a silent mystery
    on every request the session ever sends.

    A FUNCTION RATHER THAN A BLOCK INSIDE `launch`, because `join` brings up a
    client the same way and has to apply the same rule. Two copies of this
    would be two rules, and the one that drifted would be the one nobody ran.

    AND A NAME UTF-8 CANNOT ENCODE, which `parse` reads back unchanged: a lone
    surrogate, which JSON from an MCP client can carry (issue 126). Every
    request is written as UTF-8, so each one failed on the trigger write with
    a codec error naming no character; and no character can hold one, since
    the mod decodes names from UTF-8 and gets U+FFFD instead - so the client
    started under it loads nothing and `launch` waits out its readiness
    timeout on it.
    """
    try:
        player.encode("utf-8")
    except UnicodeEncodeError as bad:
        return (
            f"the character name {player!r} cannot be written as UTF-8 "
            f"({bad.reason} at position {bad.start}), and every request this "
            "session sends carries it in a UTF-8 file. No character can hold "
            "such a name: the game decodes names from UTF-8, so it would be "
            "looking for a different one."
        )

    heard = parse(f"diag@{player}")
    if heard is None or heard.target != player:
        return (
            f"the character name {player!r} is not the name a request will "
            f"carry: a payload naming it reads back as {heard}, not as typed. "
            "`parse` trims whitespace from the target, so a name padded with "
            "spaces - or one that is empty or all whitespace - is addressed "
            "shorter than it was typed, or to nobody at all, on every request "
            "this session sends."
        )
    return None


def _client_join_cmd(cfg: Config, port: int, player: str) -> list[str]:
    """The command that starts a client and joins it to the local server.

    NO `-skipselect`. Next to `-join`, tModLoader 1.4.5 reads that flag as a
    second instruction: load the first world on disk and enter it in
    singleplayer, while `-join` connects the same client to the server. When
    the local entry lands first, the server boots the client with "Invalid
    operation at this state" and the call waits out its whole timeout - about
    2 launches in 10 (issue 108, measured on 1.4.5.8). `-join` with `-player`
    selects the character and connects without it.

    ONE FUNCTION because `launch` and `join` start a client the same way. Two
    copies of this list is how both of them carried the flag.
    """
    return [
        str(cfg.dotnet),
        "tModLoader.dll",
        "-join",
        "127.0.0.1",
        "-port",
        str(port),
        "-player",
        player,
    ]


def _client_is_ready(cfg: Config, player: str) -> bool:
    """Whether THIS player's client is up, live and in a world.

    THE TOKENED NAME ONLY, and that is the whole reason this is separate from
    the pair `_wait_ready` watches for the launch client. The unsuffixed
    `<mod>-hooks.txt` is a SLOT, not a client: nothing deletes it when its
    writer moves to a tokened name, every client that boots writes it again on
    the way through the menu, and with two clients it holds ONE record
    belonging to whoever started last - measured frozen at `polls: 1` and
    still reading live 45 seconds after its writer had been in the world for a
    minute.

    `launch` accepts it anyway, correctly: its client may genuinely be sitting
    at the menu with no character, and there is nothing else to watch. A JOIN
    cannot, because by then there IS something else that writes that name -
    the client already running - and accepting it would let the joining call
    return against somebody else's stale menu record before the joining client
    existed at all.

    Sufficient as well as necessary: a join always starts its client with
    `-player <name>`, so the heartbeat it writes from inside the world is the
    tokened one.
    """
    return _heartbeat_ready(
        cfg.artifact(artifacts_for(cfg.mod_name, player).heartbeat, server=False)
    )


def _heartbeat_ready(path: Path) -> bool:
    """Live AND in a world - the one definition of ready, used by both waits.

    Both conditions, because they fail differently: a stale-but-ready
    heartbeat means the process died after loading, and a fresh-but-not-ready
    one means it is still loading. Checking only existence conflates them,
    which is how a harness once sailed past three gates on a killed client's
    file.

    What `launch` and `join` disagree about is WHICH FILES to ask this of, not
    what the answer means - so the predicate is shared and the candidate sets
    are not.
    """
    if not heartbeat_is_live(path):
        return False

    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        # Deleted or locked between the liveness check and the read - another
        # launch's stale-artifact clear taking the unsuffixed slot, most
        # likely. Not-ready-yet is the honest answer; escaping raw, this
        # aborted a five-minute launch over a transient the next poll would
        # never have seen.
        return False

    return world_is_ready(text)


def _clear_stale_artifacts(
    cfg: Config, *, player: str | None, port: int | None = None
) -> None:
    """A heartbeat or reply left by a previous run is what lets a readiness
    check pass against a dead process.

    Clears the unsuffixed names for both sides - `cfg.artifacts` has no token,
    which is still what a server started without a `-port` writes - AND this
    session's own per-addressee names: the client's per-player ones when
    `player` is given, and the server's per-port ones when `port` is. A reply
    from a dead run under the SAME player name would otherwise survive into
    this one, which is the exact scenario the original comment describes and
    Task 2's per-player naming made reachable.

    THE SERVER'S OWN NAMES ARE NEW HERE and are the same hole one axis over:
    once a server's answers carry its port, a `launch` that cleared only the
    unsuffixed server names left the previous run's `-port7810-server` reply
    and heartbeat on disk. Same port next launch, same filenames, and
    `_wait_ready` can pass against a dead server's leftover heartbeat - which
    is the failure this whole function exists to prevent, reintroduced by the
    change that gave the server an identity.

    THE TRIGGER IS EXCLUDED FROM BOTH LOOPS and released separately, because
    it is the one artifact shared with the OTHER session rather than merely
    with a previous run of this one. Deleting it here destroyed a request that
    another developer's game was still polling for - the lost update this
    branch removed from the write path, reintroduced by the cleanup. See
    `_release_trigger`, which deletes it only where it holds a request this
    session may take back. THE CAPTURE LOCK AND STAMP ARE EXCLUDED FOR THE
    SAME REASON - both are shared with the other session, not owned by a
    previous run of this one - plus one of their own: a lock left by a DEAD
    run is told apart from one a LIVE run is holding by its age, not by a
    launch's optimism, which is the only signal that can make that call (see
    Task 4).

    Other players' files are left alone, deliberately: they are not this
    session's to delete. That holds because of WHO reads them next: the
    `heartbeat` tool hands a human an `age_seconds` to judge, so a leftover
    file reads as not-live rather than as a phantom client. It does NOT hold
    for `_wait_ready`, which collapses a file to a single ready/not-ready bit
    and shows nobody its age - a leftover that is merely fresh enough would
    read as ready. `_wait_ready` is not exposed to that risk by leaving files
    alone here; it is protected by scoping its own candidates to the player
    THIS launch was given, so another player's leftover is simply not one of
    the names it looks at, however fresh it is.
    """
    shared = (
        cfg.artifacts.trigger,
        cfg.artifacts.capture_lock,
        cfg.artifacts.capture_stamp,
    )

    for name in cfg.artifacts.all:
        if name in shared:
            continue
        for server in (False, True):
            cfg.artifact(name, server=server).unlink(missing_ok=True)

    # (names, which side they live on) - the client's under this player, the
    # server's under this port. Both loops apply the same `shared` exclusion:
    # none of those three carries a token today, and skipping them by name
    # rather than by trusting that means one of them acquiring a token some day
    # cannot silently reopen the hole.
    for names, on_server in (
        (artifacts_for(cfg.mod_name, player) if player is not None else None, False),
        (artifacts_for_server(cfg.mod_name, port) if port is not None else None, True),
    ):
        if names is None:
            continue
        _clear_addressed_artifacts(cfg, names, on_server=on_server)

    # The lock is excluded from both loops above because it may belong to a
    # LIVE session - but a launch is exactly when a lock left by a DEAD run
    # should go, and age is the one signal that tells the two apart. Both
    # sides, because either could be the one that crashed.
    for server in (False, True):
        _break_stale_lock(cfg.artifact(cfg.artifacts.capture_lock, server=server))

    _release_trigger(cfg, player=player, port=port)


def _clear_addressed_artifacts(
    cfg: Config, names: Artifacts, *, on_server: bool
) -> None:
    """Delete one addressee's own leftover answers: the names carrying its token.

    The per-player (or per-port) half of `_clear_stale_artifacts`, apart so
    `join` can clear exactly its joining player's names and nothing a running
    session is still using.

    "OWN" MEANS SPELLED WITH THIS TOKEN, decided by comparing against the same
    names with no token, not by a list of exceptions. A list of the shared
    three left out the fourth untokened name, `<mod>-commands.txt`: `join`
    deleted the command list the client ALREADY in the session had written,
    and `ask` refused that live client as "no responder". A name that does not
    carry the token is everyone's on this side, whatever it is called.

    The trigger, capture lock and stamp are ALSO skipped by name: they are
    shared with other sessions rather than with a previous run of this one, so
    one of them acquiring a token some day must not make it deletable here.
    """
    unaddressed = set(replace(names, token=None).all)
    shared = (names.trigger, names.capture_lock, names.capture_stamp)
    for name in names.all:
        if name in unaddressed or name in shared:
            continue
        cfg.artifact(name, server=on_server).unlink(missing_ok=True)


def world_problem(world: str) -> str | None:
    """Why this world argument will not work, or None.

    Checked BEFORE launching because the failure is otherwise silent and
    misattributed: tModLoader runs as a WINDOWS process, so a /mnt/c path is
    simply not found, the server never loads a world, and the only symptom is a
    readiness timeout that blames the heartbeat. Five minutes to learn the wrong
    thing.
    """
    if world.startswith("/"):
        return (
            f"world path {world!r} is a WSL path. tModLoader runs as a Windows "
            "process and cannot resolve /mnt/c - pass a Windows path such as "
            r"C:\Users\you\Documents\My Games\Terraria\tModLoader"
            r"\Worlds\Yours.wld (set TMODLOADER_WORLD_WIN)."
        )

    if not world.lower().endswith(".wld"):
        return (
            f"world path {world!r} does not name a .wld file. A directory is not "
            "a world: the server starts, finds nothing to load, and never "
            "reports a ready heartbeat."
        )

    return None


#: Every process started here that has not been seen to exit. A dropped `Popen`
#: warns "still running" and leaves a zombie, and a launch that fails hands back
#: no session to hold one. Not what `stop` kills: these are the WSL-side ends,
#: `Session.started` is the game.
_children: list[subprocess.Popen] = []


def _reap() -> None:
    """Let go of the children that have exited; `poll` is what reaps one."""
    _children[:] = [child for child in _children if child.poll() is None]


def _spawn(cfg: Config, cmd: list[str]) -> None:
    """Start one game process, or refuse naming the runtime that would not start."""
    _reap()
    try:
        _children.append(
            subprocess.Popen(
                cmd,
                cwd=str(cfg.tml_dir),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
            )
        )
    except OSError as refused:
        raise SessionError(
            f"could not start {cfg.dotnet}: {refused}. That is the runtime "
            "bundled with tModLoader; check TMODLOADER_DIR, and that the "
            "install is complete."
        ) from refused


#: Attached to a failed `launch` or `join` when the query that would say what
#: it left running fails too. Reading that as "nothing" left a game up in silence.
_UNWIND_BLIND = (
    "the process query failed during cleanup, so what this call started may "
    "still be running and no session owns it. Close tModLoader by hand; the "
    "next launch refuses while one is running."
)


def launch(
    cfg: Config,
    mode: str,
    *,
    port: int = 7810,
    player: str = "n43n",
    world: str | None = None,
    timeout: float = 300.0,
) -> Session:
    """Start a game and wait until it is actually ready to answer.

    `mode` is "server_client". Both other modes are refused, each because the
    engine cannot satisfy what this function promises - see
    NO_HEADLESS_SINGLEPLAYER and NO_EMPTY_SERVER.
    """
    if mode == "singleplayer":
        raise SessionError(NO_HEADLESS_SINGLEPLAYER)

    if mode == "server":
        raise SessionError(NO_EMPTY_SERVER)

    if mode != "server_client":
        raise SessionError(f"unknown mode {mode!r} - expected 'server_client'")

    # EVERY request is now addressed, so a name `parse` cannot read back
    # intact fails on every call rather than only on targeted ones. Asked
    # once, here, where the answer names the character instead of arriving as
    # a refusal on a request the caller thought was simple.
    #
    # WHAT THIS ACTUALLY CATCHES: whitespace, not `@` or `:`. `player` is only
    # ever placed in the TARGET position, the payload's terminal field -
    # `parse` takes everything after the first `@` as the target VERBATIM and
    # never re-splits it, so a name holding `@` or `:` reads back unchanged.
    # Measured against both this module's `parse` and the mod's own
    # `DevCommands.Parse` (responder/DevCommands.cs), which use the identical
    # rule - a first hypothesis for this guard checked those two characters
    # directly and was wrong, because neither one actually breaks anything.
    # What `parse` DOES change is whitespace: both sides trim the target, so a
    # name with a leading or trailing space - or one that is empty or
    # whitespace-only - reads back shorter than it was typed, or as no name at
    # all. That is indistinguishable from an ordinary name in a log or a
    # config file, which is exactly why it is worth catching once here rather
    # than as a silent mystery on every request this session ever sends.
    problem = _player_problem(player)
    if problem:
        raise SessionError(problem)

    # Asked of `server_address` rather than re-stated here, because that is the
    # rule the mod applies to its own `-port`: a port it returns None for is one
    # the server's answers will never be named by.
    if server_address(port) is None:
        raise SessionError(
            f"port {port} is not one a server can listen on - pass one from 1 to "
            "65535. Refused before anything starts, because a server given it "
            "never becomes ready and the timeout would blame the heartbeat."
        )

    _refuse_nan(SessionError, timeout=timeout)

    existing = _tml_pids(cfg)
    if existing:
        raise SessionError(
            f"tModLoader is already running (pids {sorted(existing)}). Close it, "
            "or stop the previous session - two instances share one save "
            "directory and would consume each other's trigger files."
        )

    # Resolved BEFORE the session is built, so the session records the world it
    # actually loads rather than the argument it was handed.
    world_arg = world or cfg.world_win
    if world_arg is None:
        # This used to default to one developer's self-test world by full path,
        # which on any other machine named a file that did not exist - and the
        # failure surfaced as a readiness timeout, blaming the heartbeat. The
        # worlds on THIS disk are a better answer than a guess about one.
        found = inventory.worlds(cfg.save_dir)
        listing = (
            "\n".join(f"  {w.name}: {w.path_win or 'NO WINDOWS PATH'}" for w in found)
            if found
            else "  (none in this save directory)"
        )
        raise SessionError(
            "no world to load. Pass `world` as a WINDOWS path, or set "
            f"TMODLOADER_WORLD_WIN. Worlds here:\n{listing}"
        )

    problem = world_problem(world_arg)
    if problem:
        raise SessionError(problem)

    session = Session(cfg=cfg, mode=mode, port=port, player=player, world=world_arg)

    # Clear stale artifacts BEFORE launching - see _clear_stale_artifacts.
    _clear_stale_artifacts(cfg, player=player, port=port)

    server_cmd = [
        str(cfg.dotnet),
        "tModLoader.dll",
        "-server",
        "-world",
        world_arg,
        "-players",
        "4",
        "-port",
        str(port),
        "-noupnp",
        "-lang",
        "en-US",
    ]
    # THE OWNERSHIP BLOCK OPENS AT THE FIRST SPAWN, NOT AT THE FIRST WAIT.
    #
    # It used to start below, after both processes were already running. The
    # window that left is small and entirely real: a client that cannot be
    # started leaves the server up, and so does a KeyboardInterrupt arriving
    # between the two - the very interrupt the comment below cites as the case
    # that matters most. A leak the block was written to close, one statement
    # above where the block began.
    spawned = False
    try:
        _spawn(cfg, server_cmd)
        spawned = True

        if mode == "server_client":
            client_cmd = _client_join_cmd(cfg, port, player)
            _spawn(cfg, client_cmd)

        _wait_ready(cfg, mode=mode, player=player, timeout=timeout, port=port)
    except BaseException as failure:
        # WHOEVER SPAWNS OWNS THEM UNTIL IT CAN HAND THEM BACK.
        #
        # This used to raise straight out. The processes it had just started
        # stayed up held by nobody: `launch` never returned, so no Session ever
        # reached the caller, and `stop()` answered "no session was running" and
        # killed nothing. The orphan then poisoned the NEXT launch, which refuses
        # to start over a running game - so one readiness timeout cost two
        # failures and a manual hunt through tasklist.
        #
        # BaseException rather than Exception: a KeyboardInterrupt or a timeout
        # during a five-minute wait is exactly when this matters most, and those
        # do not derive from Exception.
        # Tolerant of a broken query HERE, unlike everywhere else: this is the
        # unwind of a launch that already failed, and raising would replace
        # the error that explains why. So the note says it instead.
        salvage = _pid_table(cfg)
        if salvage is None:
            salvage = {}
            if spawned:
                failure.add_note(_UNWIND_BLIND)
        session.started = set(salvage) - existing
        session.stamps = {pid: salvage[pid] for pid in session.started}
        try:
            stop(cfg, session)
        except SessionError as leak:
            # ATTACHED TO THE ORIGINAL FAILURE, NOT RAISED OVER IT. Why the
            # launch failed is what the caller has to act on; that a process
            # also survived the cleanup is something they need told, not
            # something that should replace it. Raising here would swap a
            # readiness timeout - with its mode-specific advice - for a message
            # about pids, and the reason the game never came up would be gone
            # from the top of the traceback.
            failure.add_note(str(leak))
        raise

    # THE ADOPTION WINDOW IS A STATED LIMIT of the pid diff: anything that
    # started tModLoader during the wait - up to `timeout` seconds - lands in
    # this set, including a developer opening their own game mid-launch, and
    # `stop` will later kill it. The creation stamps recorded beside the pids
    # pin `stop` to these processes; they cannot pin the diff to OUR spawns,
    # because nothing but the command line distinguishes those, and matching
    # command lines across the interop boundary is a guess this module has
    # been burned by before. Raises rather than owning nothing when the query
    # breaks at this one moment: a session claiming pids it never read would
    # make `stop` a silent no-op, which is the worse lie.
    table = _pid_table(cfg)
    if table is None:
        raise SessionError(
            "the game launched and became ready, but the process query failed "
            "before this session could record what it started - so nothing "
            "owns those processes and `stop` cannot find them. Close the game "
            "by hand (or fix powershell.exe and launch again); the next "
            "launch refuses while any tModLoader is running."
        )

    session.started = set(table) - existing
    session.stamps = {pid: table[pid] for pid in session.started}
    return session


def join(
    cfg: Config, session: Session, player: str, *, timeout: float = 300.0
) -> Session:
    """Bring a SECOND client into a session that is already running.

    The protocol has supported several clients since per-player naming - every
    request carries an address and every answer carries a token - and the
    LIFECYCLE supported exactly one. So the arrangement two whole releases
    exist to make safe was, from this harness, unreachable: the only way to
    get a second client was to spawn it by hand, which is what
    `tests/live_capture_check.py` did.

    Lifted from that function, with the three things it got away with in a
    test and should not do here.

    IT WAITS FOR A CLIENT, NOT FOR A PID. The lifted version watched for a new
    tModLoader pid and called it done. A pid says a process started - not that
    a character loaded, that the join was accepted, or that a world is under
    it. `launch` holds its own client to a live, world-ready heartbeat and so
    does this.

    IT WATCHES THE TOKENED NAME ONLY - see `_client_is_ready`, which is where
    that reasoning lives, because it is the difference between waiting for
    this client and accepting the one that is already here.

    IT REFUSES A DUPLICATE CHARACTER. Two clients under one name share a
    player token, so their heartbeat, reply, diag and shot drop box are one
    filename each - the exact collision per-player naming removed, reachable
    again through the tool that adds clients. Terraria would also kick one of
    them, but a kick arrives as a readiness timeout that names nothing.

    THE PIDS GO INTO `session.started`, which is the whole of teardown: `stop`
    kills exactly what a session started, so a client this harness spawned and
    did not record is a game left running that nothing owns. `stop` needs no
    knowledge of joining at all.
    """
    if session.mode != "server_client":
        raise SessionError(
            f"this session is {session.mode!r}, which has no server for a "
            "client to join. Only `server_client` runs one."
        )

    problem = _player_problem(player)
    if problem:
        raise SessionError(problem)

    _refuse_nan(SessionError, timeout=timeout)

    # Case-insensitively, because the mod compares a target to its own name
    # that way: `n43n` and `N43N` are one client to the game, and would be one
    # client here too - answering each other's requests - while being two
    # different player tokens and therefore two sets of files.
    taken = list(session.clients)
    if any(same_address(player, name) for name in taken):
        raise SessionError(
            f"{player!r} is already in this session (it has {taken}). Two "
            "clients under one character name share a player token, so their "
            "heartbeat, reply, diag and shot would each be one file between "
            "them - and the game will kick one of them besides."
        )

    # `launch`'s stale-artifact rule, for the one player this call adds. A
    # previous session's client under this name left its tokened heartbeat
    # world-ready and fresh for HEARTBEAT_MAX_AGE after its `stop`, and
    # `_client_is_ready` reads exactly that file - so without this a re-join
    # returned "ready" before the client it just spawned had loaded at all.
    # After the duplicate check, so a refused join deletes nothing a running
    # client owns; only this player's names, so the session's own are kept.
    _clear_addressed_artifacts(
        cfg, artifacts_for(cfg.mod_name, player), on_server=False
    )

    before = _tml_pids(cfg)
    client_cmd = _client_join_cmd(cfg, session.port, player)

    # SAME OWNERSHIP RULE `launch` HAS, and for the same reason: whoever spawns
    # owns the process until it can hand it back. A client that starts and
    # never becomes ready would otherwise stay up held by nobody, because this
    # function never returned and the session never learned its pid.
    spawned = False
    try:
        _spawn(cfg, client_cmd)
        spawned = True

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if _client_is_ready(cfg, player):
                break
            time.sleep(2)
        else:
            raise SessionError(
                f"{player!r} did not report a live, world-ready heartbeat "
                f"within {timeout:.0f}s at "
                f"{cfg.artifact(artifacts_for(cfg.mod_name, player).heartbeat, server=False).name}. "
                "The client requires Steam to be running and logged in; after "
                "that, suspect the join rather than the client's startup - a "
                "wrong port, a refused connection, or a character name the "
                "server rejected."
            )
    except BaseException as failure:
        # Through `stop`, not a second kill path: it is the one place that
        # issues taskkill, waits out the settle and CHECKS for survivors, and
        # a hand-rolled kill here would be a quieter version of it that agrees
        # today. Aimed at a throwaway session holding only what THIS call
        # started, so a failed join cannot take down the client that was
        # already running.
        stranded_table = _pid_table(cfg)
        if stranded_table is None:
            stranded_table = {}
            if spawned:
                failure.add_note(_UNWIND_BLIND)
        stranded = set(stranded_table) - before
        if stranded:
            throwaway = Session(
                cfg=cfg,
                mode=session.mode,
                port=session.port,
                player=player,
                world=session.world,
                started=stranded,
                stamps={pid: stranded_table[pid] for pid in stranded},
            )
            try:
                stop(cfg, throwaway)
            except SessionError as leak:
                # Still running, so the REAL session takes it over: dropped
                # here it would be a client that `stop` cannot reach.
                session.started |= throwaway.started
                session.stamps.update(
                    {pid: stranded_table[pid] for pid in throwaway.started}
                )
                # Attached, not raised over - same rule `launch` follows. Why
                # the join failed is what the caller acts on; that a process
                # also survived cleanup is something they need told, not
                # something that should replace it.
                failure.add_note(str(leak))
        raise

    # Strict for `launch`'s reason: a joined client this session cannot find
    # later is a game nothing owns.
    table = _pid_table(cfg)
    if table is None:
        raise SessionError(
            "the client joined and became ready, but the process query failed "
            "before this session could record its pid - so `stop` cannot find "
            "it. Close that client by hand, or fix powershell.exe and retry "
            "the join under a fresh session."
        )

    arrived = set(table) - before
    session.started |= arrived
    session.stamps.update({pid: table[pid] for pid in arrived})
    session.joined.append(player)
    return session


def _wait_ready(
    cfg: Config, *, mode: str, player: str, timeout: float, port: int | None = None
) -> None:
    """Block until the heartbeat says a world is live AND is recent.

    Both conditions, because they fail differently: a stale-but-ready heartbeat
    means the process died after loading, and a fresh-but-not-ready one means it
    is still loading. Checking only existence conflates them, which is exactly
    how a harness once sailed past three gates on a killed client's file.

    THE CLIENT HALF IS DISCOVERED, NOT NAMED - but only among the two names
    THIS launch's client can legitimately write. A client's heartbeat is
    `<mod>-hooks.txt` before it has a character and `<mod>-hooks-<token>.txt`
    from the moment one loads - and a world becomes ready at EXACTLY the
    moment a character exists, so a check pinned to the unsuffixed path can end
    up watching the file the mod has just stopped writing. The same failure
    reaches here from the other direction too: `-player <name> -join` can mean
    the client's very first heartbeat is already the per-player one, so the
    unsuffixed file may never exist at all. Either way a fixed path goes stale
    or empty on a game that is running perfectly, and `launch` times out on it.

    NOT a directory-wide `heartbeat.client_files` walk, though: that would also
    accept a DIFFERENT player's leftover heartbeat from a previous session.
    `_clear_stale_artifacts` deliberately does not delete other players'
    files (see its docstring) - so stop player A, launch player B inside
    HEARTBEAT_MAX_AGE of that stop, and A's `<mod>-hooks-<A-token>.txt` is
    still on disk, world-ready and fresh. A glob over every name would read
    it as B's client and return before B's client has loaded at all. So the
    candidate set is fixed to exactly the two names PLAYER could be writing
    under - discovered between those two, not among every name that exists.
    """
    per_player_name = artifacts_for(cfg.mod_name, player).heartbeat
    per_port_name = artifacts_for_server(cfg.mod_name, port).heartbeat

    def _client_candidates() -> list[Path]:
        return [
            cfg.artifact(cfg.artifacts.heartbeat, server=False),
            cfg.artifact(per_player_name, server=False),
        ]

    # THE SERVER IS DISCOVERED BETWEEN TWO NAMES FOR THE CLIENT'S REASON AND
    # ONE OF ITS OWN. A server that can read its own `-port` writes
    # `<mod>-hooks-port7810-server.txt`; one that cannot - started by hand, or
    # running a responder vendored before server addresses existed - writes the
    # unsuffixed `<mod>-hooks-server.txt` it always did. Accepting only the
    # tokened name would turn that second case from a degradation into a hard
    # failure at `launch`, which is the worst place to discover a version skew:
    # the error is a readiness timeout, and it names the heartbeat rather than
    # the responder that is a copy behind. `artifacts_for_server(port=None)`
    # collapses to the unsuffixed name, so a session with no port simply has
    # one candidate twice rather than a special case here.
    def _server_candidates() -> list[Path]:
        return [
            cfg.artifact(cfg.artifacts.heartbeat, server=True),
            cfg.artifact(per_port_name, server=True),
        ]

    def _any_ready(paths: list[Path]) -> bool:
        return any(_heartbeat_ready(p) for p in paths)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        server_ready = _any_ready(_server_candidates())
        client_ready = mode != "server_client" or _any_ready(_client_candidates())
        if server_ready and client_ready:
            # A short settle after world-ready: the mod refuses commands until a
            # world has been live a few seconds, because serving one at the
            # instant capture first becomes possible crashed the engine once.
            time.sleep(5)
            return
        time.sleep(2)

    server_found = [p for p in _server_candidates() if p.is_file()]
    server_live = [p for p in server_found if heartbeat_is_live(p)]
    if server_live:
        missing = []
    elif server_found:
        missing = [p.name for p in server_found]
    else:
        # Both names, so the reader can see WHICH ones were watched - a
        # responder a copy behind writes only the first, and a reader who has
        # never heard of the second learns it exists from this line.
        missing = [p.name for p in _server_candidates()]

    # A client is "missing" when NO name it could be writing under - suffixed
    # or not - is live. That is a different question from whether one of the
    # names it found is world-ready in time, which is a legitimate still-
    # loading timeout rather than an absence.
    client_missing = False
    if mode == "server_client":
        # `_client_candidates()` always returns both names it computed,
        # whether or not either exists - unlike a glob, which only returns
        # what is actually on disk. "found" here means "exists", so the
        # not-found/went-stale distinction still asks the filesystem.
        found = [p for p in _client_candidates() if p.is_file()]
        live = [p for p in found if heartbeat_is_live(p)]
        client_missing = not live
        if not found:
            # Distinguished from a name that appeared and went stale: "never
            # wrote one" and "wrote one, then died" are different diagnoses,
            # and a check that can find nothing has to say which happened.
            missing.append("no client heartbeat of any name appeared")
        else:
            missing.extend(p.name for p in found if not heartbeat_is_live(p))

    # NOTHING IS MISSING: every side this mode needs has a live heartbeat, and
    # the wait ran out because no world loaded. That is "still starting up" -
    # `heartbeat.diagnose`'s name for it - not an absence, and it used to fall
    # through to "no live heartbeat (missing or stale: [])" and the hint below
    # that blames the join for a server that is plainly reporting.
    if server_live and not client_missing:
        watched = [*server_live, *(live if mode == "server_client" else [])]
        loading = [p.name for p in watched if not _heartbeat_ready(p)]
        raise SessionError(
            f"no world loaded within {timeout:.0f}s, though every heartbeat "
            f"is live (live, world not ready: {loading}). Nothing has failed - "
            "the game is running and still loading the world. Wait, or raise "
            "the launch timeout; if it never loads, the server log says why."
        )

    # THE ADVICE HAS TO MATCH THE MODE THAT FAILED.
    #
    # This used to blame Steam unconditionally. In `server` mode there is no
    # client, so that sentence named a cause which could not apply - and it
    # cost a real debugging session: Steam genuinely WAS down, the advice fit
    # the client failure, so the identical server-mode failure was filed under
    # the same cause. Bringing Steam up fixed one and not the other, which is
    # the only reason the wrong attribution surfaced at all.
    if client_missing:
        hint = (
            "The client requires Steam to be running and logged in - check that "
            "first, it is the usual cause."
        )
    else:
        # THE CLIENT IS UP AND THE SERVER IS NOT - which is a different failure
        # from the one above, and used to be described with a sentence written
        # for `server` mode: "no client is involved in this mode". One IS
        # involved here; it is the half that worked.
        #
        # A server only starts ticking once somebody connects (NO_EMPTY_SERVER),
        # so the thing to suspect is the JOIN, not the server's startup: it can
        # be listening, with the world open, and still be silent because nothing
        # reached it.
        hint = (
            "The client is up but the server is not reporting. Steam is NOT the "
            "likely cause - a server stays silent until a client actually joins "
            "it, so suspect the join rather than the server's startup: a wrong "
            "port, a refused connection, or a character name that was kicked. "
            "The server can be listening with the world loaded and still never "
            "answer, because nothing has connected to make it tick."
        )

    raise SessionError(
        f"no live heartbeat within {timeout:.0f}s (missing or stale: {missing}). "
        f"The game may have failed to start - check the logs. {hint}"
    )


def stop(
    cfg: Config, session: Session | None, *, settle: float = KILL_SETTLE
) -> list[int]:
    """Kill only the processes this session started. Returns the pids VERIFIED gone.

    `settle` is how long a killed process may take to leave the process table.
    It is an ARGUMENT because every other timed thing here takes one - `ask`,
    `launch`, `build`, `_await_text` - and this was the exception. A bound
    nothing can set is a bound nothing can check: the tests could not shorten
    it, so they reached for the only lever left and patched `time.sleep` to a
    no-op, which shortens nothing. The loop ends on `time.monotonic()`, so
    removing the sleep left the full wait in place and took away the only thing
    yielding during it - two tests spinning at full CPU for ten seconds each.

    Surgical on purpose. A developer usually has their own game open, and a
    teardown that killed every tModLoader it could find would take it with them.

    ISSUING A KILL IS NOT EVIDENCE THAT ANYTHING DIED. This used to append each
    pid to its result as soon as taskkill returned. The exit code is ignored on
    purpose - a pid that died between the listing and the kill exits non-zero,
    and that is the outcome we wanted - but the same ignoring absorbed the
    opposite case, a kill that is refused while the process carries on. What
    came back was a list of the right shape that read as a completed teardown,
    and the mistake surfaced later and elsewhere: as the NEXT launch refusing
    to start over a game nobody remembered leaving open.

    So the result is read back off the process table, which is the thing the
    claim has to be true about - the same move as numbering captures from the
    directory rather than from a counter. Anything still there stays in
    `session.started`, because a survivor that has lost its owner is exactly
    the orphan the launch path already paid for once, arriving by the opposite
    route: there it was never owned, here ownership was given up while the
    process was still alive.
    """
    if session is None:
        return []

    _refuse_nan(SessionError, settle=settle)

    # Strict: a broken query here must NOT read as "nothing to kill". It did -
    # aimed at nothing, killed nothing, returned [] as success, and the caller
    # released a session that left a running game owned by nobody. The session
    # is untouched on this raise, so `stop` retries cleanly.
    table = _pid_table(cfg)
    if table is None:
        raise SessionError(
            "the process query failed, so whether this session's game is "
            "still running is unknown. Nothing was killed and the session is "
            "kept - fix powershell.exe (or check the machine's load) and call "
            "`stop` again."
        )

    # A live pid is aimed at only when its CREATION TIME matches the one
    # recorded at adoption. Windows recycles pids, so a session client that
    # died on its own can hand its number to the developer's own hand-started
    # game - and killing by number alone would take it. A recycled pid's
    # original process is dead, which is this function's definition of done,
    # so it simply leaves the set.
    recycled = {
        pid
        for pid in session.started & set(table)
        if not _same_process(session.stamps.get(pid), table.get(pid))
    }
    session.started -= recycled
    for pid in recycled:
        session.stamps.pop(pid, None)

    aimed = sorted(session.started & set(table))

    for pid in aimed:
        try:
            subprocess.run(
                [str(cfg.taskkill), "/F", "/PID", str(pid)],
                # Not the server's JSON-RPC stdin - see `_pid_table`.
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=30,
                # See the docstring: the exit code cannot distinguish the two
                # failures that matter, so nothing is concluded from it.
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            # Not skipped past - a kill that could not even be issued leaves a
            # live process, and the check below is what will say so.
            continue

    # Terminating is not instantaneous: /F asks Windows to end the process and
    # returns before the table has caught up. Verifying immediately would
    # report a successful kill as a survivor, which is a false alarm about the
    # one thing this function now exists to be trusted on.
    #
    # The poll never outlasts what is left of the settle, so the loop cannot
    # overshoot its own bound and cannot spin: every iteration either sleeps or
    # ends.
    #
    # Survivors are stamp-checked the same way `aimed` was: Windows can hand a
    # just-killed pid to a new process inside this very window, and a number
    # that came back as somebody else is a kill that WORKED.
    def _still_ours() -> set[int]:
        checked = _pid_table(cfg)
        if checked is None:
            raise SessionError(
                "the process query failed while verifying the stop, so which "
                "of the killed pids are gone is unknown. The session is kept; "
                "call `stop` again to re-verify."
            )
        return {
            pid
            for pid in aimed
            if pid in checked
            and _same_process(session.stamps.get(pid), checked.get(pid))
        }

    deadline = time.monotonic() + settle
    survivors = _still_ours()
    while survivors:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(SETTLE_POLL, remaining))
        survivors = _still_ours()

    # NOT an unconditional unlink. The trigger is shared with the other
    # session, and a teardown that deleted it took that session's in-flight
    # request with it - see `_release_trigger`. EVERY client this session ran,
    # because the kill above was aimed at each, not only at its own player's.
    for player in session.clients:
        _release_trigger(cfg, player=player, port=session.port)

    session.started = survivors
    _reap()

    if survivors:
        raise SessionError(
            f"taskkill was issued for {aimed}, but {sorted(survivors)} is still "
            f"running {settle:.0f}s later. Those pids remain owned by this "
            "session, so calling `stop` again will retry them - but if they "
            "survive that too, end them yourself: a leftover game holds the "
            ".tmod against the next build and makes the next launch refuse to "
            "start over a process nobody remembers starting."
        )

    return aimed
