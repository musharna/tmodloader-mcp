"""Audit: every configuration key and environment variable, value for value.

`tests/test_config.py` pins the incidents. This file pins the CONTRACT around
them: each variable's default, what an empty, whitespace-only or unsubstituted
value falls back to, which of two variables wins, the order `check` reports
problems in and the exact words it uses, and the two consumers that read the
config and nothing else (`build.build` and `server._cfg`).

Every test pairs the rejection it pins with the legitimate value that must
still pass, so a `load` or `check` that rejected everything cannot pass here.

A strict xfail is a real bug, found by this audit and left unfixed because the
source modules are out of scope for this change. Its `reason` names the bug,
and the test turns into an XPASS failure the moment it is fixed. Three more
found here were fixed on master while this was open; their tests stay as
regression tests.
"""

from __future__ import annotations

import dataclasses
import errno
import os
import subprocess
from pathlib import Path

import pytest

from tmodloader_mcp import api, build, config
from tmodloader_mcp import server as server_mod
from tmodloader_mcp.triggers import artifacts_for

# The exact sentences a reader is shown. Written out here rather than imported,
# so a reworded message is a failing test and not a silent change.
NOT_SET = (
    "{name} is not set, and has no default because every plausible value names "
    "somebody's own install"
)

UNEXPANDED_TAIL = (
    ". Whatever started this server never substituted the reference, and "
    "nothing here can recover the value - it was gone before the process "
    "began. `.mcp.json` writes ${...} deliberately, so that no checkout "
    "carries anybody's disk, and the MCP CLIENT is what expands it, against "
    "its own environment. Export these where the client is launched rather "
    "than only in an interactive shell - a client started by a daemon or a "
    "desktop launcher inherits neither - and then restart the client."
)

TOOLS_TAIL = (
    ". This harness drives a WINDOWS tModLoader from WSL2 - it lists and kills "
    "game processes through tasklist.exe and taskkill.exe, and builds through "
    "a Windows path. A native Linux or macOS tModLoader cannot be driven by it "
    "as it stands. If this IS WSL and the tools are simply elsewhere, set the "
    "three variables named above."
)

TOOL_VARIABLES = ("TMODLOADER_TASKKILL", "TMODLOADER_TASKLIST", "TMODLOADER_POWERSHELL")


def _no_win_path(source: Path) -> str:
    return (
        f"cannot tell what {source} is called from Windows: it is not under "
        "/mnt/<drive>, so set TMODLOADER_MOD_SOURCE_WIN. tModLoader builds "
        "inside a Windows process and cannot resolve a WSL path."
    )


def _bad_mod_name(name: str) -> str:
    return (
        f"TMODLOADER_MOD_NAME is {name!r}, which cannot be a mod's internal "
        "name. It becomes the prefix of every artifact filename, so it must be "
        "letters and digits only - a separator would build a path rather than "
        "a name."
    )


def _conflict(win: str, source: str, derived: str) -> str:
    return (
        f"TMODLOADER_MOD_SOURCE_WIN is {win}, but {source} is {derived} from "
        "Windows. Those name one directory and currently name two: every tool "
        "here would drive the first while `build_mod` compiled the second, and "
        "report success for doing it."
    )


def _install(tmp_path: Path) -> dict[str, str]:
    """A complete, valid environment: every path exists and is what it claims.

    Windows' tools are stand-in files, because CI has no `/mnt/c/Windows` and a
    control that relied on the defaults would pass only on a WSL machine.
    """
    tml = tmp_path / "tml"
    tml.mkdir(exist_ok=True)
    (tml / "tModLoader.dll").write_bytes(b"")
    save = tmp_path / "save"
    save.mkdir(exist_ok=True)
    source = tmp_path / "Mymod"
    source.mkdir(exist_ok=True)
    (source / "build.txt").write_text("displayName = Mymod\n")
    tools = tmp_path / "winbin"
    tools.mkdir(exist_ok=True)
    env = {
        "TMODLOADER_DIR": str(tml),
        "TMODLOADER_SAVE_DIR": str(save),
        "TMODLOADER_MOD_SOURCE": str(source),
        "TMODLOADER_MOD_SOURCE_WIN": r"C:\Mymod",
    }
    for variable in TOOL_VARIABLES:
        exe = tools / f"{variable.rsplit('_', 1)[1].lower()}.exe"
        exe.write_bytes(b"")
        env[variable] = str(exe)
    return env


@pytest.fixture(autouse=True)
def _fresh_claim_cache():
    """The claim probe is memoised per directory; no test may see another's."""
    config._claim_support.cache_clear()
    yield
    config._claim_support.cache_clear()


# --- constants and defaults --------------------------------------------------


def test_the_published_constants_are_what_the_readme_documents():
    assert config.REQUIRED == ("TMODLOADER_SAVE_DIR", "TMODLOADER_MOD_SOURCE")
    assert config.REQUIRED_TO_LAUNCH == (
        "TMODLOADER_SAVE_DIR",
        "TMODLOADER_MOD_SOURCE",
        "TMODLOADER_WORLD_WIN",
    )
    assert config.DEFAULT_TML == (
        "/mnt/c/Program Files (x86)/Steam/steamapps/common/tModLoader"
    )
    assert config.DEFAULT_TASKKILL == "/mnt/c/Windows/System32/taskkill.exe"
    assert config.DEFAULT_TASKLIST == "/mnt/c/Windows/System32/tasklist.exe"
    assert config.DEFAULT_POWERSHELL == (
        "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
    )


def test_only_the_required_two_set_resolves_every_other_field_to_its_default():
    cfg = config.load(
        {
            "TMODLOADER_SAVE_DIR": "/mnt/c/Saves",
            "TMODLOADER_MOD_SOURCE": "/mnt/c/Saves/ModSources/Yours",
        }
    )

    assert cfg == config.Config(
        tml_dir=Path(config.DEFAULT_TML),
        save_dir=Path("/mnt/c/Saves"),
        mod_source=Path("/mnt/c/Saves/ModSources/Yours"),
        mod_source_win=r"C:\Saves\ModSources\Yours",
        mod_name="Yours",
        world_win=None,
        taskkill=Path(config.DEFAULT_TASKKILL),
        tasklist=Path(config.DEFAULT_TASKLIST),
        powershell=Path(config.DEFAULT_POWERSHELL),
        unset=(),
        unexpanded=(),
    )


def test_every_variable_is_obeyed_and_trimmed_when_set():
    padded = {
        "TMODLOADER_DIR": "  /opt/tml \t",
        "TMODLOADER_SAVE_DIR": " /srv/saves ",
        "TMODLOADER_MOD_SOURCE": "\t/srv/src/Folder ",
        "TMODLOADER_MOD_SOURCE_WIN": r"  D:\Src\Folder  ",
        "TMODLOADER_MOD_NAME": " Internal ",
        "TMODLOADER_WORLD_WIN": r" C:\W\One.wld ",
        "TMODLOADER_TASKKILL": " /bin/tk ",
        "TMODLOADER_TASKLIST": " /bin/tl ",
        "TMODLOADER_POWERSHELL": " /bin/ps ",
    }

    cfg = config.load(padded)

    assert cfg.tml_dir == Path("/opt/tml")
    assert cfg.save_dir == Path("/srv/saves")
    assert cfg.mod_source == Path("/srv/src/Folder")
    assert cfg.mod_source_win == r"D:\Src\Folder"
    assert cfg.mod_name == "Internal"
    assert cfg.world_win == r"C:\W\One.wld"
    assert cfg.taskkill == Path("/bin/tk")
    assert cfg.tasklist == Path("/bin/tl")
    assert cfg.powershell == Path("/bin/ps")
    assert cfg.unset == ()
    assert cfg.unexpanded == ()


@pytest.mark.parametrize(
    ("variable", "field", "default"),
    [
        ("TMODLOADER_DIR", "tml_dir", config.DEFAULT_TML),
        ("TMODLOADER_TASKKILL", "taskkill", config.DEFAULT_TASKKILL),
        ("TMODLOADER_TASKLIST", "tasklist", config.DEFAULT_TASKLIST),
        ("TMODLOADER_POWERSHELL", "powershell", config.DEFAULT_POWERSHELL),
    ],
)
@pytest.mark.parametrize(
    "absent", ["", "   ", "\t\n", "${{{variable}}}", "${{OTHER}}", "$OTHER"]
)
def test_a_defaulted_variable_that_is_empty_or_a_placeholder_falls_back(
    variable, field, default, absent
):
    """`FOO=` and `FOO=${FOO}` are absence, so the non-personal default applies.

    `Path("")` is the working directory, and a literal `${...}` is a relative
    directory of that name: either one taken at face value is the wrong place.
    """
    value = absent.format(variable=variable)
    assert getattr(config.load({variable: value}), field) == Path(default)

    # Positive control: a real value for the same variable is obeyed.
    assert getattr(config.load({variable: "/x/y"}), field) == Path("/x/y")


def test_mod_name_comes_from_the_folder_unless_the_variable_overrides_it():
    base = {"TMODLOADER_SAVE_DIR": "/s", "TMODLOADER_MOD_SOURCE": "/src/Folder"}

    assert config.load(base).mod_name == "Folder"
    assert config.load({**base, "TMODLOADER_MOD_NAME": "Inner"}).mod_name == "Inner"
    assert config.load({**base, "TMODLOADER_MOD_NAME": "  "}).mod_name == "Folder"

    placeholder = config.load({**base, "TMODLOADER_MOD_NAME": "${TMODLOADER_MOD_NAME}"})
    assert placeholder.mod_name == "Folder"
    assert placeholder.unexpanded == (
        ("TMODLOADER_MOD_NAME", "${TMODLOADER_MOD_NAME}"),
    )


def test_a_trailing_separator_does_not_empty_the_derived_name():
    cfg = config.load({"TMODLOADER_MOD_SOURCE": "/mnt/c/Mods/Folder/"})

    assert cfg.mod_name == "Folder"
    assert cfg.mod_source_win == r"C:\Mods\Folder"


def test_world_is_trimmed_when_set_and_none_when_blank():
    assert config.load({"TMODLOADER_WORLD_WIN": r" C:\W\A.wld "}).world_win == (
        r"C:\W\A.wld"
    )
    assert config.load({"TMODLOADER_WORLD_WIN": ""}).world_win is None
    assert config.load({"TMODLOADER_WORLD_WIN": "  "}).world_win is None
    assert (
        config.load({"TMODLOADER_WORLD_WIN": "$TMODLOADER_WORLD_WIN"}).world_win is None
    )


def test_a_blank_windows_source_is_derived_and_a_set_one_wins():
    base = {"TMODLOADER_MOD_SOURCE": "/mnt/d/Mods/Yours"}

    assert config.load(base).mod_source_win == r"D:\Mods\Yours"
    assert config.load({**base, "TMODLOADER_MOD_SOURCE_WIN": " "}).mod_source_win == (
        r"D:\Mods\Yours"
    )
    assert config.load(
        {**base, "TMODLOADER_MOD_SOURCE_WIN": r"E:\Elsewhere"}
    ).mod_source_win == (r"E:\Elsewhere")


def test_no_mapping_reads_the_process_environment_and_a_mapping_reads_only_itself(
    monkeypatch,
):
    for name in list(os.environ):
        if name.startswith("TMODLOADER_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("TMODLOADER_SAVE_DIR", "/from/env/save")
    monkeypatch.setenv("TMODLOADER_MOD_SOURCE", "/from/env/EnvMod")

    from_env = config.load()
    assert from_env.save_dir == Path("/from/env/save")
    assert from_env.mod_name == "EnvMod"
    assert from_env.unset == ()

    # An explicit mapping must not fall through to os.environ for a key it
    # lacks: that would make every test fixture depend on the developer's shell.
    explicit = config.load({"TMODLOADER_MOD_SOURCE": "/given/Given"})
    assert explicit.save_dir == Path(".")
    assert explicit.unset == ("TMODLOADER_SAVE_DIR",)
    assert explicit.mod_name == "Given"


# --- unset and unexpanded -----------------------------------------------------


def test_unset_names_follow_the_declared_order_and_whitespace_counts():
    assert config.load({}).unset == ("TMODLOADER_SAVE_DIR", "TMODLOADER_MOD_SOURCE")
    assert config.load({"TMODLOADER_SAVE_DIR": " \t"}).unset == (
        "TMODLOADER_SAVE_DIR",
        "TMODLOADER_MOD_SOURCE",
    )
    assert config.load({"TMODLOADER_SAVE_DIR": "/s"}).unset == (
        "TMODLOADER_MOD_SOURCE",
    )
    # Positive control.
    assert (
        config.load({"TMODLOADER_SAVE_DIR": "/s", "TMODLOADER_MOD_SOURCE": "/m"}).unset
        == ()
    )


def test_unexpanded_records_trimmed_literals_sorted_and_only_for_this_server():
    cfg = config.load(
        {
            "TMODLOADER_WORLD_WIN": "  ${TMODLOADER_WORLD_WIN}  ",
            "TMODLOADER_ZZ_FUTURE": "$NOT_SUBSTITUTED",
            "TMODLOADER_DIR": r"C:\Cash$Mod",
            "TMODLOADER_MOD_SOURCE_WIN": r"C:\Users\${USERNAME}\Mod",
            "HOME": "${HOME}",
            "PATH": "$PATH",
        }
    )

    assert cfg.unexpanded == (
        ("TMODLOADER_MOD_SOURCE_WIN", r"C:\Users\${USERNAME}\Mod"),
        ("TMODLOADER_WORLD_WIN", "${TMODLOADER_WORLD_WIN}"),
        ("TMODLOADER_ZZ_FUTURE", "$NOT_SUBSTITUTED"),
    )
    # A `$` mid-path is a real Windows spelling and is kept as one.
    assert cfg.tml_dir == Path(r"C:\Cash$Mod")


def test_a_braced_reference_with_a_suffix_is_absent_but_a_bare_one_is_a_path():
    braced = config.load({"TMODLOADER_SAVE_DIR": "${TMODLOADER_SAVE_DIR}/Worlds"})
    assert braced.save_dir == Path(".")
    assert braced.unexpanded == (
        ("TMODLOADER_SAVE_DIR", "${TMODLOADER_SAVE_DIR}/Worlds"),
    )
    assert braced.unset == ("TMODLOADER_MOD_SOURCE",)

    # The bare form is matched only as the whole value, by design.
    bare = config.load({"TMODLOADER_SAVE_DIR": "$TMODLOADER_SAVE_DIR/Worlds"})
    assert bare.save_dir == Path("$TMODLOADER_SAVE_DIR/Worlds")
    assert bare.unexpanded == ()


def test_check_reports_the_placeholder_first_then_each_unset_name_and_nothing_else():
    problems = config.check(
        config.load({"TMODLOADER_SAVE_DIR": "${TMODLOADER_SAVE_DIR}"})
    )

    assert problems == [
        "TMODLOADER_SAVE_DIR is still the text ${TMODLOADER_SAVE_DIR}"
        + UNEXPANDED_TAIL,
        NOT_SET.format(name="TMODLOADER_MOD_SOURCE"),
    ]


def test_several_placeholders_are_one_problem_joined_in_sorted_order():
    problems = config.check(
        config.load(
            {
                "TMODLOADER_SAVE_DIR": "${TMODLOADER_SAVE_DIR}",
                "TMODLOADER_MOD_SOURCE": "$TMODLOADER_MOD_SOURCE",
            }
        )
    )

    assert problems == [
        "TMODLOADER_MOD_SOURCE is still the text $TMODLOADER_MOD_SOURCE, "
        "TMODLOADER_SAVE_DIR is still the text ${TMODLOADER_SAVE_DIR}" + UNEXPANDED_TAIL
    ]


def test_a_placeholder_in_a_variable_nothing_reads_still_stops_the_server(tmp_path):
    env = _install(tmp_path)
    assert config.check(config.load(env)) == []  # positive control

    problems = config.check(config.load({**env, "TMODLOADER_FUTURE": "${FUTURE}"}))

    assert problems == [
        "TMODLOADER_FUTURE is still the text ${FUTURE}" + UNEXPANDED_TAIL
    ]


# --- check: order, completeness and exact wording -----------------------------


def test_a_clean_install_reports_nothing(tmp_path):
    assert config.check(config.load(_install(tmp_path))) == []


def test_every_path_problem_is_reported_in_one_pass_in_a_fixed_order(tmp_path):
    nowhere = tmp_path / "nowhere"
    env = {
        "TMODLOADER_DIR": str(nowhere / "tml"),
        "TMODLOADER_SAVE_DIR": str(nowhere / "save"),
        "TMODLOADER_MOD_SOURCE": str(nowhere / "Mod"),
        "TMODLOADER_MOD_NAME": "bad-name",
        **{variable: str(nowhere / variable) for variable in TOOL_VARIABLES},
    }

    problems = config.check(config.load(env))

    assert problems == [
        f"no tModLoader install at {nowhere / 'tml'} (set TMODLOADER_DIR)",
        f"no save directory at {nowhere / 'save'} (set TMODLOADER_SAVE_DIR)",
        f"no mod source at {nowhere / 'Mod'} (set TMODLOADER_MOD_SOURCE)",
        _bad_mod_name("bad-name"),
        "cannot reach Windows' own process tools: "
        f"TMODLOADER_TASKLIST ({nowhere / 'TMODLOADER_TASKLIST'}); "
        f"TMODLOADER_TASKKILL ({nowhere / 'TMODLOADER_TASKKILL'}); "
        f"TMODLOADER_POWERSHELL ({nowhere / 'TMODLOADER_POWERSHELL'})" + TOOLS_TAIL,
        _no_win_path(nowhere / "Mod"),
    ]


def test_an_install_directory_without_the_dll_says_so(tmp_path):
    env = _install(tmp_path)
    tml = Path(env["TMODLOADER_DIR"])

    assert config.check(config.load(env)) == []  # positive control
    (tml / "tModLoader.dll").unlink()
    (tml / "tModLoader.dll").mkdir()  # a directory by that name is not the DLL

    assert config.check(config.load(env)) == [
        f"{tml} exists but holds no tModLoader.dll"
    ]


def test_a_mod_source_without_build_txt_is_not_a_mod(tmp_path):
    env = _install(tmp_path)
    source = Path(env["TMODLOADER_MOD_SOURCE"])

    assert config.check(config.load(env)) == []  # positive control
    (source / "build.txt").unlink()

    assert config.check(config.load(env)) == [
        f"{source} has no build.txt, so it is not a mod source"
    ]


def test_a_save_directory_that_is_a_file_is_no_save_directory(tmp_path):
    env = _install(tmp_path)
    assert config.check(config.load(env)) == []  # positive control

    as_file = tmp_path / "a-file"
    as_file.write_text("")
    env["TMODLOADER_SAVE_DIR"] = str(as_file)

    assert config.check(config.load(env)) == [
        f"no save directory at {as_file} (set TMODLOADER_SAVE_DIR)"
    ]


def test_a_save_directory_that_refuses_the_probe_write_is_reported_then_retried(
    tmp_path, monkeypatch
):
    env = _install(tmp_path)
    save = Path(env["TMODLOADER_SAVE_DIR"])
    real_write_text = Path.write_text
    refused = []

    def refuse_once(self, *args, **kwargs):
        if self.parent == save and not refused:
            refused.append(self)
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", refuse_once)

    assert config.check(config.load(env)) == [
        (
            f"cannot write into {save} to test whether it can support an exclusive "
            "claim on the trigger file (Permission denied). This may be transient - "
            "a full disk, a momentary lock - so it is reported rather than assumed "
            "permanent; the next call tries again."
        )
    ]
    # Positive control, and the property the message promises: not memoised.
    assert config.check(config.load(env)) == []
    assert len(refused) == 1


@pytest.mark.parametrize("name", ["bad-name", "My Mod", "Mod_1", "Mød", "a/b", "a.b"])
def test_a_mod_name_that_is_not_letters_and_digits_is_refused(tmp_path, name):
    env = _install(tmp_path)

    assert config.check(config.load({**env, "TMODLOADER_MOD_NAME": "Good123"})) == []
    assert config.check(config.load({**env, "TMODLOADER_MOD_NAME": name})) == [
        _bad_mod_name(name)
    ]


def test_a_tool_path_that_is_a_directory_counts_as_missing(tmp_path):
    env = _install(tmp_path)
    assert config.check(config.load(env)) == []  # positive control

    folder = tmp_path / "taskkill-dir"
    folder.mkdir()
    env["TMODLOADER_TASKKILL"] = str(folder)

    assert config.check(config.load(env)) == [
        f"cannot reach Windows' own process tools: TMODLOADER_TASKKILL ({folder})"
        + TOOLS_TAIL
    ]


def test_check_does_not_mutate_or_replace_the_config(tmp_path):
    cfg = config.load(_install(tmp_path))
    before = dataclasses.replace(cfg)

    assert config.check(cfg) == []
    assert cfg == before
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.save_dir = tmp_path  # type: ignore[misc]


# --- the mod source's two names -----------------------------------------------


@pytest.mark.parametrize(
    ("wsl", "win"),
    [
        ("/mnt/C/Mods", r"C:\Mods"),
        ("/mnt/c", "C:\\"),
        ("/mnt/z/a b/c (1)", r"Z:\a b\c (1)"),
        ("/mnt/c/Mods/Folder/", r"C:\Mods\Folder"),
    ],
)
def test_a_drive_mount_translates_to_its_letter(wsl, win):
    assert config.windows_path_for(Path(wsl)) == win


@pytest.mark.parametrize("wsl", ["/mnt/cd/x", "/mnt/1/x", "/mnt", "/mntc/x", "mnt/c/x"])
def test_something_that_only_resembles_a_drive_mount_is_not_translated(wsl):
    assert config.windows_path_for(Path(wsl)) is None
    # Positive control: the same shape with a real drive mount does translate.
    assert config.windows_path_for(Path("/mnt/c/x")) == r"C:\x"


def test_case_and_a_trailing_backslash_do_not_make_two_directories():
    source = {"TMODLOADER_MOD_SOURCE": "/mnt/c/Mods/MyMod"}

    same = config.load({**source, "TMODLOADER_MOD_SOURCE_WIN": "c:\\mods\\MYMOD\\"})
    assert config._windows_source_problems(same) == []

    other = config.load({**source, "TMODLOADER_MOD_SOURCE_WIN": r"C:\Mods\Other"})
    assert config._windows_source_problems(other) == [
        _conflict(r"C:\Mods\Other", "/mnt/c/Mods/MyMod", r"C:\Mods\MyMod")
    ]


def test_forward_slashes_in_the_windows_source_name_the_same_directory(tmp_path):
    """REGRESSION, found by this audit and fixed on master meanwhile.

    Windows accepts `/` as a separator, so `C:/Mods/MyMod` and `C:\\Mods\\MyMod`
    are one directory and `-build C:/Mods/MyMod` builds it. `check` used to
    report "Those name one directory and currently name two", and `_cfg` turned
    that into a refusal of every tool, so a working config could not be used.
    """
    source = {"TMODLOADER_MOD_SOURCE": "/mnt/c/Mods/MyMod"}

    # Positive control: the backslash spelling of the same directory passes.
    backslashed = config.load({**source, "TMODLOADER_MOD_SOURCE_WIN": r"C:\Mods\MyMod"})
    assert config._windows_source_problems(backslashed) == []

    forward = config.load({**source, "TMODLOADER_MOD_SOURCE_WIN": "C:/Mods/MyMod"})
    assert config._windows_source_problems(forward) == []

    # And a forward-slashed DIFFERENT directory is still a conflict, so the fix
    # did not get there by comparing less.
    other = config.load({**source, "TMODLOADER_MOD_SOURCE_WIN": "C:/Mods/Other"})
    assert config._windows_source_problems(other) == [
        _conflict("C:/Mods/Other", "/mnt/c/Mods/MyMod", r"C:\Mods\MyMod")
    ]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "check() accepts a WSL path as TMODLOADER_MOD_SOURCE_WIN when the source "
        "is outside /mnt/<drive>, and build hands it to Windows tModLoader"
    ),
)
def test_a_wsl_path_given_as_the_windows_source_is_reported(tmp_path):
    """BUG: `config._windows_source_problems` (`derived is None` early return).

    The README tells a user with a source outside `/mnt/<drive>` to set
    `TMODLOADER_MOD_SOURCE_WIN`. Setting it to the WSL path they already have
    passes `check` with no problem at all: `derived` is None, so the conflict
    check returns early, and `build` then runs `-build /home/.../MyMod` inside a
    Windows process that cannot resolve it. The same mistake in
    TMODLOADER_WORLD_WIN is refused by `session.world_problem`.

    The controls run on a source UNDER a drive mount, where the comparison
    actually executes: there a WSL spelling IS caught and the real Windows name
    passes. A control on the non-/mnt source itself would be vacuous - that
    branch validates nothing, so any value at all passes it today.
    """
    on_drive = {**_install(tmp_path), "TMODLOADER_MOD_SOURCE": "/mnt/c/Mods/Mymod"}

    # Positive control: the right Windows name for a drive-mounted source passes.
    right = config.load({**on_drive, "TMODLOADER_MOD_SOURCE_WIN": r"C:\Mods\Mymod"})
    assert config._windows_source_problems(right) == []

    # Negative control: its WSL spelling given as the Windows name is caught.
    wsl = config.load({**on_drive, "TMODLOADER_MOD_SOURCE_WIN": "/mnt/c/Mods/Mymod"})
    assert config._windows_source_problems(wsl) == [
        _conflict("/mnt/c/Mods/Mymod", "/mnt/c/Mods/Mymod", r"C:\Mods\Mymod")
    ]

    # The bug: the same mistake for a source outside /mnt/<drive> is not.
    env = _install(tmp_path)
    source = env["TMODLOADER_MOD_SOURCE"]
    assert not source.startswith("/mnt/")
    problems = config.check(config.load({**env, "TMODLOADER_MOD_SOURCE_WIN": source}))
    assert any("TMODLOADER_MOD_SOURCE_WIN" in p for p in problems), problems


def test_no_windows_name_for_a_source_outside_a_drive_is_one_exact_problem(tmp_path):
    env = _install(tmp_path)
    del env["TMODLOADER_MOD_SOURCE_WIN"]
    source = Path(env["TMODLOADER_MOD_SOURCE"])

    assert config.check(config.load(env)) == [_no_win_path(source)]
    # Positive control: naming it is the whole remedy.
    assert (
        config.check(config.load({**env, "TMODLOADER_MOD_SOURCE_WIN": r"C:\M"})) == []
    )


# --- the derived paths on Config ---------------------------------------------


def test_the_paths_a_config_derives(tmp_path):
    cfg = config.load({**_install(tmp_path), "TMODLOADER_MOD_NAME": "Biomancy"})
    tml = tmp_path / "tml"
    save = tmp_path / "save"

    assert cfg.dotnet == tml / "dotnet" / "dotnet.exe"
    assert cfg.tml_dll == tml / "tModLoader.dll"
    assert cfg.artifacts == artifacts_for("Biomancy")
    assert cfg.artifacts.trigger == "biomancy-capture.trigger"

    assert cfg.artifact("biomancy-diag.txt", server=False) == save / "biomancy-diag.txt"
    assert cfg.artifact("biomancy-diag.txt", server=True) == (
        save / "biomancy-diag-server.txt"
    )
    # Only the LAST extension moves, as C#'s Path.GetFileNameWithoutExtension.
    assert cfg.artifact("a.b.txt", server=True) == save / "a.b-server.txt"
    assert cfg.artifact("noext", server=True) == save / "noext-server"


# --- the two consumers that read nothing but the config ----------------------


def test_build_refuses_a_missing_windows_name_and_passes_a_present_one_verbatim(
    tmp_path, monkeypatch
):
    env = _install(tmp_path)
    del env["TMODLOADER_MOD_SOURCE_WIN"]
    without = config.load(env)
    ran: list[tuple[list[str], dict]] = []

    def fake_run(args, **kwargs):
        ran.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(build.subprocess, "run", fake_run)

    with pytest.raises(config.ConfigError) as refused:
        build.build(without)
    assert str(refused.value) == (
        f"{without.mod_source} has no known Windows path, so there is nothing to "
        "hand `-build`. Set TMODLOADER_MOD_SOURCE_WIN."
    )
    assert ran == []

    # Positive control: with the name set, it is what reaches tModLoader.
    with_win = config.load({**env, "TMODLOADER_MOD_SOURCE_WIN": r"E:\Exact Name"})
    build.build(with_win, timeout=12)

    assert len(ran) == 1
    args, kwargs = ran[0]
    assert args == [
        str(tmp_path / "tml" / "dotnet" / "dotnet.exe"),
        "tModLoader.dll",
        "-server",
        "-build",
        r"E:\Exact Name",
    ]
    assert kwargs["cwd"] == str(tmp_path / "tml")
    assert kwargs["timeout"] == 12


def _clear_tmodloader_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith("TMODLOADER_"):
            monkeypatch.delenv(name)


def test_the_server_refuses_with_every_problem_and_serves_a_clean_config(
    tmp_path, monkeypatch
):
    _clear_tmodloader_env(monkeypatch)

    with pytest.raises(RuntimeError) as refused:
        server_mod._cfg()
    assert str(refused.value) == (
        "configuration is unusable:\n"
        f"  - {NOT_SET.format(name='TMODLOADER_SAVE_DIR')}\n"
        f"  - {NOT_SET.format(name='TMODLOADER_MOD_SOURCE')}"
    )

    # Positive control: the same entry point, configured, returns the config.
    env = _install(tmp_path)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    assert server_mod._cfg() == config.load(env)


# --- the API index cache, the one path read from a non-TMODLOADER variable ---


def _config_without_dll(tmp_path: Path) -> config.Config:
    return config.load({**_install(tmp_path), "TMODLOADER_DIR": str(tmp_path / "x")})


def test_the_index_cache_honours_an_absolute_xdg_and_defaults_under_home(
    tmp_path, monkeypatch
):
    cfg = _config_without_dll(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert api.index_path_for(cfg) == (
        tmp_path / "xdg" / "tmodloader-mcp" / "api-absent.txt"
    )

    monkeypatch.delenv("XDG_CACHE_HOME")
    assert api.index_path_for(cfg) == (
        tmp_path / "home" / ".cache" / "tmodloader-mcp" / "api-absent.txt"
    )


def test_the_index_cache_is_keyed_by_the_dll_it_describes(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    cfg = config.load(_install(tmp_path))
    cfg.tml_dll.write_bytes(b"12345")
    os.utime(cfg.tml_dll, (1_700_000_000, 1_700_000_000))

    assert api.index_path_for(cfg).name == "api-5-1700000000.txt"
    # Positive control: no DLL is its own key, not a crash and not a stale one.
    cfg.tml_dll.unlink()
    assert api.index_path_for(cfg).name == "api-absent.txt"


def test_an_empty_xdg_cache_home_falls_back_to_the_home_cache(tmp_path, monkeypatch):
    """REGRESSION, found by this audit and fixed on master meanwhile.

    The XDG spec: "If $XDG_CACHE_HOME is either not set or empty, a default
    equal to $HOME/.cache should be used." `os.environ.get(key, default)`
    returned "" for `XDG_CACHE_HOME=`, `Path("")` is the working directory, and
    `ensure_index` then created `./tmodloader-mcp/api-*.txt` wherever the server
    was started - the `FOO=` class `config._setting` was written to stop.
    """
    cfg = _config_without_dll(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    expected = tmp_path / "home" / ".cache" / "tmodloader-mcp" / "api-absent.txt"

    # Positive control: unset is already right.
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    assert api.index_path_for(cfg) == expected

    monkeypatch.setenv("XDG_CACHE_HOME", "")
    assert api.index_path_for(cfg) == expected


def test_a_relative_xdg_cache_home_is_ignored(tmp_path, monkeypatch):
    """REGRESSION, found by this audit and fixed on master meanwhile.

    The XDG spec: "All paths set in these environment variables must be
    absolute. If an implementation encounters a relative path in any of these
    variables it should consider the path invalid and ignore it." Here
    `XDG_CACHE_HOME=cache` used to resolve to `cache/tmodloader-mcp/...`
    relative to whatever directory the MCP client started the server in.
    """
    cfg = _config_without_dll(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    # Positive control: an absolute value is obeyed.
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "abs"))
    assert (
        api.index_path_for(cfg)
        == tmp_path / "abs" / "tmodloader-mcp" / "api-absent.txt"
    )

    monkeypatch.setenv("XDG_CACHE_HOME", "relative/cache")
    assert api.index_path_for(cfg) == (
        tmp_path / "home" / ".cache" / "tmodloader-mcp" / "api-absent.txt"
    )
