"""Reading a capture back out of the save directory, and refusing the rest.

WHY THIS IS NOT `path.read_bytes()`

`shot` hands back a filesystem path, which is worth nothing to an agent that is
not running on this machine. Returning the bytes is the fix, and doing it
carelessly is worse than the problem: a tool that opens whatever path it is
given and returns the contents is a file-exfiltration primitive with an MCP
interface in front of it.

That is the exact failure this project was built to avoid, arriving from the
other end. OS-level screen capture was tried first and came back with a Teams
inbox and a Discord friend list in frame. The answer was to read the game's own
back buffer, which cannot contain another window BY CONSTRUCTION. A reader that
will open any file on request gives that guarantee away again.

So containment is structural rather than advisory:

- the caller supplies a NAME, never a path;
- the result is RESOLVED and its parent compared to the resolved save directory,
  which is what catches `..`, an absolute path, and a symlink alike. Scanning
  the name for `..` is a blacklist, and blacklists lose to the first spelling
  nobody thought of - a symlink contains no `..` at all;
- and the name must look like a capture, because the save directory also holds
  diag dumps, heartbeats, trigger files and the world itself. Being in the right
  directory is not the same as being the right kind of file.
"""

from __future__ import annotations

import re
import stat
from pathlib import Path

from .triggers import PLAYER_TOKEN_GRAMMAR, artifacts_for


def capture_pattern(mod_name: str) -> re.Pattern[str]:
    """What `shot` writes for ONE mod: its artifact prefix, the player token,
    then the index and region this harness renames the drop box to.

    Anchored at both ends — an unanchored match would accept
    `evil-biomancy-shot-001-full.png.exe` — and with the absolute anchors, not
    `^`/`$`: `$` also matches just before a final newline, one byte short of
    the end. Built per mod rather than fixed, because two mods share one save
    directory and neither should be served the other's captures.

    The token's grammar is PINNED rather than left as `[a-z0-9-]+`. An open
    token is greedy across dashes and digits alike, so it would swallow the
    three-digit index and leave the region matching what was meant to be the
    index — the pattern would still match, and would extract the wrong fields.
    The four-hex tail is what makes the boundary findable at all.

    Imports `PLAYER_TOKEN_GRAMMAR` from `triggers` rather than holding its own
    copy: two hand-written copies of a regex are two regexes, and this one has
    to stay the SAME grammar `triggers` uses or the boundary against the
    three-digit index stops being findable.

    The PREFIX comes from `artifacts_for` for the same reason and was the same
    hand-copy one line further down - `mod_name.lower()` is the naming rule
    restated, and a rule restated is a rule that can diverge from the names
    actually written.

    The index is THREE OR MORE ASCII digits. `shot` formats it `{index:03d}`,
    which pads to at least three and does not stop at three: the thousandth
    capture is `-1000-`, and an exact `{3}` made it and every later one
    invisible. ASCII because `\\d` in a str pattern is any Unicode decimal
    digit, and Arabic-Indic `U+0661..U+0663` is not a number `shot` can
    write.

    A DROP BOX IS NEVER A CAPTURE, and the grammar alone does not keep them
    apart. The drop box is `<prefix>-shot-<token>.png`, the mod's in-flight
    file, and a token may hold dashes and digits and ends in four hex of
    digest. So `agent-cafe-034-dfbe` is a whole token AND token `agent-cafe`,
    index `034`, region `dfbe` - whenever the digest happens to be all letters,
    the region's `[a-z]+` cannot tell it from a region. Listed, that drop box
    was a capture `prune` would delete mid-shot. The lookahead refuses every
    name that parses as a drop box, with the same shared token grammar, so the
    two families are disjoint by construction. It costs no capture `shot` can
    keep from a conforming mod: the only names it removes end in a region of
    four letters a-f, and no region in the contract is one.
    """
    prefix = re.escape(artifacts_for(mod_name).prefix)
    return re.compile(
        rf"\A(?!{prefix}-shot-{PLAYER_TOKEN_GRAMMAR}\.png\Z)"
        rf"{prefix}-shot-{PLAYER_TOKEN_GRAMMAR}-[0-9]{{3,}}-[a-z]+\.png\Z"
    )


class CaptureError(RuntimeError):
    """The named capture cannot be served, and the message says which rule."""


def _is_directory(entry: Path) -> bool:
    """Whether the entry ITSELF is a directory - `lstat`, so a link is a link.

    An entry that vanished is not a directory; the callers' "already gone
    means done" rule is what deals with it.
    """
    try:
        return stat.S_ISDIR(entry.lstat().st_mode)
    except OSError:
        return False


def _entries(save_dir: Path, mod_name: str) -> list[Path]:
    """The save directory's entries that are this mod's captures by name.

    ONE LISTING for `available` and `prune`, so the two cannot disagree about
    what counts. A directory named like a capture is not one - `shot` only
    ever writes files - and is left out rather than refused: one odd entry must
    not break the listing, and in `prune` it made `unlink` raise
    `IsADirectoryError` after older captures had already been deleted.
    """
    pattern = capture_pattern(mod_name)
    return [
        entry
        for entry in save_dir.iterdir()
        if pattern.match(entry.name) and not _is_directory(entry)
    ]


def _listing_order(name: str) -> tuple[str, int, str]:
    """Sort key for a capture name: per player, in the order `shot` took them.

    The index is a NUMBER, and text order is only number order while every
    index has the same width: `-1000-` sorts before `-999-` as text, so the
    capture just taken was listed among the oldest. What comes before the
    index (mod and player token) and after it (region) still sort as text, so
    one player's captures stay together.

    Split from the RIGHT: the region is `[a-z]+` and the index `[0-9]+`, so
    neither holds a dash, and the last two dashes of a name `capture_pattern`
    accepted are exactly the index's - whatever dashes the token holds.
    """
    head, index, region = name.rsplit("-", 2)
    return (head, int(index), region)


def _in_listing_order(names: list[str]) -> list[str]:
    return sorted(names, key=_listing_order)


def available(save_dir: Path, mod_name: str) -> list[str]:
    """Every capture THIS MOD wrote, names only, oldest first per player.

    Names rather than paths for the same reason `read` takes one: a path handed
    out is a path that can come back changed. Ordered by the number `shot`
    gave each one (see `_listing_order`), not by the text of the name.
    """
    if not save_dir.is_dir():
        return []

    return _in_listing_order([entry.name for entry in _entries(save_dir, mod_name)])


def contained(
    save_dir: Path, mod_name: str, name: str, *, missing_ok: bool = False
) -> Path:
    """The path this name resolves to, or `CaptureError` saying why not.

    THE ONE CONTAINMENT CHECK, because there is now more than one caller and a
    second copy is how one of them ends up weaker — which this module's own
    header says about having two paths to one file. `read` returns bytes and
    `prune` DELETES, so the dangerous caller is the newer one; giving it its
    own rules is exactly the mistake to avoid.

    The three refusals stay distinct: "that is not a capture name", "that is
    not inside the save directory", and "that capture is not there" are
    different mistakes, and collapsing them makes a typo look like a security
    refusal.

    `missing_ok` relaxes ONLY the third - the name and containment rules hold
    regardless. It exists for `prune`, whose target set is a listing another
    session may be shrinking at the same time: a file that vanished between
    the listing and this check is a delete that is already done, and refusing
    the whole prune over it turned concurrent housekeeping into a spurious
    "there is no capture" error.

    The name rule is applied TWICE: to the name asked for, and to the name it
    resolves to. A link named like a capture can point at a sibling - the diag
    dump, `config.json` - and the parent check alone passes that, because the
    sibling really is inside the save directory. Being the right kind of file
    has to hold for the file actually opened.
    """
    pattern = capture_pattern(mod_name)
    if not pattern.match(name):
        raise CaptureError(
            f"{name!r} is not a capture name for {mod_name}. Only files this "
            f"harness wrote - {artifacts_for(mod_name).prefix}"
            "-shot-<token>-<index>-<region>.png "
            "- can be read back; the save directory also holds diag dumps, "
            "heartbeats, the world, and any other mod's captures."
        )

    root = save_dir.resolve()
    target = (root / name).resolve()

    # Compared AFTER resolving, so `..`, an absolute path and a symlink are all
    # the same case rather than three checks and a fourth nobody wrote.
    if target.parent != root:
        raise CaptureError(
            f"{name!r} resolves to {target}, which is outside {root}. Captures "
            "are served from the save directory only."
        )

    if not pattern.match(target.name):
        raise CaptureError(
            f"{name!r} resolves to {target.name!r}, which is not a capture "
            f"name for {mod_name}. Only the files this harness wrote are served."
        )

    # A name the grammar accepts can still be one the DISK cannot hold - the
    # token and index have no length ceiling - and the lookup fails with a bare
    # `OSError` (ENAMETOOLONG), which the server reports as a crash in the tool
    # rather than as a refusal. It is a capture that cannot exist.
    #
    # `stat`, not `Path.is_file`: what `is_file` does with that error depends
    # on the Python - 3.12 and 3.13 raise it, 3.14 swallows every OSError and
    # answers False - so the same name got two different refusals. Only
    # "nothing there" means absent; any other failure is named as one.
    try:
        is_file = stat.S_ISREG(target.stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        is_file = False
    except OSError as exc:
        raise CaptureError(
            f"{name!r} cannot be looked up in {root}: {exc.strerror or exc}"
        ) from exc

    if not is_file and not missing_ok:
        raise CaptureError(f"there is no capture called {name!r} in {root}")

    return target


def read(save_dir: Path, mod_name: str, name: str) -> bytes:
    """The bytes of one capture, or `CaptureError` saying why not."""
    return contained(save_dir, mod_name, name).read_bytes()


def prune(save_dir: Path, mod_name: str, *, keep: int) -> list[str]:
    """Delete all but the newest `keep` captures, and say which went.

    Captures accumulated forever. `shot` writes one per call and nothing ever
    removed them, so an agent photographing in a loop grew the user's SAVE
    DIRECTORY without bound — the folder holding their worlds and characters,
    which is not a cache and not somewhere to leave litter.

    Every deletion goes through `contained`, so a file is removed only when it
    matches this mod's capture pattern AND resolves to a direct child of the
    save directory. Listing and deleting through different rules is how a
    delete ends up looser than the read beside it.

    Ordered by MTIME rather than by the name's index, because the index is this
    harness's own counter and the file's timestamp is the disk's account of
    what actually happened. Ties break on name so the result is deterministic.

    `keep=0` is honoured — "remove all of them" is a real request — but there is
    deliberately no default here. The caller chooses; a module-level default
    would be this file deciding how much of someone else's directory to throw
    away.
    """
    if keep < 0:
        raise CaptureError(f"keep must be 0 or more, not {keep}")

    if not save_dir.is_dir():
        return []

    # TOLERANT OF THE OTHER SESSION THROUGHOUT, because two sessions sharing a
    # save directory is the supported arrangement and pruning is not
    # coordinated between them. A file can vanish between the listing, the
    # sort's stat, the validation and the unlink - at each point "already
    # gone" means the work is done, not that this prune failed. A vanished
    # file's mtime sorts as oldest, which only ever makes it MORE likely to be
    # aimed at, where the unlink finds nothing to do.
    def _mtime(path: Path) -> float:
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0

    found = _entries(save_dir, mod_name)
    found.sort(key=lambda p: (_mtime(p), p.name))

    doomed = found if keep == 0 else found[:-keep]

    # VALIDATED IN FULL BEFORE ANYTHING IS UNLINKED. Checking each file as it is
    # deleted would leave a half-finished prune behind whenever one of them is
    # refused - some files gone, an exception raised, and no record of where it
    # stopped. Deciding first and acting second means a refusal costs nothing.
    #
    # `iterdir` yields symlinks, and one named like a capture passes the pattern
    # while resolving somewhere else entirely. `contained` is what notices.
    # `missing_ok` covers only absence - see its docstring - so the validation
    # is exactly as strict about names and escapes as the read beside it.
    for path in doomed:
        contained(save_dir, mod_name, path.name, missing_ok=True)

    # THE ENTRY THAT WAS LISTED is what goes, never what it resolves to.
    # `contained` answers with the resolved file, and unlinking THAT through a
    # capture-named link deleted the link's target - the newest capture `keep`
    # was asked to keep - while the link stayed and was reported removed.
    for path in doomed:
        path.unlink(missing_ok=True)

    return _in_listing_order([path.name for path in doomed])
