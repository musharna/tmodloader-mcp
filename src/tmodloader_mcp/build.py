"""Building the mod, and reading tModLoader's build output honestly.

WHY THIS IS NOT JUST A subprocess CALL

tModLoader refuses to build while the game is open, and says so with
`Mod Build error TML003`. That is a completely recoverable situation with an
obvious fix, and it arrives buried in output that otherwise looks like a
compiler failure. Surfacing it as itself, with the fix, is most of this module's
value — the alternative is reading it as a broken build and going looking for a
syntax error that is not there.

The other half is that "did it succeed" is a QUESTION ABOUT THE OUTPUT, not
about the exit code, which tModLoader does not use reliably here.
"""

from __future__ import annotations

import math
import re
import subprocess
from dataclasses import dataclass

from .config import Config, ConfigError

#: The line tModLoader prints when it will not build over a running game.
GAME_OPEN_MARKER = "TML003"

#: The line that means the compiler finished, with its counts.
SUCCESS_MARKER = "Compilation finished with"

#: A count as the compiler prints it: ASCII digits, at most a C# int's 10.
#: Not `str.isdigit()`, which is also true for `²` and for runs longer than
#: the 4300 digits `int()` will convert - both of which `int()` refuses.
_COUNT = re.compile(r"[0-9]{1,10}")


@dataclass(frozen=True)
class BuildResult:
    ok: bool
    errors: int
    warnings: int
    game_was_open: bool
    output: str
    #: The build never finished, so there are no counts to report. A state the
    #: other fields cannot express: a timeout arrives as `errors=0, warnings=0`,
    #: which is shaped exactly like a build that completed with nothing wrong.
    #: Recorded rather than inferred, because `summary` was reading those zeros
    #: as a verdict and announcing a compile failure with no errors in it.
    timed_out: bool = False

    @property
    def summary(self) -> str:
        if self.game_was_open:
            return (
                "tModLoader refused to build because the game is open. Close "
                "tModLoader and build again - this is not a compile failure."
            )
        if self.timed_out:
            # Ahead of the counts, because here they are zero for want of a
            # build rather than for want of anything wrong with the code.
            return self.output
        if not self.ok:
            return f"build failed: {self.errors} error(s), {self.warnings} warning(s)"
        return f"Compilation finished with {self.errors} errors and {self.warnings} warnings"


def _counts(line: str) -> tuple[int, int]:
    """Pull the error and warning counts out of the success line."""
    words = line.replace(",", " ").split()
    errors = warnings = 0
    for i, w in enumerate(words):
        if w.startswith("error") and i:
            errors = int(words[i - 1]) if _COUNT.fullmatch(words[i - 1]) else errors
        if w.startswith("warning") and i:
            warnings = int(words[i - 1]) if _COUNT.fullmatch(words[i - 1]) else warnings
    return errors, warnings


def interpret(output: str) -> BuildResult:
    """Decide what a build's output means.

    Pure, so the interpretation is testable without building anything - which
    matters because the interesting cases (game open, warnings but no errors)
    are annoying to reproduce on demand.
    """
    game_open = GAME_OPEN_MARKER in output

    for line in output.splitlines():
        if SUCCESS_MARKER in line:
            errors, warnings = _counts(line)
            # A build can print the success line AND still have been refused,
            # if a previous step got that far. The refusal wins: no .tmod was
            # written, so reporting success would be a lie about the artifact.
            return BuildResult(
                ok=errors == 0 and not game_open,
                errors=errors,
                warnings=warnings,
                game_was_open=game_open,
                output=output,
            )

    return BuildResult(
        ok=False, errors=0, warnings=0, game_was_open=game_open, output=output
    )


def build(cfg: Config, *, timeout: float = 600.0) -> BuildResult:
    """Build the configured mod source."""
    if cfg.mod_source_win is None:
        # Refused here rather than spelled into the command line, where it would
        # arrive as the literal word "None" and come back as tModLoader failing
        # to find a directory nobody ever named.
        raise ConfigError(
            f"{cfg.mod_source} has no known Windows path, so there is nothing to "
            "hand `-build`. Set TMODLOADER_MOD_SOURCE_WIN."
        )

    if not math.isfinite(timeout):
        # Refused before spawning: `subprocess.run` cannot wait for these, and
        # learns so only inside `communicate`, after the build has started -
        # infinity as an `OverflowError`, NaN as "cannot convert float NaN to
        # integer", both about integers rather than about the timeout.
        raise ValueError(f"timeout must be a finite number of seconds, not {timeout!r}")

    dotnet = cfg.tml_dir / "dotnet" / "dotnet.exe"
    try:
        proc = subprocess.run(
            [
                str(dotnet),
                "tModLoader.dll",
                "-server",
                "-build",
                cfg.mod_source_win,
            ],
            cwd=str(cfg.tml_dir),
            capture_output=True,
            # The bytes come from a Windows process in its console's code page,
            # not necessarily UTF-8, and one accented folder name must not turn
            # a finished build into a codec error. Every marker read below is
            # ASCII, which this cannot damage.
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            # Success is read from the OUTPUT, not the exit code, which is not
            # reliable here - so a non-zero exit must not raise past the parser.
            check=False,
        )
    except OSError as cannot:
        # `check` looks for tModLoader.dll, not for the dotnet that runs it,
        # and WSL interop can be off. Raised as the config problem it is,
        # naming the file, rather than as an OSError the server does not
        # surface (it surfaces RuntimeError and ValueError only).
        raise ConfigError(
            f"could not run {dotnet} to build: {cannot}. tModLoader installs "
            "its own dotnet when it is first launched, so a never-launched "
            "install may not have it yet; otherwise check that WSL can run "
            "Windows executables."
        ) from cannot
    except subprocess.TimeoutExpired:
        return BuildResult(
            ok=False,
            errors=0,
            warnings=0,
            game_was_open=False,
            output=(
                f"the build did not finish within {timeout:.0f}s, so nothing is "
                "known about whether the code compiles"
            ),
            timed_out=True,
        )

    return interpret(proc.stdout + proc.stderr)
