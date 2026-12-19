"""Resolving configuration, and catching the ways it can be quietly wrong.

The expensive class here is not a missing path — that is loud. It is a config
that RESOLVES, passes every check, and drives the wrong thing.
"""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tmodloader_mcp import config

# Captured from real `wslpath -w` output on WSL2, because CI has no wslpath and
# a translation this file invented for itself would be checked against nothing.
#
#   /mnt/c/Users/someone/.../Biomancy  ->  C:\Users\someone\...\Biomancy
#   /mnt/c/Program Files (x86)/Steam ->  C:\Program Files (x86)\Steam
#   /home/someone                   ->  \\wsl.localhost\Ubuntu\home\mjarnold
REAL_TRANSLATIONS = [
    ("/mnt/c/Program Files (x86)/Steam", r"C:\Program Files (x86)\Steam"),
    (
        "/mnt/c/Users/someone/Documents/My Games/Terraria/tModLoader/ModSources/Biomancy",
        (
            r"C:\Users\someone\Documents\My Games\Terraria\tModLoader"
            r"\ModSources\Biomancy"
        ),
    ),
    ("/mnt/d/Mods/Yours", r"D:\Mods\Yours"),
]


@pytest.mark.parametrize(("wsl", "win"), REAL_TRANSLATIONS)
def test_a_drive_path_translates_the_way_wslpath_does(wsl, win):
    assert config.windows_path_for(Path(wsl)) == win


@pytest.mark.parametrize("wsl", ["/home/someone", "/mnt/wsl", "/", "relative/path"])
def test_a_path_with_no_drive_letter_is_not_guessed_at(wsl):
    """`wslpath` answers these with a \\\\wsl.localhost\\ UNC, and whether
    tModLoader can build from one is not something this repo has established.

    Returning None says "I do not know" and lets `check` ask for the variable.
    Inventing a UNC path here would be asserting an answer nobody measured.
    """
    assert config.windows_path_for(Path(wsl)) is None


def test_the_windows_mod_source_follows_the_wsl_one():
    """THE ONE THAT BUILDS SOMEBODY ELSE'S MOD.

    `TMODLOADER_MOD_SOURCE` and `TMODLOADER_MOD_SOURCE_WIN` name ONE directory.
    They used to default independently, so overriding the first and not the
    second left the Windows path pointing at this machine's Biomancy: every
    other tool drove the caller's mod while `build_mod` compiled Biomancy, and
    the build reported success because it HAD succeeded — at the wrong thing.
    """
    cfg = config.load({"TMODLOADER_MOD_SOURCE": "/mnt/c/Mods/Yours"})

    assert cfg.mod_source == Path("/mnt/c/Mods/Yours")
    assert cfg.mod_source_win == r"C:\Mods\Yours"
    assert "Biomancy" not in (cfg.mod_source_win or "")


def test_an_explicit_windows_path_still_wins():
    """Positive control for the derivation: a caller who sets it is obeyed.

    Without this, a `load` that ignored the variable entirely would satisfy the
    test above and break every install whose source is not on a drive letter.
    """
    cfg = config.load(
        {
            "TMODLOADER_MOD_SOURCE": "/home/somebody/MyMod",
            "TMODLOADER_MOD_SOURCE_WIN": r"\\wsl.localhost\Ubuntu\home\somebody\MyMod",
        }
    )

    assert cfg.mod_source_win == r"\\wsl.localhost\Ubuntu\home\somebody\MyMod"


def test_a_windows_source_name_off_a_drive_is_a_windows_path_or_reported():
    """With no `/mnt/<drive>` to derive from, the given Windows name is still
    checked for BEING one: a `/`-rooted WSL path is refused, while a drive
    path and a UNC share - in either separator - pass. The forward-slash UNC
    is the case a bare "starts with /" rule would wrongly refuse."""
    source = "/home/somebody/MyMod"

    def problems(win: str) -> list[str]:
        cfg = config.load(
            {"TMODLOADER_MOD_SOURCE": source, "TMODLOADER_MOD_SOURCE_WIN": win}
        )
        return config._windows_source_problems(cfg)

    # Positive controls: three Windows spellings, all accepted.
    assert problems(r"C:\Mods\MyMod") == []
    assert problems(r"\\wsl.localhost\Ubuntu\home\somebody\MyMod") == []
    assert problems("//wsl.localhost/Ubuntu/home/somebody/MyMod") == []

    assert problems(source) == [
        (
            f"TMODLOADER_MOD_SOURCE_WIN is {source}, which is a WSL path, not a "
            "Windows one. tModLoader builds inside a Windows process and cannot "
            f"resolve it: set it to what Windows calls {source}."
        )
    ]


def test_a_windows_path_that_names_a_different_directory_is_reported(tmp_path):
    """Set both, disagreeing — the mismatch derivation cannot remove.

    Deriving stops the common case (override one, inherit the other). It cannot
    stop a caller from setting both to different places, so that is checked
    rather than assumed away.
    """
    source = tmp_path / "MyMod"
    source.mkdir()
    (source / "build.txt").write_text("version = 1.0\n")

    cfg = config.load(
        {
            "TMODLOADER_DIR": str(tmp_path),
            "TMODLOADER_SAVE_DIR": str(tmp_path),
            "TMODLOADER_MOD_SOURCE": f"/mnt/c/{source.relative_to(source.anchor)}",
            "TMODLOADER_MOD_SOURCE_WIN": r"C:\Somewhere\Else",
        }
    )

    problems = config.check(cfg)
    assert any("Somewhere\\Else" in p for p in problems), problems
    assert any("TMODLOADER_MOD_SOURCE_WIN" in p for p in problems), problems


def test_a_source_that_cannot_be_translated_asks_for_the_variable(tmp_path):
    source = tmp_path / "MyMod"
    source.mkdir()
    (source / "build.txt").write_text("version = 1.0\n")

    cfg = config.load(
        {
            "TMODLOADER_DIR": str(tmp_path),
            "TMODLOADER_SAVE_DIR": str(tmp_path),
            "TMODLOADER_MOD_SOURCE": str(source),
        }
    )

    assert cfg.mod_source_win is None
    assert any("TMODLOADER_MOD_SOURCE_WIN" in p for p in config.check(cfg))


def test_an_exported_but_empty_variable_falls_back_to_the_default():
    """`FOO=` is not `FOO` unset, and `os.environ.get(k, default)` cannot tell.

    An empty `TMODLOADER_DIR` resolved to `Path("")`, which is `Path(".")` — the
    working directory. `check` then found a directory that exists and reported
    "<cwd> exists but holds no tModLoader.dll", sending the reader to look at
    entirely the wrong place.
    """
    cfg = config.load({"TMODLOADER_DIR": "", "TMODLOADER_SAVE_DIR": "   "})

    assert cfg.tml_dir == Path(config.DEFAULT_TML)
    # SAVE_DIR has no default any more - every plausible one named a person -
    # so a whitespace-only value is UNSET rather than falling back. Same rule,
    # different landing place: the variable is still not treated as configured.
    assert "TMODLOADER_SAVE_DIR" in cfg.unset


def windows_tools(tmp_path) -> dict[str, str]:
    """Stand-ins for Windows' own process tools, and the env naming them.

    `check` now verifies these exist, because the platform assumption used to
    be invisible: every default lives under `/mnt/c`, and a native Linux or
    macOS install failed much later with an OSError naming a path in System32.

    Every positive control here needs them, and they cannot be the real ones -
    CI runs on ubuntu, where `/mnt/c/Windows` does not exist, so a test relying
    on the defaults would pass on the author's machine and fail on the runner.
    """
    tools = tmp_path / "winbin"
    tools.mkdir(exist_ok=True)
    made = {}
    for variable, name in (
        ("TMODLOADER_TASKKILL", "taskkill.exe"),
        ("TMODLOADER_TASKLIST", "tasklist.exe"),
        ("TMODLOADER_POWERSHELL", "powershell.exe"),
    ):
        path = tools / name
        path.write_bytes(b"")
        made[variable] = str(path)
    return made


def test_a_usable_config_reports_nothing(tmp_path):
    """Positive control for `check` itself.

    Every test above asserts that some problem IS reported. A `check` that
    returned a complaint unconditionally would pass all of them.
    """
    (tmp_path / "tModLoader.dll").write_text("")
    source = tmp_path / "MyMod"
    source.mkdir()
    (source / "build.txt").write_text("version = 1.0\n")

    cfg = config.load(
        {
            "TMODLOADER_DIR": str(tmp_path),
            "TMODLOADER_SAVE_DIR": str(tmp_path),
            "TMODLOADER_MOD_SOURCE": str(source),
            "TMODLOADER_MOD_SOURCE_WIN": r"C:\Mods\MyMod",
            **windows_tools(tmp_path),
        }
    )

    assert config.check(cfg) == []


# --- the defaults that named a person ---------------------------------------


def test_the_required_variables_have_no_default_at_all():
    """Unset is reported as unset, not resolved to somewhere plausible.

    A default pointing at the author's disk does not fail on yours — it
    resolves. Best case `check` complains about a directory you never
    mentioned; worst case it EXISTS and the server drives an install you did
    not choose.
    """
    cfg = config.load({})

    assert set(cfg.unset) == set(config.REQUIRED)
    assert "TMODLOADER_SAVE_DIR" in cfg.unset
    assert "TMODLOADER_MOD_SOURCE" in cfg.unset


def test_unset_variables_are_reported_alone():
    """Otherwise the one message that says what to do is buried.

    An unset variable resolves to `Path(".")`, so every later check fires too
    and complains about the working directory — several true sentences about a
    directory nobody meant.
    """
    problems = config.check(config.load({}))

    assert len(problems) == len(config.REQUIRED), problems
    assert all("is not set" in p for p in problems), problems
    assert not any(str(Path.cwd()) in p for p in problems), problems


def test_a_configured_install_still_passes(tmp_path):
    """POSITIVE CONTROL. Without it a `check` that rejected everything passes."""
    tml = tmp_path / "tml"
    tml.mkdir()
    (tml / "tModLoader.dll").write_bytes(b"")
    source = tmp_path / "Mymod"
    source.mkdir()
    # build.txt is what makes a directory a tModLoader mod source at all.
    (source / "build.txt").write_text("displayName = Mymod\n")

    cfg = config.load(
        {
            "TMODLOADER_DIR": str(tml),
            "TMODLOADER_SAVE_DIR": str(tmp_path),
            "TMODLOADER_MOD_SOURCE": str(source),
            "TMODLOADER_MOD_SOURCE_WIN": r"C:\Mymod",
            **windows_tools(tmp_path),
        }
    )

    assert cfg.unset == ()
    assert config.check(cfg) == []


# --- the variable that arrives as its own name ------------------------------


PLACEHOLDER_ENV = {
    "TMODLOADER_SAVE_DIR": "${TMODLOADER_SAVE_DIR}",
    "TMODLOADER_MOD_SOURCE": "${TMODLOADER_MOD_SOURCE}",
}


def test_a_placeholder_is_absence_rather_than_a_path():
    """`${FOO}` is a substitution that did not happen, not a value.

    `.mcp.json` writes the placeholder on purpose, so that no checkout carries
    anybody's disk, and the CLIENT expands it against its own environment. A
    client started by a daemon or a desktop launcher inherits no interactive
    shell, substitutes nothing, and passes the text through — which is how this
    server is handed `${TMODLOADER_SAVE_DIR}` as though someone had chosen it.
    """
    cfg = config.load(PLACEHOLDER_ENV)

    assert cfg.unexpanded == (
        ("TMODLOADER_MOD_SOURCE", "${TMODLOADER_MOD_SOURCE}"),
        ("TMODLOADER_SAVE_DIR", "${TMODLOADER_SAVE_DIR}"),
    )
    # Not ALSO unset: one absence, reported once, by the list whose message
    # says the thing that fixes it.
    assert cfg.unset == ()


def test_a_placeholder_does_not_blame_the_variables_it_derives():
    """REGRESSION. Four problems, two naming variables nobody had set.

    A placeholder is a non-empty string, so it was never `unset` and the guard
    that exists to report absence ALONE never fired. `mod_name` is derived from
    the mod source and `mod_source_win` is translated from it, so both inherited
    the placeholder and complained under their OWN names — sending the reader to
    set `TMODLOADER_MOD_NAME` and `TMODLOADER_MOD_SOURCE_WIN`, neither of which
    was wrong and neither of which would have helped.
    """
    problems = config.check(config.load(PLACEHOLDER_ENV))

    # One problem, not one per variable: the remedy is a single action, and
    # repeating it twice rebuilds the wall of text the early return is for.
    assert len(problems) == 1, problems
    assert not any("TMODLOADER_MOD_NAME" in p for p in problems), problems
    assert not any("TMODLOADER_MOD_SOURCE_WIN" in p for p in problems), problems
    # Both names still appear - which ones failed is the part that differs.
    assert "TMODLOADER_SAVE_DIR" in problems[0], problems
    assert "TMODLOADER_MOD_SOURCE" in problems[0], problems
    # And it must not read as "you forgot to export it", which is what the
    # reader has already done. The distinguishing instruction is the restart.
    assert "restart the client" in problems[0], problems


def test_a_placeholder_never_reaches_the_game_as_a_world():
    """The expensive half. The message is cosmetic next to this.

    `world_win` is passed to tModLoader verbatim, and a world that does not
    exist does not fail loudly — the server never finishes loading and the only
    symptom is a readiness timeout blaming the heartbeat. Treating the
    placeholder as absent is what makes `launch` refuse and list the real
    worlds instead.
    """
    cfg = config.load(
        {**PLACEHOLDER_ENV, "TMODLOADER_WORLD_WIN": "${TMODLOADER_WORLD_WIN}"}
    )

    assert cfg.world_win is None


def test_a_placeholder_falls_back_where_there_is_a_default():
    """Absent means absent, so the non-personal defaults still apply."""
    cfg = config.load({**PLACEHOLDER_ENV, "TMODLOADER_DIR": "${TMODLOADER_DIR}"})

    assert cfg.tml_dir == Path(config.DEFAULT_TML)


def test_a_real_path_that_merely_contains_a_dollar_is_left_alone(tmp_path):
    """POSITIVE CONTROL. A rule this broad could eat legitimate directories.

    Only a WHOLE value that is nothing but one reference counts. A directory
    genuinely named with a `$` in it is a path somebody chose, and refusing it
    would be this check inventing a problem of its own.
    """
    tml = tmp_path / "tml"
    tml.mkdir()
    (tml / "tModLoader.dll").write_bytes(b"")
    source = tmp_path / "Cash$Mod"
    source.mkdir()
    (source / "build.txt").write_text("displayName = CashMod\n")

    cfg = config.load(
        {
            "TMODLOADER_DIR": str(tml),
            "TMODLOADER_SAVE_DIR": str(tmp_path),
            "TMODLOADER_MOD_SOURCE": str(source),
            "TMODLOADER_MOD_SOURCE_WIN": r"C:\Cash$Mod",
            "TMODLOADER_MOD_NAME": "CashMod",
            **windows_tools(tmp_path),
        }
    )

    assert cfg.unexpanded == ()
    assert cfg.mod_source == source
    assert config.check(cfg) == []


def test_no_world_is_configured_by_default():
    """It used to be one developer's self-test world, by full path.

    On any other machine that named a file which does not exist, and the
    failure arrived as a readiness timeout blaming the heartbeat.
    """
    assert config.load({}).world_win is None


def test_no_default_points_inside_somebody_s_home_directory():
    """GUARDS THE CLASS, not the three constants that were removed.

    Checking for the specific username that used to be here would pass the
    moment a different one appeared — and would put that username back into the
    repository in order to do it. This asserts on the SHAPE instead: a default
    under `/Users/` or `/home/` is per-account by construction, whoever the
    account belongs to.
    """
    defaults = {
        name: value
        for name, value in vars(config).items()
        if name.startswith("DEFAULT_") and isinstance(value, str)
    }

    # Positive control: a scan that finds nothing to check proves nothing.
    assert defaults, "no DEFAULT_* constants found - this test stopped looking"

    personal = {
        name: value
        for name, value in defaults.items()
        if "/Users/" in value or "/home/" in value
    }
    assert not personal, f"per-account default(s): {personal}"


def test_a_save_directory_that_cannot_claim_is_reported(tmp_path, monkeypatch):
    """A SILENT FALLBACK WOULD REBUILD THE DEFECT UNDER A NICER NAME.

    The claim's exclusivity is `os.link`'s, and `os.link` is not available on
    every filesystem. Falling back to `os.replace` there would mean two
    sessions silently overwriting each other again - and the developer would
    meet it months later as a lost request rather than today as a message.

    Forced to fail rather than found failing: no filesystem is guaranteed to
    refuse links on any given machine, so a test that waited to find one would
    pass everywhere by not running.
    """
    config._claim_support.cache_clear()

    def refuses(src, dst):
        raise OSError(errno.EPERM, "operation not permitted")

    monkeypatch.setattr(config.os, "link", refuses)

    problem = config._claim_support(str(tmp_path))

    assert problem is not None, "an unusable save directory was reported as fine"
    assert "operation not permitted" in problem, (
        f"does not say why it cannot claim: {problem}"
    )


def test_a_save_directory_that_can_claim_is_silent(tmp_path):
    """POSITIVE CONTROL. A probe that reported EVERY directory unusable would
    satisfy the test above and stop the server starting anywhere at all."""
    config._claim_support.cache_clear()

    assert config._claim_support(str(tmp_path)) is None


def test_the_claim_probe_leaves_nothing_behind(tmp_path):
    """It writes into the SAVE DIRECTORY - the one holding the user's worlds
    and characters. Two files per call would accumulate there forever, and
    `check` runs on every tool call."""
    config._claim_support.cache_clear()
    config._claim_support(str(tmp_path))

    assert list(tmp_path.iterdir()) == [], (
        f"probe litter left in the save directory: {list(tmp_path.iterdir())}"
    )


def test_the_claim_probe_is_not_repeated_on_every_call(tmp_path, monkeypatch):
    """`check` runs from `_cfg` on EVERY tool call (server.py:68-73), so an
    uncached probe would put two /mnt/c writes on the hot path to answer a
    question whose answer cannot change while the server runs.

    Asserted as "no MORE calls after the first", not a fixed total: a single
    probe now links twice on purpose (see
    test_a_save_directory_whose_link_never_refuses_is_reported), so the
    count that must not grow is whatever the first call cost, not a
    hardcoded 1.
    """
    config._claim_support.cache_clear()
    calls: list[tuple] = []
    real = config.os.link

    def counting(src, dst):
        calls.append((src, dst))
        return real(src, dst)

    monkeypatch.setattr(config.os, "link", counting)

    config._claim_support(str(tmp_path))
    after_first_call = len(calls)
    config._claim_support(str(tmp_path))
    config._claim_support(str(tmp_path))

    assert after_first_call > 0, "the probe never linked at all"
    assert len(calls) == after_first_call, (
        f"probed {len(calls) - after_first_call} more time(s) after the "
        "first call for one directory"
    )


def test_a_save_directory_whose_link_never_refuses_is_reported(tmp_path, monkeypatch):
    """A FILESYSTEM WHOSE `os.link` SILENTLY OVERWRITES AN OCCUPIED NAME PASSES
    A PROBE THAT ONLY CHECKS LINKING EXISTS - precisely the failure mode the
    harness depends on `link` NOT having: the mod claims the trigger by
    linking onto it, and the refusal on an occupied name is the entire
    mechanism stopping two sessions from overwriting each other's requests.

    A permissive fake that always "succeeds" therefore has to be reported
    unusable, not silent, even though `os.link` never raised.
    """
    config._claim_support.cache_clear()

    def permissive(src, dst):
        Path(dst).write_text("clobbered")

    monkeypatch.setattr(config.os, "link", permissive)

    problem = config._claim_support(str(tmp_path))

    assert problem is not None, (
        "a filesystem whose os.link does not refuse an occupied name was "
        "reported as fine"
    )


def test_a_probe_cleanup_failure_does_not_discard_the_diagnosis(tmp_path, monkeypatch):
    """REPRODUCES A LEFTOVER PROBE FILE FROM A KILLED PROCESS PLUS A SAVE
    DIRECTORY THAT STOPS BEING WRITABLE MID-PROBE: `write_text` succeeds,
    `os.link` fails and returns a diagnosis, and then cleanup's OWN `unlink`
    fails too. The unlink failure must not replace the diagnosis with a raw
    exception - `_cfg` only turns a `RuntimeError` from `check` into a
    readable message, so anything else would reach the caller as a traceback
    instead of "configuration is unusable".
    """
    config._claim_support.cache_clear()

    def refuses_link(src, dst):
        raise OSError(errno.EACCES, "permission denied")

    def refuses_unlink(self, missing_ok=False):
        raise OSError(errno.EACCES, "permission denied")

    monkeypatch.setattr(config.os, "link", refuses_link)
    monkeypatch.setattr(Path, "unlink", refuses_unlink)

    problem = config._claim_support(str(tmp_path))

    assert problem is not None, "the diagnosis was discarded"
    assert "permission denied" in problem


def test_a_write_failure_is_not_cached_as_a_permanent_verdict(tmp_path, monkeypatch):
    """ENOSPC, OR A MOMENTARY ANTIVIRUS LOCK ON A `/mnt/c` PATH, IS TRANSIENT
    IN A WAY LINK SUPPORT IS NOT. Caching it would pin "cannot support an
    exclusive claim" for the life of the process even after the disk has
    space again, so a write failure must be reported without being
    memoised: the very next call has to retry rather than replay today's
    failure.
    """
    config._claim_support.cache_clear()

    attempts = 0
    real_write_text = Path.write_text

    def flaky_write(self, *args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError(errno.ENOSPC, "no space left on device")
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", flaky_write)

    with pytest.raises(OSError):
        config._claim_support(str(tmp_path))

    assert config._claim_support(str(tmp_path)) is None, (
        "the second call did not retry - a transient write failure was "
        "cached as a permanent verdict"
    )
    assert attempts == 2, f"the write was only attempted {attempts} time(s)"


def test_the_claim_probe_is_keyed_per_directory(tmp_path, monkeypatch):
    """A GLOBAL PROBE-ONCE-EVER MEMO WOULD SATISFY THE EXISTING CACHE TEST BY
    ACCIDENT: it only ever calls `_claim_support` with one directory, so a
    cache keyed on nothing (rather than on `save_dir`) would still show
    `os.link` called exactly once. This proves a SECOND, DIFFERENT directory
    is probed independently rather than reusing the first directory's
    verdict.
    """
    config._claim_support.cache_clear()
    other = tmp_path / "other"
    other.mkdir()
    calls: list[tuple] = []
    real = config.os.link

    def counting(src, dst):
        calls.append((src, dst))
        return real(src, dst)

    monkeypatch.setattr(config.os, "link", counting)

    config._claim_support(str(tmp_path))
    after_first_dir = len(calls)
    config._claim_support(str(other))

    assert len(calls) > after_first_dir, (
        "a second, different directory was not probed at all - the cache is "
        "keyed globally rather than per directory"
    )


def test_the_unclaimable_message_names_a_remedy(tmp_path, monkeypatch):
    """UNLIKE ITS SIBLINGS ("...(set TMODLOADER_DIR)"), the message this
    reports named only the problem, not what a reader could actually do
    about it."""
    config._claim_support.cache_clear()

    def refuses(src, dst):
        raise OSError(errno.EACCES, "permission denied")

    monkeypatch.setattr(config.os, "link", refuses)

    problem = config._claim_support(str(tmp_path))

    assert "TMODLOADER_SAVE_DIR" in problem, f"names no remedy: {problem}"


# --- the platform, which used to be assumed silently ------------------------


def _install(tmp_path) -> dict[str, str]:
    """A configuration that is fine except for whatever a test then breaks."""
    tml = tmp_path / "tml"
    tml.mkdir(exist_ok=True)
    (tml / "tModLoader.dll").write_bytes(b"")
    source = tmp_path / "Mymod"
    source.mkdir(exist_ok=True)
    (source / "build.txt").write_text("displayName = Mymod\n")
    return {
        "TMODLOADER_DIR": str(tml),
        "TMODLOADER_SAVE_DIR": str(tmp_path),
        "TMODLOADER_MOD_SOURCE": str(source),
        "TMODLOADER_MOD_SOURCE_WIN": r"C:\Mymod",
    }


def test_a_machine_without_windows_process_tools_is_told_why(tmp_path):
    """The platform assumption, made visible at `check` time.

    Every default path lives under `/mnt/c`, and sessions are listed and killed
    through `tasklist.exe` and `taskkill.exe`. Nothing said so. `check` passed
    on a native Linux install and the failure arrived much later as an OSError
    naming a path in System32 - from a tool the reader had never mentioned and
    could not connect to anything they had set.
    """
    env = _install(tmp_path)
    env.update(
        {
            "TMODLOADER_TASKKILL": str(tmp_path / "nowhere" / "taskkill.exe"),
            "TMODLOADER_TASKLIST": str(tmp_path / "nowhere" / "tasklist.exe"),
            "TMODLOADER_POWERSHELL": str(tmp_path / "nowhere" / "powershell.exe"),
        }
    )

    problems = config.check(config.load(env))

    platform = [p for p in problems if "WSL2" in p]
    assert len(platform) == 1, (
        f"expected exactly one problem about the platform, got {problems}"
    )

    # It has to name the platform rather than only the missing file. "no such
    # file: taskkill.exe" sends somebody looking for a download.
    assert "WINDOWS tModLoader" in platform[0]
    assert "Linux" in platform[0] and "macOS" in platform[0]

    # And all three, so a reader fixing one at a time does not restart twice.
    for variable in (
        "TMODLOADER_TASKKILL",
        "TMODLOADER_TASKLIST",
        "TMODLOADER_POWERSHELL",
    ):
        assert variable in platform[0], f"{variable} is not named"


def test_one_missing_tool_is_still_one_problem(tmp_path):
    """One problem however many are missing: the remedy is a single fact about
    the machine, and repeating it three times buries it."""
    env = _install(tmp_path)
    env.update(windows_tools(tmp_path))
    env["TMODLOADER_POWERSHELL"] = str(tmp_path / "gone" / "powershell.exe")

    problems = [p for p in config.check(config.load(env)) if "WSL2" in p]

    assert len(problems) == 1
    assert "TMODLOADER_POWERSHELL" in problems[0]
    # The two that ARE there are not named as missing.
    assert "TMODLOADER_TASKKILL" not in problems[0]


def test_the_platform_check_is_silent_when_the_tools_are_there(tmp_path):
    """POSITIVE CONTROL. Without it a check that complained unconditionally
    would pass both tests above."""
    env = _install(tmp_path)
    env.update(windows_tools(tmp_path))

    assert config.check(config.load(env)) == []


# --- review 2026-12-15: edges the module got wrong --------------------------


def test_a_probe_write_that_fails_part_way_leaves_nothing_behind(tmp_path):
    """A WRITE THAT FAILS AFTER `open` HAS ALREADY CREATED THE FILE.

    A full disk does not refuse `open(..., "w")`: the empty file is created,
    and the failure arrives on the write or the flush at close. The probe's
    cleanup only covered what came AFTER the write, so that failure left
    `.tmodloader-mcp-claimprobe-<pid>` in the user's save directory - one
    more per server process, on exactly the disk that had no room.

    Driven for real, not by a stand-in `write_text`: a file-size limit of zero
    makes the kernel create the file and then refuse the first byte with
    EFBIG, the same create-then-fail shape ENOSPC has. In a child process so
    the limit cannot touch this one.
    """
    save = tmp_path / "save"
    save.mkdir()
    script = (
        "import resource, signal, sys\n"
        "from tmodloader_mcp import config\n"
        "signal.signal(signal.SIGXFSZ, signal.SIG_IGN)\n"
        "_, hard = resource.getrlimit(resource.RLIMIT_FSIZE)\n"
        "resource.setrlimit(resource.RLIMIT_FSIZE, (0, hard))\n"
        "try:\n"
        "    config._claim_support(sys.argv[1])\n"
        "except config._ProbeWriteFailed as failed:\n"
        "    print('write-failed', failed.errno)\n"
        "else:\n"
        "    print('no-failure')\n"
    )

    ran = subprocess.run(
        [sys.executable, "-c", script, str(save)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert ran.returncode == 0, ran.stderr
    # The failure really happened, and as the write failure it is - not as a
    # link verdict, and not as an unhandled exception.
    assert ran.stdout.split() == ["write-failed", str(errno.EFBIG)], ran.stdout
    assert sorted(p.name for p in save.iterdir()) == [], (
        f"probe litter left by a failed write: {list(save.iterdir())}"
    )

    # Positive control, same directory: with room to write, the probe passes
    # and still cleans up after itself.
    config._claim_support.cache_clear()
    assert config._claim_support(str(save)) is None
    assert list(save.iterdir()) == []


def _source_win_problems(source: str, source_win: str) -> list[str]:
    cfg = config.load(
        {
            "TMODLOADER_SAVE_DIR": "/nowhere",
            "TMODLOADER_MOD_SOURCE": source,
            "TMODLOADER_MOD_SOURCE_WIN": source_win,
        }
    )
    return config._windows_source_problems(cfg)


@pytest.mark.parametrize(
    "spelling",
    [
        "C:/Mods/Yours",  # Windows takes `/` as a separator
        "C:\\Mods\\\\Yours",  # a doubled separator
        "C:\\Mods\\.\\Yours",
        "C:\\Mods\\Theirs\\..\\Yours",
        "c:\\mods\\yours\\",  # the two the old comparison already handled
    ],
)
def test_one_directory_spelled_another_windows_way_is_not_a_mismatch(spelling):
    """A FALSE "THOSE NAME TWO DIRECTORIES" STOPS EVERY TOOL.

    `check` runs on every call, so a mismatch it invents is a server that
    refuses all work over a directory that is fine. `C:/Mods/Yours` is how
    many people write a Windows path, Windows reads it as `C:\\Mods\\Yours`,
    and so does tModLoader's `-build`; the comparison knew only case and a
    trailing backslash.
    """
    assert _source_win_problems("/mnt/c/Mods/Yours", spelling) == []

    # Negative control in the same test: a different directory, however it is
    # spelled, is still reported.
    assert _source_win_problems("/mnt/c/Mods/Yours", spelling.replace("ours", "ou"))


def test_a_mismatch_hidden_by_unicode_case_folding_is_still_reported():
    """NTFS IS CASE-INSENSITIVE BY A ONE-FOR-ONE TABLE, NOT BY CASE FOLDING.

    Its upcase table maps each UTF-16 unit to exactly one unit, so it cannot
    make `ß` equal `SS`: `Straße` and `STRASSE` are two directories side by
    side. `str.casefold` maps `ß` to `ss`, so the comparison called them one,
    and the check built to catch "every tool drives one mod while build_mod
    compiles another" let exactly that through.
    """
    problems = _source_win_problems("/mnt/c/Mods/Straße", r"C:\Mods\STRASSE")
    assert problems and "STRASSE" in problems[0], problems

    ligature = _source_win_problems("/mnt/c/Mods/ﬁle", r"C:\Mods\file")
    assert ligature, "U+FB01 and 'fi' are two names on NTFS"

    # Positive control: ordinary case differences, accented letters included,
    # are one name on Windows and must stay silent.
    assert _source_win_problems("/mnt/c/Mods/Straße", r"C:\MODS\STRAßE") == []
    assert _source_win_problems("/mnt/c/Mods/Éclair", r"C:\mods\éCLAIR") == []


def test_a_parent_step_out_of_a_drive_mount_lands_on_the_right_drive():
    """`..` IS RESOLVED BY WHOEVER READS THE PATH, AND THE TWO READERS DIFFER.

    WSL reads `/mnt/c/../d/Mods/Yours` as `/mnt/d/Mods/Yours`. Translated
    before resolving, it became `C:\\..\\d\\Mods\\Yours`, which Windows reads
    as `C:\\d\\Mods\\Yours` - another drive, a directory nobody named.
    """
    assert config.windows_path_for(Path("/mnt/c/../d/Mods/Yours")) == r"D:\Mods\Yours"
    # Stepping out of the drives altogether is not a drive path at all.
    assert config.windows_path_for(Path("/mnt/c/..")) is None
    assert config.windows_path_for(Path("/mnt/c/../wsl/x")) is None

    # Positive control: a `..` that stays on the drive still translates, to the
    # directory Windows itself would resolve it to.
    assert config.windows_path_for(Path("/mnt/c/Mods/Theirs/../Yours")) == (
        r"C:\Mods\Yours"
    )


def test_a_directory_named_drive_letter_newline_is_not_a_drive():
    r"""`$` in a Python regex also matches just BEFORE a trailing newline.

    So `/mnt/c\n` - a directory whose name is "c" and a newline - matched the
    drive-mount pattern and came back as `C:\` plus a newline. `MOD_NAME` in
    triggers.py anchors with `\Z` for this reason; this pattern did not.
    """
    assert config.windows_path_for(Path("/mnt/c\n")) is None
    assert config.windows_path_for(Path("/mnt/c\n/Mods")) is None

    # Positive control: the bare drive mount still is one.
    assert config.windows_path_for(Path("/mnt/c")) == "C:\\"


def test_an_empty_artifact_name_gets_no_server_tag():
    """MIRRORS `DevArtifacts.ForSide`, WHICH RETURNS AN EMPTY NAME AS GIVEN.

    The C# side guards this on purpose (DevArtifactsTests: "EmptyAndNull
    StayThatWay"): `-server` alone is a real, plausible-looking file in the
    save directory. This side tagged it anyway, so the two disagreed about the
    one name whose disagreement the C# test exists to forbid.
    """
    cfg = config.Config(
        tml_dir=Path("/t"),
        save_dir=Path("/s"),
        mod_source=Path("/m"),
        mod_source_win=None,
        mod_name="m",
        world_win=None,
        taskkill=Path("/k"),
        tasklist=Path("/l"),
        powershell=Path("/p"),
    )

    assert cfg.artifact("", server=True) == cfg.artifact("", server=False)
    assert cfg.artifact("", server=True) == Path("/s")

    # Positive control: real names are still tagged before the extension, and
    # an extensionless one at the end, exactly as DevArtifactsTests pins.
    assert cfg.artifact("m-hooks.txt", server=True) == Path("/s/m-hooks-server.txt")
    assert cfg.artifact("m-hooks.txt", server=False) == Path("/s/m-hooks.txt")
    assert cfg.artifact("m-trigger", server=True) == Path("/s/m-trigger-server")


# --- check, one break at a time ---------------------------------------------


def _break_tml_dir(env, tmp_path):
    env["TMODLOADER_DIR"] = str(tmp_path / "no-tml")
    return "no tModLoader install at"


def _break_tml_dll(env, tmp_path):
    (Path(env["TMODLOADER_DIR"]) / "tModLoader.dll").unlink()
    return "holds no tModLoader.dll"


def _break_save_dir(env, tmp_path):
    env["TMODLOADER_SAVE_DIR"] = str(tmp_path / "no-saves")
    return "no save directory at"


def _break_mod_source(env, tmp_path):
    env["TMODLOADER_MOD_SOURCE"] = str(tmp_path / "NoMod")
    return "no mod source at"


def _break_build_txt(env, tmp_path):
    (Path(env["TMODLOADER_MOD_SOURCE"]) / "build.txt").unlink()
    return "has no build.txt"


def _break_mod_name(env, tmp_path):
    env["TMODLOADER_MOD_NAME"] = "My-Mod"
    return "TMODLOADER_MOD_NAME is 'My-Mod'"


BREAKS = [
    _break_tml_dir,
    _break_tml_dll,
    _break_save_dir,
    _break_mod_source,
    _break_build_txt,
    _break_mod_name,
]


@pytest.mark.parametrize("brk", BREAKS, ids=lambda f: f.__name__)
def test_each_broken_path_is_reported_alone_and_by_its_own_name(tmp_path, brk):
    """ONE BREAK, ONE PROBLEM. A check that reported every problem whatever
    was broken, or the wrong one, would pass a test that only asked for "some
    problem". Positive control first, on the same install."""
    config._claim_support.cache_clear()
    env = {**_install(tmp_path), **windows_tools(tmp_path)}
    assert config.check(config.load(env)) == []

    expected = brk(env, tmp_path)
    problems = config.check(config.load(env))

    assert len(problems) == 1, problems
    assert expected in problems[0], problems


def test_a_probe_write_failure_is_reported_by_check_as_possibly_transient(
    tmp_path, monkeypatch
):
    """`check` turns `_ProbeWriteFailed` into a problem rather than letting it
    escape: `_cfg` only formats what `check` RETURNS, so a raise here would
    reach the client as a traceback. The real create-then-fail write is driven
    in test_a_probe_write_that_fails_part_way_leaves_nothing_behind; this is
    the reporting half."""
    config._claim_support.cache_clear()
    env = {**_install(tmp_path), **windows_tools(tmp_path)}
    real_write_text = Path.write_text
    full = True

    def write_text(self, *args, **kwargs):
        if full and self.name.startswith(".tmodloader-mcp-claimprobe-"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write_text)

    problems = config.check(config.load(env))
    assert len(problems) == 1, problems
    assert "cannot write into" in problems[0]
    assert "No space left on device" in problems[0]
    assert "transient" in problems[0]

    # Positive control: room again, and the very next check is clean.
    full = False
    assert config.check(config.load(env)) == []


def test_an_unclaimable_save_dir_is_reported_by_check(tmp_path, monkeypatch):
    config._claim_support.cache_clear()
    env = {**_install(tmp_path), **windows_tools(tmp_path)}
    assert config.check(config.load(env)) == []  # positive control

    config._claim_support.cache_clear()

    def refuses(src, dst):
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(config.os, "link", refuses)

    problems = config.check(config.load(env))
    assert len(problems) == 1, problems
    assert "cannot support an exclusive claim" in problems[0]
    assert "Operation not permitted" in problems[0]


def test_a_leftover_probe_from_a_killed_process_is_still_a_pass(tmp_path, monkeypatch):
    """A process killed mid-probe leaves `<stem>.claim` behind, and a later
    probe whose name collides with it finds it. Linking onto it is REFUSED,
    which is the property under test, so that is a pass and not a fault - and
    the leftover is cleaned up rather than kept forever. Probe names are per
    call, so the collision is forced by fixing the per-call token."""
    config._claim_support.cache_clear()
    token = config.uuid.UUID(int=0)
    monkeypatch.setattr(config.uuid, "uuid4", lambda: token)
    stem = f".tmodloader-mcp-claimprobe-{os.getpid()}-{token.hex}"
    (tmp_path / f"{stem}.claim").write_text("left by a killed process")
    (tmp_path / "keep.wld").write_text("the user's world")

    assert config._claim_support(str(tmp_path)) is None
    assert sorted(p.name for p in tmp_path.iterdir()) == ["keep.wld"]


def test_a_second_link_that_fails_otherwise_is_a_diagnosis(tmp_path, monkeypatch):
    """The second link must REFUSE (EEXIST). Any other error - the filesystem
    dropping out between the two links - proves nothing about exclusivity and
    is reported with its reason, not taken as a pass."""
    config._claim_support.cache_clear()
    real = config.os.link
    calls = 0

    def second_fails(src, dst):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError(errno.EIO, "Input/output error")
        return real(src, dst)

    monkeypatch.setattr(config.os, "link", second_fails)

    problem = config._claim_support(str(tmp_path))
    assert problem is not None and "Input/output error" in problem
    assert list(tmp_path.iterdir()) == []

    # Positive control: the same real link, both times, is a pass.
    config._claim_support.cache_clear()
    monkeypatch.setattr(config.os, "link", real)
    assert config._claim_support(str(tmp_path)) is None


def test_the_derived_paths_hang_off_the_configured_ones():
    cfg = config.load(
        {
            "TMODLOADER_DIR": "/mnt/d/tML",
            "TMODLOADER_MOD_SOURCE": "/mnt/c/Mods/Yours",
        }
    )

    assert cfg.dotnet == Path("/mnt/d/tML/dotnet/dotnet.exe")
    assert cfg.tml_dll == Path("/mnt/d/tML/tModLoader.dll")
    # The artifacts are named for the mod the source folder names.
    assert cfg.artifacts == config.artifacts_for("Yours")
    assert cfg.artifacts != config.artifacts_for("Mine")
