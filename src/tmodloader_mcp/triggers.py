"""The trigger-file protocol: ask a running game something, wait for its answer.

HOW IT WORKS, AND WHY IT IS A FILE

The game is asked by WRITING A FILE it polls, not by sending it input. No
synthetic keystrokes, no window focus, and — the reason it exists — nothing that
can be fooled by another window sitting on top of the game. OS-level capture was
tried first and returned a picture of Discord.

Both sides of a session share one save directory, so the server's artifacts are
suffixed. A request can be ADDRESSED (`diag@n43n`) to name one player among
several clients sharing a trigger file. This harness addresses every request to
its own player by default — see `Session.ask` — so writing an address here is
how one session reaches a client OTHER than its own.

The waiting is here rather than in each caller because getting it wrong is easy
and quiet: the shell version of this loop was hand-written per harness, and the
mistakes were a `pkill` pattern that matched its own command line and a poll
that read a heartbeat left behind by a process that had already been killed.
"""

from __future__ import annotations

import hashlib
import re
import stat
import time
from dataclasses import dataclass
from pathlib import Path

from .commands import CommandSet

#: A mod name that can be a filename prefix. Letters and digits only, which is
#: what tModLoader internal names are: the prefix lands in filenames and inside
#: the capture-matching pattern, so a separator would build a path instead of a
#: name and a dot would widen the pattern.
MOD_NAME = re.compile(r"\A[A-Za-z0-9]+\Z")

#: A slug plus four hex of MD5. Pinned here as a constant because
#: `captures.capture_pattern` has to embed the SAME grammar to stay
#: unambiguous against the three-digit index that follows it, and two
#: hand-written copies of a regex are two regexes.
PLAYER_TOKEN_GRAMMAR = r"[a-z0-9][a-z0-9-]*-[0-9a-f]{4}"

#: A request id as it rides on a payload: `#r-` then 4-32 lowercase hex. The
#: shape is deliberately unlikely as prose - a bare `#beef` inside a free-text
#: argument is four hex characters somebody typed, and a marker loose enough
#: to strip it would silently change what `say` says. Anchored to the END,
#: because the id is appended last, after the target.
_REQUEST_ID = re.compile(r"#(r-[0-9a-f]{4,32})$")

_NON_ALNUM = re.compile(r"[^a-z0-9]+")

#: Every character .NET's `char.IsWhiteSpace` accepts, which is what its
#: `Trim()` and `string.IsNullOrWhiteSpace` use. NOT Python's `str.isspace`:
#: that also counts U+001C-U+001F (the information separators), so stripping
#: with Python's rule removes characters the mod keeps. The same list is
#: asserted against the real runtime in
#: `DevCommandsTests.TheWhitespaceTheHarnessModelsIsExactlyCharIsWhiteSpace`.
_DOTNET_WHITESPACE = (
    "\t\n\v\f\r \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)


def _dotnet_trim(text: str) -> str:
    """`text.Trim()` as .NET does it."""
    return text.strip(_DOTNET_WHITESPACE)


def _dotnet_lower(text: str) -> str:
    """`text.ToLowerInvariant()` as .NET does it on ICU (Linux, and Windows 10+).

    One character to one character, which Python's `str.lower` is not in two
    places: it maps U+0130 to `i` plus a combining dot, and it lowers a
    word-final capital sigma to the final form. .NET's invariant casing leaves
    U+0130 unchanged (deliberately, to match NLS) and has no final-sigma rule.
    Lowering each character alone removes the sigma context; U+0130 is the one
    character whose lowercase in Python is more than one character.
    """
    return "".join(c if c == "\u0130" else c.lower() for c in text)


def _dotnet_ordinal_fold(text: str) -> str:
    """`text` with case folded as .NET's `StringComparison.OrdinalIgnoreCase` does.

    One character to one character: its SIMPLE uppercase. `str.casefold` is the
    full Unicode folding, which also expands (`ß` to `ss`), so it calls names
    equal that the mod holds apart. `str.upper` expands too, and where it does
    the simple mapping, if there is one, is the titlecase (`ᾳ` to `ᾼ`).

    U+0131 and U+017F are the two .NET excludes by hand, so that `ı` is not `I`
    and `ſ` is not `S`. Compared with .NET 8 over every code point: the same
    characters are equal on both sides, with none left over.
    """

    def upper(char: str) -> str:
        if char in "\u0131\u017f":
            return char
        for mapped in (char.upper(), char.title()):
            if len(mapped) == 1:
                return mapped
        return char

    return "".join(map(upper, text))


def same_address(left: str, right: str) -> bool:
    """Whether the mod takes two spellings for one addressee.

    `DevRequest.IsFor` decides who a request is for, with `OrdinalIgnoreCase`.
    Every place this side asks the same question asks it here, because a looser
    answer deletes, or waits on, a request that belongs to somebody else.
    """
    return _dotnet_ordinal_fold(left) == _dotnet_ordinal_fold(right)


def _dotnet_utf8(name: str) -> bytes:
    """`name` as the bytes .NET's `Encoding.UTF8.GetBytes` gives for it.

    The mod hashes a .NET string and this hashes a Python one, so the token
    only matches if both produce the same bytes. They differ on an UNPAIRED
    surrogate, which either kind of string can hold and UTF-8 cannot encode.
    A name reaches here from JSON an MCP client sent, and `"\\ud800"` decodes
    to one. Python's `encode("utf-8")` raises on it. .NET writes U+FFFD
    (EF BF BD) for each unpaired surrogate, and joins a high surrogate
    followed by a low one into the single character they spell.

    A round trip through UTF-16 does both: `surrogatepass` lets every
    surrogate through as two bytes, and `replace` on the way back joins the
    pairs and turns each unpaired one into U+FFFD. `surrogatepass` alone
    would stop the crash, but it hashes bytes the mod never writes, so the
    harness would wait for a file under a name the mod does not use.
    """
    return (
        name.encode("utf-16-le", "surrogatepass")
        .decode("utf-16-le", "replace")
        .encode("utf-8")
    )


def player_token(name: str | None) -> str | None:
    """A character name as a filename fragment, or None if there is no name.

    Lowercase, runs of non-alphanumerics collapsed to one `-`, trimmed, plus
    four hex of the MD5 of the ORIGINAL name, not the slug, as .NET encodes it
    to UTF-8 (`_dotnet_utf8`). That is the name's own UTF-8 unless it holds an
    unpaired surrogate.

    The hash is always present rather than only on collision. Adding it only
    when two names clash needs both sides to agree about WHEN, and they cannot
    see each other's players — the mod knows one name, the harness knows one
    name. A rule with one branch is a rule that cannot disagree.

    MD5 is a filename disambiguator, not a security boundary: nothing here
    depends on it being hard to collide deliberately.

    "Whitespace" and "lowercase" are .NET's (`_dotnet_trim`, `_dotnet_lower`),
    because the mod's spelling is the one the files are written under.
    """
    if not name or not _dotnet_trim(name):
        return None
    slug = _NON_ALNUM.sub("-", _dotnet_lower(name)).strip("-")
    digest = hashlib.md5(_dotnet_utf8(name), usedforsecurity=False).hexdigest()[:4]
    # A name of pure punctuation slugs to "". `player` rather than nothing,
    # because the bare digest does not match PLAYER_TOKEN_GRAMMAR - and a token
    # the grammar rejects is a file `captures` and heartbeat discovery cannot
    # see, which is a silent disappearance rather than an error.
    return f"{slug or 'player'}-{digest}"


def server_address(port: int | None) -> str | None:
    """A dedicated server's address, or None if there is no port to name it by.

    BOTH THE TARGET AND THE TOKEN, one string. It is what a request written to
    the server's trigger is addressed to (`diag@port7810`) AND what names the
    answers that come back (`biomancy-diag-port7810-server.txt`). Two spellings
    of one identity would be one more place for the two languages to disagree,
    and nothing at runtime would notice them drifting — each side would compose
    its own and simply never meet.

    THE PORT, because it is the one value both sides hold independently with no
    handshake to get wrong: this harness passes `-port` when it launches the
    server, and `DevArtifacts.ServerAddress` reads the same argument back off
    the server's own command line. It is unique by construction too — two
    servers cannot bind one port, so two servers sharing a save directory
    cannot share an address.

    THE `port` PREFIX IS THE SECOND OF TWO GUARDS, and honestly it is the
    weaker one. `heartbeat.client_files` tells a client's heartbeat from the
    dedicated server's by matching `PLAYER_TOKEN_GRAMMAR` — a slug ending in a
    dash and four hex characters — and excludes the server BY CONSTRUCTION,
    because `server` does not end that way. A port CAN end that way: `7810` is
    four hex digits.

    Measured rather than argued, over the four spellings this could have had:
    only `<mod>-hooks-server-7810.txt` is read back as a client. That needs the
    side suffix BEFORE the token AND a bare port — either guard alone is
    enough, and the composition order is the one that would still hold if this
    prefix were dropped. So the prefix is belt and braces rather than the load
    bearing member it was first written up as. It earns its place on legibility
    instead: `diag@port7810` in a trigger file says what it is, and `diag@7810`
    reads like somebody's character name.

    A player really can be called `port7810`, and nothing here prevents it. The
    two kinds of address cannot collide anyway, and not because of how they are
    spelled: they are never read from the same file. A client polls
    `<mod>-capture.trigger` and a dedicated server polls
    `<mod>-capture-server.trigger`, so this form is only ever compared against
    a server and a character name only ever against a client.

    A PORT OUTSIDE 1-65535 NAMES NOTHING, on both sides. The mod's
    `DevArtifacts.ServerAddress` returns null for `port < 1 || port > 65535`,
    so a server launched on `-port 0` or `-port 70000` answers under the
    unaddressed names. Spelling `port70000` here would address requests and
    wait on answers the server never recognises as its own.
    """
    if port is None or port < 1 or port > 65535:
        return None
    return f"port{port}"


@dataclass(frozen=True)
class Artifacts:
    """The eight filenames a session works with: six agreed with the mod, two
    agreed only with another session.

    `capture_lock` and `capture_stamp` are the two. The mod neither reads nor
    writes either of them - they are held entirely between two of this
    harness's own sessions, to keep them from capturing in the same wall-clock
    second, and a mod author implementing this protocol implements the other
    six. They live here anyway because they are named off the same prefix and
    because `all` is what clears a save directory between runs.

    These were constants spelling `biomancy-`, which is how a tool for one mod
    stays a tool for one mod. They are DERIVED from the mod's internal name
    instead, and the rule was chosen so the derivation reproduces Biomancy's
    existing names exactly: tModLoader's internal name is the source folder
    name, and lowercasing it gives `biomancy-`.

    That mattered more than elegance. These names are a contract with C# that
    is already running; a prettier scheme would have renamed files the mod
    still writes, and the harness would have waited on a trigger nobody reads.
    """

    prefix: str
    #: What names this side's answers, or None when nothing does.
    #:
    #: NOT ALWAYS A PLAYER, which is why it is no longer called one. A client's
    #: is its player token; a dedicated server's is its address (`port7810`) —
    #: see `server_address`. None for a client that has not got a character
    #: yet, and for a server started without a `-port` to read. See
    #: MOD_CONTRACT.md: an unsuffixed heartbeat is not a legacy name, it MEANS
    #: "up, with nothing to be addressed by".
    token: str | None = None

    def _named(self, stem: str, ext: str) -> str:
        """`<prefix>-<stem>[-<token>].<ext>` — token before the extension.

        After, and `biomancy-diag.txt-n43n-003f` stops being a text file to
        anything that reads extensions.

        THE SIDE SUFFIX IS APPLIED AFTER THIS, by `Config.artifact`, giving
        `<prefix>-<stem>-<token>-server.<ext>`. The mod composes the same two
        pieces in `DevArtifacts.ForSide` and used to do it the other way round;
        the two agreed only while a server had no token, which is exactly what
        stopped being true. See `ADedicatedServerWithATokenMatchesTheHarnessesOrdering`.
        """
        token = f"-{self.token}" if self.token else ""
        return f"{self.prefix}-{stem}{token}.{ext}"

    @property
    def trigger(self) -> str:
        # NOT per player, deliberately. The trigger is how one client learns a
        # request is aimed at somebody else - `DevResponder` leaves a trigger
        # it is not addressed by exactly where it is, so the intended client
        # finds it on its own next poll. Per-player triggers would delete the
        # one part of multi-client that already worked.
        return f"{self.prefix}-capture.trigger"

    @property
    def capture_lock(self) -> str:
        # NOT per player, for the trigger's reason and one of its own: the
        # thing being serialised is Terraria's choice of output filename,
        # which is per SAVE DIRECTORY. A lock only one session can contend
        # for would serialise nothing.
        return f"{self.prefix}-capture.lock"

    @property
    def capture_stamp(self) -> str:
        """When the last capture's reply arrived, so the next one can miss it.

        Separate from the lock rather than written into it because it must
        OUTLIVE the lock: the holder releases immediately and the waiting is
        done by whoever comes next, which is what keeps a solo session from
        paying for a contention that never happened.
        """
        return f"{self.prefix}-capture.stamp"

    @property
    def result(self) -> str:
        return self._named("capture", "txt")

    @property
    def diag(self) -> str:
        return self._named("diag", "txt")

    @property
    def heartbeat(self) -> str:
        return self._named("hooks", "txt")

    @property
    def shot(self) -> str:
        return self._named("shot", "png")

    @property
    def commands(self) -> str:
        """What the mod says it serves, written at load rather than on request.

        The only one of these that is not a reply. The rest are a channel; this
        describes the channel, which is why the mod writes it unasked — see
        `commands.py` for why reading it replaced believing a copy of it.
        """
        return f"{self.prefix}-commands.txt"

    @property
    def all(self) -> tuple[str, ...]:
        """Every artifact, for the callers that clear them between runs.

        `commands` belongs here for the same reason the heartbeat does, and it
        is not housekeeping: a list left by a previous run would say "responder
        present" about a build that may no longer have one. Cleared first, its
        reappearance proves the mod loaded in THIS run.
        """
        return (
            self.trigger,
            self.capture_lock,
            self.capture_stamp,
            self.result,
            self.diag,
            self.heartbeat,
            self.shot,
            self.commands,
        )


def artifacts_for(mod_name: str, player: str | None = None) -> Artifacts:
    """The artifact names one mod writes and this harness reads, for a CLIENT.

    `player` is a RAW character name; the token rule is applied here so no
    caller has to remember to apply it, and so a caller cannot pass an
    already-tokenised name and get it tokenised twice.

    A dedicated server's names come from `artifacts_for_server` instead — its
    token is an address rather than a hashed name, and routing it through
    `player_token` would digest a value both sides have to spell identically.
    """
    return Artifacts(prefix=mod_name.lower(), token=player_token(player))


def artifacts_for_server(mod_name: str, port: int | None = None) -> Artifacts:
    """The same names for a DEDICATED SERVER, carrying its address.

    Only the answers pick the address up — the result, the diag dump, the
    heartbeat. The trigger, the command list and the two capture files stay
    untokened here exactly as they do for a client, and for the same reason:
    the trigger is how one server learns a request is aimed at the other, so a
    per-server trigger would make addressing meaningless. The split is free —
    `_named` is what applies the token, and those four names do not go through
    it.

    The command list is shared deliberately rather than by omission. Two
    servers out of one save directory are running one mod and publish identical
    lists, so a per-server copy would be two files that can only ever agree.
    """
    return Artifacts(prefix=mod_name.lower(), token=server_address(port))


#: How stale a heartbeat may be and still count as a live game, in seconds.
#: A heartbeat file outlives the process that wrote it, so existence alone
#: cannot distinguish "running" from "was running" — a harness once sailed past
#: three readiness checks on a killed client's leftover file and then failed
#: with a timeout that named the wrong thing.
HEARTBEAT_MAX_AGE = 45.0


class TriggerError(RuntimeError):
    """The request could not be made, or its answer never came."""


@dataclass(frozen=True)
class Reply:
    """What the game said, and whether it counts as success.

    `ok` is decided by the mod's own reporting convention: a reply beginning
    `ERROR` or `REFUSED` is a failure it is telling us about deliberately, and
    treating either as success is how a refused placement reads as a placement.
    """

    command: str
    text: str

    #: Something that happened on the way to this reply which the caller could
    #: not otherwise learn - currently only "a stale capture lock was broken".
    #: Deliberately NOT folded into `text`: `ok` and `refused` are decided by
    #: what `text` starts with, so anything prepended there changes how the
    #: game's own answer is read.
    note: str | None = None

    @property
    def ok(self) -> bool:
        return not self.text.startswith(("ERROR", "REFUSED", "IGNORED"))

    @property
    def refused(self) -> bool:
        """Distinguished from an error: the mod understood and said no."""
        return self.text.startswith("REFUSED")


@dataclass(frozen=True)
class Request:
    """A payload as the GAME will understand it, rather than as it was meant."""

    command: str
    target: str | None = None
    argument: str | None = None
    #: The request id the payload carries, or None. Purely a correlator: the
    #: mod echoes it as the reply's first line so a late reply to a timed-out
    #: request cannot be read as the answer to the next one. It never
    #: addresses and never argues - a payload without one is served exactly
    #: as it always was.
    request_id: str | None = None


def parse(payload: str) -> Request | None:
    """Read a payload back the way `DevCommands.Parse` will, or None for one it
    cannot parse at all — which the mod calls malformed.

    A MODEL of the mod's parser, kept here so this side can check that what it
    wrote means what it meant. The rules it mirrors, in order: the whole string
    is trimmed; an empty one is `capture`, because a bare `touch` of the trigger
    meant that before commands existed; the FIRST `@` splits off the target; the
    FIRST `:` in what remains splits off the argument; both are trimmed again; an
    empty half on either split is malformed; the command word is lowercased while
    the target keeps its case, being a player name shown back to a human.

    IT NO LONGER JUDGES WHETHER THE COMMAND EXISTS, and that is a correction
    rather than a relaxation. It used to return None for a word outside a
    hardcoded list, which stopped matching the mod the day the mod's own parser
    stopped deciding that too: a registry now answers it at dispatch, so `Parse`
    hands back the word as written and an unserved verb is refused with a
    message naming what IS served. A model that still rejected here would report
    "unparseable" for a payload the game parses perfectly and simply declines —
    two different answers, and the second is the one a caller can act on.
    Validity is asked of the published set, in `compose`.

    Being a model is the limit worth stating plainly: this catches a payload
    this module would read back differently from how it built it. It cannot
    catch the mod changing its GRAMMAR — only its vocabulary is published.

    "Trimmed" and "lowercased" mean .NET's `Trim` and `ToLowerInvariant`
    (`_dotnet_trim`, `_dotnet_lower`), not Python's: Python's strip more and
    lower some characters differently, and a model that hears a field shorter
    than the game does refuses payloads the game would read as meant.
    """
    text = _dotnet_trim(payload)

    # The id comes off FIRST, from the very end, because `compose` appends it
    # last - after the target. A tail the grammar rejects is payload and stays
    # exactly where it was written; see _REQUEST_ID for why the grammar is
    # narrow. Mirrors DevCommands.Parse, as every rule here must.
    request_id = None
    tagged = _REQUEST_ID.search(text)
    if tagged:
        request_id = tagged.group(1)
        text = text[: tagged.start()].rstrip(_DOTNET_WHITESPACE)

    if not text:
        # A bare tagged trigger is still the historical bare trigger - a
        # capture - now with an id to answer under.
        return Request("capture", request_id=request_id)

    target = None
    at = text.find("@")
    if at >= 0:
        target = _dotnet_trim(text[at + 1 :])
        text = _dotnet_trim(text[:at])
        if not target or not text:
            return None

    argument = None
    colon = text.find(":")
    if colon >= 0:
        argument = _dotnet_trim(text[colon + 1 :])
        text = _dotnet_trim(text[:colon])
        if not argument or not text:
            return None

    return Request(_dotnet_lower(text), target, argument, request_id)


def compose(
    command: str,
    target: str | None = None,
    argument: str | None = None,
    *,
    commands: CommandSet,
    request_id: str | None = None,
) -> str:
    """Build a trigger payload: `cmd`, `cmd:arg`, `cmd@who`, `cmd:arg@who` -
    each optionally suffixed `#<request_id>`.

    `request_id` is attached ONLY when the caller says so, and the caller says
    so only when the published command list advertises `# replies: tagged` -
    see `CommandSet.tagged_replies`. An old responder never sees an id it
    would read as part of a target, and an old harness against a new responder
    simply never sends one.

    Validated here so a typo is refused before it reaches a game that would
    simply not recognise it. The mod refuses an unserved verb rather than
    falling back to a capture, deliberately — but a refusal costs a round trip
    and only arrives if a game is running to give it.

    `commands` IS THE MOD'S OWN LIST, and is required rather than defaulted.
    This function used to check the word against a hardcoded twelve kept in this
    file, which made this side's idea of the mod a thing that could be wrong: a
    command the mod added was refused here as unknown, and one it removed was
    composed here and answered by nobody. There is deliberately no fallback
    list. A guess about which commands exist is exactly what this replaces, and
    a fallback would be that guess wearing a different name — when no list has
    been published, the honest answer is that no responder is running, which
    `commands.read` says in those words.

    THE COMMAND WORD WAS THE ONLY PART EVER CHECKED. Everything after it was
    pasted between delimiters and trusted, which left the two ways of being
    misheard that the checks below exist to prevent:

    An argument nothing will read. The mod parses one for every command and only
    some read it, answering with success having dropped the rest — so which is
    which is published per command, and it is asked here rather than assumed.

    An argument that reparses. `Parse` splits on the FIRST `@`, and the target
    is appended LAST, so an `@` inside an argument steals it: `shot:top@left`
    is heard as a `shot` addressed to `left` naming no region at all. Addressed
    to nobody, it is answered by nobody, and a request no client claims leaves
    no reply file — the same observation as a hung game, which is the failure
    this whole module is arranged around not producing.

    The second is checked by READING THE PAYLOAD BACK, not by refusing the
    characters that happen to break it today. A blacklist would have to reject
    `@` while permitting `:` (which survives, the mod splitting on the first one
    and keeping the rest) and would never think to reject a leading space
    (which breaks nothing syntactically and still changes what the game does,
    because `Parse` trims every field). The grammar knows all three; a list of
    bad characters knows whichever ones have bitten so far.
    """
    known = commands.get(command)
    if known is None:
        raise TriggerError(
            f"the running mod does not serve {command!r} - it serves "
            f"{list(commands.names)}"
        )

    if argument is not None and not argument:
        # "shot:" names no region, and the mod treats that as an error rather
        # than defaulting — defaulting would capture a wider picture than asked.
        raise TriggerError(f"{command!r} was given an empty argument")

    if target is not None and not target:
        raise TriggerError(f"{command!r} was addressed to nobody")

    if argument is not None and not known.takes_argument:
        raise TriggerError(
            f"{command!r} takes no argument, so {argument!r} would be refused by "
            f"the mod rather than acted on - of what it serves, only "
            f"{list(commands.taking_an_argument)} reads one"
        )

    if argument is None and known.takes_argument:
        raise TriggerError(
            f"{command!r} needs an argument, as {command}:<argument>"
            + (f" - {known.summary}" if known.summary else "")
        )

    if request_id is not None and not _REQUEST_ID.fullmatch(f"#{request_id}"):
        # The harness generates these itself, so this is a guard against a
        # future caller inventing a shape the mod would leave in the payload -
        # which turns the correlator into a silent argument change.
        raise TriggerError(
            f"{request_id!r} is not a request id: the grammar is r- then 4-32 "
            "lowercase hex characters, and anything else rides the payload as "
            "text instead of being stripped as an id"
        )

    # The mod's own spelling, not the caller's. Resolution is case-insensitive
    # on both sides, so `DIAG` names a real command — but the round trip below
    # compares against what the game HEARS, which is lowercased, and a caller's
    # casing would fail that comparison as though the payload were malformed.
    payload = known.name
    if argument is not None:
        payload = f"{payload}:{argument}"
    if target is not None:
        payload = f"{payload}@{target}"
    if request_id is not None:
        payload = f"{payload}#{request_id}"

    meant = Request(known.name, target, argument, request_id)
    heard = parse(payload)
    if heard != meant:
        raise TriggerError(
            f"{payload!r} would not be read back as it was meant: the game hears "
            f"{heard}, not {meant}. Delimiters (`:` before an argument, `@` before "
            f"a target) and surrounding whitespace are the parts that cannot "
            f"survive being inside a field"
        )

    return payload


def heartbeat_is_live(
    path: Path, *, now: float | None = None, max_age: float = HEARTBEAT_MAX_AGE
) -> bool:
    """Whether a heartbeat file was written recently enough to trust.

    Existence is not enough. The file survives the process, so a stale one reads
    exactly like a live one to any check that only asks whether it is there.

    ONE `stat`, inside the `try`. `Path.is_file` swallows only "not there"
    errors and re-raises the rest - a name too long for the filesystem among
    them - and a separate existence check is a second look at a file that can
    vanish in between.
    """
    try:
        st = path.stat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False

    stamp = now if now is not None else time.time()
    return (stamp - st.st_mtime) <= max_age


def world_is_ready(text: str) -> bool:
    """Whether a heartbeat's CONTENTS say a world is loaded.

    Separate from freshness because they fail differently: a stale-but-ready
    heartbeat means the game died, and a fresh-but-not-ready one means it is
    still loading. Collapsing them into one boolean loses which.
    """
    for line in text.replace("\r", "").split("\n"):
        if line.strip().lower().startswith("world-ready:"):
            return line.split(":", 1)[1].strip().lower() == "true"
    return False
