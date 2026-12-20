"""Reading the mod's heartbeat, and saying WHICH KIND OF SILENCE it is.

WHY THIS IS A TOOL AND NOT AN IMPLEMENTATION DETAIL

`session.launch` already reads this file — it is how readiness is decided, and
it has been read here since before there was a parser for it. What it does with
the file is collapse it to one bit and throw the rest away: either a live
heartbeat reporting a live world appeared inside the timeout, or it did not.

That bit is the right thing for `launch` to block on and the wrong thing to
report, because a launch that fails is exactly when the discarded detail is the
answer. The caller gets `no live heartbeat within 300s` — which names the
symptom and none of the four different causes:

    absent                  nothing ever wrote one. The mod is not loaded, is
                            not enabled, or was built without the dev bridge.
    present but stale       the process wrote one and then died.
    live, world not ready   still loading. Wait longer; nothing is wrong.
    live, ready, not armed  loaded and answering, bridge not listening.

Those need four different actions, and they arrived as one sentence about a
timeout. Five minutes to learn that something is slow, when the file on disk
said `armed: False` the whole time.

Deliberately reads OFF DISK rather than through a session. A failed `launch`
raises, so there IS no session at the moment this is worth asking — a tool that
required one could never answer the question it exists for.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG
from typing import Any

from . import diag
from .triggers import HEARTBEAT_MAX_AGE, PLAYER_TOKEN_GRAMMAR


def client_files(save_dir: Path, mod_prefix: str) -> list[Path]:
    """Every CLIENT heartbeat in this directory, sorted by name.

    Two forms are accepted and both are real:

    - `<mod>-hooks-<token>.txt` — a client with a character
    - `<mod>-hooks.txt` — a client that is up and has not got one yet

    `<mod>-hooks-server.txt` is excluded by construction rather than by a
    special case: `-server` is not a token, because a token ends in four hex
    characters and `server` does not. A looser glob would report the dedicated
    server as a client, which is the diagnosis this tool exists to keep apart.
    """
    pattern = re.compile(
        rf"\A{re.escape(mod_prefix)}-hooks(-{PLAYER_TOKEN_GRAMMAR})?\.txt\Z"
    )
    if not save_dir.is_dir():
        return []
    return sorted(
        (e for e in save_dir.iterdir() if pattern.match(e.name)), key=lambda p: p.name
    )


def server_file(save_dir: Path, mod_prefix: str) -> Path:
    """The dedicated server's heartbeat in this directory, under either name.

    MOD_CONTRACT.md: a server writes `<mod>-hooks-port<N>-server.txt`, `<N>`
    the `-port` on its own command line, and falls back to the plain
    `<mod>-hooks-server.txt` only when it cannot read one. `launch` always
    passes `-port`, so the addressed name is the one every server this harness
    starts writes. Reading only the plain name reported a live server as never
    having loaded the mod.

    Discovered rather than named because a reader off disk has no session and
    so no port. Where several are present - a plain file a pre-address
    responder left beside an addressed one, or a previous port's - the most
    recently written is the one a running server is still writing. With none,
    the plain name comes back so `read` reports it absent.
    """
    plain = save_dir / f"{mod_prefix}-hooks-server.txt"
    pattern = re.compile(
        rf"\A{re.escape(mod_prefix)}-hooks(-port[0-9]+)?-server\.txt\Z"
    )
    if not save_dir.is_dir():
        return plain
    found = [e for e in save_dir.iterdir() if pattern.match(e.name)]
    if not found:
        return plain

    def written(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except (OSError, ValueError):
            # Present and refusing to answer: still a candidate, so `read`
            # can say "present but unreadable" when it is the only one.
            return float("-inf")

    return max(sorted(found, key=lambda p: p.name), key=written)


def player_of(filename: str, mod_prefix: str) -> str | None:
    """The token in a client heartbeat's name, or None for the unsuffixed form.

    Returns the TOKEN, not the character name — the name cannot be recovered,
    the slug is lossy and the hash is one way. Callers that want a name have
    the session's; this is for telling two clients apart on disk.
    """
    stem = filename[len(mod_prefix) + len("-hooks") : -len(".txt")]
    return stem.lstrip("-") or None


@dataclass(frozen=True)
class Heartbeat:
    """One side's heartbeat, with the three questions kept apart.

    `present`, `live` and `world_ready` are separate fields rather than one
    status because they fail independently and each rules out a different fix.
    Collapsing them is what `launch` does internally and what makes its timeout
    message unactionable.
    """

    side: str
    present: bool
    live: bool
    age: float | None
    fields: dict[str, Any]

    @property
    def world_ready(self) -> bool:
        """Whether the CONTENTS claim a world is loaded.

        A bool because `diag.parse` now types it as one. It was a truthy
        `"False"` string until the parser learned this file's shapes.
        """
        return self.fields.get("world-ready") is True

    @property
    def armed(self) -> bool:
        """Whether the mod says its trigger bridge is listening."""
        return self.fields.get("armed") is True


def side_of(fields: dict[str, Any]) -> str:
    """Which side wrote this heartbeat, from the mod's own account of itself.

    `dedServ` rather than the filename. The name is this harness's convention
    and the field is the mod's statement, and where those two disagree the mod
    is right — the same reason `diag.side_of` reads the `side` line instead of
    inferring from netmode.
    """
    dedicated = fields.get("dedServ")
    if dedicated is True:
        return "server"
    if dedicated is False:
        return "client"
    return "unknown"


def read(
    path: Path, *, now: float | None = None, max_age: float = HEARTBEAT_MAX_AGE
) -> Heartbeat:
    """Read one heartbeat file, whether or not it exists.

    An absent file is a Heartbeat with `present=False`, not an exception. "No
    heartbeat" is the single most informative answer this can give — it is the
    difference between a mod that is slow and a mod that was never loaded — so
    it is returned as data rather than raised as a failure to answer.

    ONE stat decides both questions, absent and age. It was `is_file()` and
    then `stat()`, and `is_file()` re-raises every errno but not-found (EACCES
    included) on 3.12 and 3.13 - so the guard written for a file that "cannot
    be stat'd" never ran, and one unreadable heartbeat raised out of a tool
    that reads every side's. Where something is there and refuses to answer,
    the answer is present-but-unreadable, never absent: "absent" names a fix
    (enable the mod) for a fault that is not there.
    """
    absent = Heartbeat(side="unknown", present=False, live=False, age=None, fields={})
    try:
        st = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return absent
    except ValueError:
        # An embedded NUL: a name no file can have.
        return absent
    except OSError:
        # Something is there and cannot be stat'd - EACCES, a symlink loop.
        # Report it as present-but-unreadable rather than inventing an age: a
        # made-up 0.0 would read as the freshest possible heartbeat.
        return Heartbeat(side="unknown", present=True, live=False, age=None, fields={})
    if not S_ISREG(st.st_mode):
        # A directory or a FIFO under the heartbeat's name is not a heartbeat,
        # and reading a FIFO would block a diagnostic on a writer that may
        # never come.
        return absent

    age = (now if now is not None else time.time()) - st.st_mtime

    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        # Deleted or locked between the stat above and this read - another
        # launch's stale-artifact clear taking the unsuffixed slot, most
        # likely. The stat guard above already names the right
        # answer for a file that stops cooperating mid-read: present but
        # unreadable, never an exception out of a diagnostic.
        return Heartbeat(side="unknown", present=True, live=False, age=None, fields={})

    fields = diag.parse(text)
    return Heartbeat(
        side=side_of(fields),
        present=True,
        live=age <= max_age,
        age=age,
        fields=fields,
    )


def diagnose(hb: Heartbeat) -> str:
    """One line naming which silence this is, and what to do about it.

    A convenience over the fields, never a replacement for them — the fields
    ride along in the same result. A summary that was the only output would put
    this module in the business of being believed rather than checked, and the
    whole reason it exists is that something upstream collapsed this file to a
    single bit.
    """
    if not hb.present:
        return (
            "no heartbeat on disk. The mod is not loaded, is not enabled in "
            "this install, or was built without the dev bridge. `build_mod` "
            "and the mod list say which."
        )
    # Staleness first whenever the age is KNOWN: it is read off the mtime, not
    # the contents, so empty contents do not unsay it. `File.WriteAllText`
    # truncates before it writes, and a game killed in that window leaves an
    # empty file whose age is the only thing it can still say - that the game
    # is gone. Only a reading with no age at all is merely "unreadable".
    if not hb.live and hb.age is not None:
        return _stale(f"{hb.age:.0f}s")
    if not hb.fields:
        return "heartbeat present but unreadable."
    if not hb.live:
        return _stale("unknown")
    if not hb.world_ready:
        return (
            "heartbeat is live but no world is loaded — still starting up. "
            "Nothing is wrong yet; wait, or raise the launch timeout."
        )
    if not hb.armed:
        return (
            "world is loaded but the trigger bridge is not armed, so commands "
            "will not be answered."
        )
    return "live, world loaded, bridge armed — this side can answer."


def _stale(age: str) -> str:
    return (
        f"heartbeat is stale ({age} old). The file survives the process, "
        "so this is a game that ran and is no longer running."
    )
