"""Invariants of `config`, checked over tables rather than single examples.

Table-driven rather than hypothesis-driven: hypothesis is not a dev dependency
here, and adding one would mean touching the lockfile. The tables are built
as cross products so each invariant is checked over every combination of the
axes it depends on, not just the one example a hand-written test picks.
"""

from __future__ import annotations

import itertools
import posixpath
import string
from pathlib import Path

import pytest

from tmodloader_mcp import config

DRIVES = string.ascii_letters

#: Path tails under a drive mount, as WSL components. Spaces, parentheses,
#: dots inside names, `$`, unicode and a leading dot are all real Windows names.
TAILS = [
    (),
    ("Mods",),
    ("Program Files (x86)", "Steam", "steamapps", "common", "tModLoader"),
    ("Users", "someone", "Documents", "My Games", "Terraria"),
    ("a.b", "c.d.e"),
    ("Cash$Mod",),
    ("Straße", "ﬁle", "Éclair", "日本"),
    (".hidden", "x"),
]

#: Inputs that are not a drive mount at all, and must never be guessed at.
NOT_A_DRIVE = [
    "/",
    "/mnt",
    "/mnt/",
    "/mnt/wsl",
    "/mnt/wsl/x",
    "/mnt/cd",
    "/mnt/c1/x",
    "/mnt/_/x",
    "/mnt/ç/x",
    "/mnt/c\n",
    "/mnt/c\n/x",
    "/home/someone",
    "//mnt/c/x",
    "relative/path",
    "mnt/c/x",
    "/mnt/c/..",
    "/mnt/c/../..",
    "/mnt/c/../wsl/x",
    "/media/c/x",
]


def _wsl(drive: str, tail: tuple[str, ...]) -> str:
    return "/".join(("/mnt", drive, *tail))


# --- windows_path_for -------------------------------------------------------


@pytest.mark.parametrize(("drive", "tail"), list(itertools.product(DRIVES, TAILS)))
def test_every_drive_path_translates_to_its_letter_and_components(drive, tail):
    """`/mnt/<x>/a/b` is `X:\\a\\b` for every letter and every tail."""
    assert config.windows_path_for(Path(_wsl(drive, tail))) == (
        f"{drive.upper()}:\\" + "\\".join(tail)
    )


@pytest.mark.parametrize("text", NOT_A_DRIVE)
def test_a_path_that_is_not_a_drive_mount_is_never_translated(text):
    assert config.windows_path_for(Path(text)) is None


@pytest.mark.parametrize(("drive", "tail"), list(itertools.product("cCdZ", TAILS)))
def test_a_translation_round_trips_to_the_normalised_wsl_path(drive, tail):
    """Reading the Windows answer back as WSL would gives the input again."""
    win = config.windows_path_for(Path(_wsl(drive, tail)))
    assert win is not None

    letter, rest = win.split(":\\", 1)
    back = "/".join(("/mnt", letter.lower(), *(rest.split("\\") if rest else ())))
    assert back == _wsl(drive.lower(), tail)


#: Spellings that WSL resolves to the same directory as the plain path.
#: `Path` already collapses `//` and `.`; `..` is the one it leaves alone.
EQUIVALENT_SPELLINGS = [
    ("/mnt/c/Mods/Yours", "/mnt/c/Mods/Other/../Yours"),
    ("/mnt/c/Mods/Yours", "/mnt/c/Mods/./Yours"),
    ("/mnt/c/Mods/Yours", "/mnt/c//Mods///Yours/"),
    ("/mnt/d/Mods/Yours", "/mnt/c/../d/Mods/Yours"),
    ("/mnt/d/Mods/Yours", "/mnt/c/x/y/../../../d/Mods/Yours"),
    ("/mnt/c", "/mnt/c/Mods/.."),
]


@pytest.mark.parametrize(("plain", "spelled"), EQUIVALENT_SPELLINGS)
def test_two_spellings_of_one_wsl_directory_translate_alike(plain, spelled):
    assert posixpath.normpath(spelled) == plain  # the table's own premise
    assert config.windows_path_for(Path(spelled)) == config.windows_path_for(
        Path(plain)
    )
    assert config.windows_path_for(Path(plain)) is not None


@pytest.mark.parametrize(("drive", "tail"), list(itertools.product("cZ", TAILS)))
def test_a_translation_never_carries_a_wsl_separator_or_parent_step(drive, tail):
    win = config.windows_path_for(Path(_wsl(drive, (*tail, "x", ".."))))
    assert win is not None
    assert "/" not in win
    assert ".." not in win.split("\\")


# --- _same_windows_path -----------------------------------------------------


def _respellings(win: str) -> list[str]:
    """Ways to write `win` that Windows reads as the same directory."""
    return [
        win,
        win.replace("\\", "/"),
        win + "\\",
        # ASCII letters only: `str.upper` maps `ß` to `SS`, which NTFS does not.
        "".join(c.swapcase() if c.isascii() else c for c in win),
        win.lower(),
        win.replace("\\", "\\\\"),
        win.replace(":\\", ":\\.\\"),
    ]


@pytest.mark.parametrize(("drive", "tail"), list(itertools.product("cZ", TAILS[1:])))
def test_every_respelling_of_a_derived_path_is_the_same_directory(drive, tail):
    derived = config.windows_path_for(Path(_wsl(drive, tail)))
    assert derived is not None

    for spelling in _respellings(derived):
        assert config._same_windows_path(derived, spelling), spelling
        assert config._same_windows_path(spelling, derived), spelling  # symmetric

    # Negative control: another leaf is another directory, however it is
    # spelled.
    other = derived + "2"
    for spelling in _respellings(derived):
        assert not config._same_windows_path(other, spelling), spelling


#: Pairs NTFS keeps apart even though Unicode case FOLDING joins them: its
#: upcase table is one UTF-16 unit to one, so nothing expands or contracts.
NTFS_DISTINCT = [
    ("Straße", "STRASSE"),
    ("Straße", "Strasse"),
    ("ﬁle", "FILE"),
    ("ﬀ", "ff"),
    ("ŉ", "ʼN"),
    ("\u212a", "k"),  # KELVIN SIGN, which casefolds to k
    ("\U00010428", "\U00010400"),  # Deseret: outside the table's 16 bits
]

#: Pairs NTFS treats as one name.
NTFS_SAME = [
    ("Straße", "STRAßE"),
    ("éclair", "ÉCLAIR"),
    ("ω", "Ω"),
    ("ſ", "S"),  # LONG S uppercases to S, one unit to one
    ("日本", "日本"),
]


@pytest.mark.parametrize(("left", "right"), NTFS_DISTINCT)
def test_names_ntfs_keeps_apart_are_not_the_same_directory(left, right):
    assert not config._same_windows_path(f"C:\\Mods\\{left}", f"C:\\Mods\\{right}")


@pytest.mark.parametrize(("left", "right"), NTFS_SAME)
def test_names_ntfs_treats_as_one_are_the_same_directory(left, right):
    assert config._same_windows_path(f"C:\\Mods\\{left}", f"c:/mods/{right}")


# --- _setting and load ------------------------------------------------------

#: Every variable `load` reads, with how to recognise it on the result.
READ = {
    "TMODLOADER_DIR": lambda c: c.tml_dir,
    "TMODLOADER_SAVE_DIR": lambda c: c.save_dir,
    "TMODLOADER_MOD_SOURCE": lambda c: c.mod_source,
    "TMODLOADER_MOD_SOURCE_WIN": lambda c: c.mod_source_win,
    "TMODLOADER_MOD_NAME": lambda c: c.mod_name,
    "TMODLOADER_WORLD_WIN": lambda c: c.world_win,
    "TMODLOADER_TASKKILL": lambda c: c.taskkill,
    "TMODLOADER_TASKLIST": lambda c: c.tasklist,
    "TMODLOADER_POWERSHELL": lambda c: c.powershell,
}

#: Values that mean "not given", whatever variable carries them.
ABSENT = ["", "   ", "\t\n", "${X}", "$X", " ${TMODLOADER_DIR} ", "${A}/Worlds"]


@pytest.mark.parametrize(("name", "blank"), list(itertools.product(READ, ABSENT)))
def test_an_absent_value_reads_the_same_as_no_variable_at_all(name, blank):
    """Empty, whitespace or a placeholder resolves exactly as unset does."""
    unset = config.load({})
    given = config.load({name: blank})

    assert READ[name](given) == READ[name](unset)


@pytest.mark.parametrize("name", READ)
def test_a_real_value_is_used_stripped_of_surrounding_whitespace(name):
    value = "/mnt/c/Some Dir/Value1"
    cfg = config.load({name: f"  {value}\n"})

    got = READ[name](cfg)
    assert str(got) == value, (name, got)


#: Each state a required variable can be in, and which list should name it.
REQUIRED_STATES = {
    "missing": (None, "unset"),
    "empty": ("", "unset"),
    "blank": ("  ", "unset"),
    "placeholder": ("${TMODLOADER_X}", "unexpanded"),
    "bare": ("$TMODLOADER_X", "unexpanded"),
    "real": ("/mnt/c/real", None),
}


@pytest.mark.parametrize(
    "states", list(itertools.product(REQUIRED_STATES, repeat=len(config.REQUIRED)))
)
def test_each_absent_required_variable_is_named_once_in_the_right_list(states):
    env = {}
    expected = {"unset": set(), "unexpanded": set()}
    for name, state in zip(config.REQUIRED, states, strict=True):
        value, where = REQUIRED_STATES[state]
        if value is not None:
            env[name] = value
        if where:
            expected[where].add(name)

    cfg = config.load(env)
    named_unexpanded = [name for name, _ in cfg.unexpanded]

    assert set(cfg.unset) == expected["unset"]
    assert set(named_unexpanded) == expected["unexpanded"]
    assert not set(cfg.unset) & set(named_unexpanded)
    assert len(named_unexpanded) == len(set(named_unexpanded))

    problems = config.check(cfg)
    if expected["unset"] or expected["unexpanded"]:
        # Reported alone: one per unset variable, one for every placeholder.
        assert len(problems) == len(cfg.unset) + bool(cfg.unexpanded), problems


def test_unexpanded_is_sorted_and_only_ever_names_this_servers_variables():
    env = {
        "TMODLOADER_Z": "${Z}",
        "TMODLOADER_A": "$A",
        "OTHER_THING": "${OTHER}",
        "TMODLOADER_MOD_SOURCE": "  ${TMODLOADER_MOD_SOURCE}  ",
        "TMODLOADER_DIR": "/mnt/c/real",
    }
    cfg = config.load(env)

    assert cfg.unexpanded == (
        ("TMODLOADER_A", "$A"),
        ("TMODLOADER_MOD_SOURCE", "${TMODLOADER_MOD_SOURCE}"),
        ("TMODLOADER_Z", "${Z}"),
    )


@pytest.mark.parametrize("state", list(REQUIRED_STATES))
def test_load_does_not_change_the_mapping_it_reads(state):
    value, _ = REQUIRED_STATES[state]
    env = {"TMODLOADER_DIR": " /x ", "TMODLOADER_MOD_SOURCE": "/mnt/c/m"}
    if value is not None:
        env["TMODLOADER_SAVE_DIR"] = value
    before = dict(env)

    config.load(env)

    assert env == before


# --- Config.artifact --------------------------------------------------------

#: name -> the server name DevArtifacts.ForSide gives it, as DevArtifactsTests
#: pins (responder/tests/DevArtifactsTests.cs) plus this harness's own shapes.
SERVER_NAMES = {
    "biomancy-hooks.txt": "biomancy-hooks-server.txt",
    "biomancy-capture.trigger": "biomancy-capture-server.trigger",
    "biomancy-diag.txt": "biomancy-diag-server.txt",
    "biomancy-capture": "biomancy-capture-server",
    "m-diag-n43n-003f.txt": "m-diag-n43n-003f-server.txt",
    ".hidden": "-server.hidden",
    "": "",
}


def _cfg(save: Path) -> config.Config:
    return config.Config(
        tml_dir=Path("/t"),
        save_dir=save,
        mod_source=Path("/m"),
        mod_source_win=None,
        mod_name="m",
        world_win=None,
        taskkill=Path("/k"),
        tasklist=Path("/l"),
        powershell=Path("/p"),
    )


@pytest.mark.parametrize(("name", "server_name"), SERVER_NAMES.items())
@pytest.mark.parametrize("save", [Path("/s"), Path("/mnt/c/Users/x/Saves")])
def test_artifact_names_mirror_dev_artifacts_for_side(save, name, server_name):
    cfg = _cfg(save)

    assert cfg.artifact(name, server=False) == save / name
    assert cfg.artifact(name, server=True) == save / server_name


@pytest.mark.parametrize("name", [n for n in SERVER_NAMES if n])
def test_the_two_sides_never_share_a_file_and_never_leave_the_save_dir(name):
    cfg = _cfg(Path("/s"))
    client = cfg.artifact(name, server=False)
    server = cfg.artifact(name, server=True)

    assert client != server
    assert client.parent == server.parent == Path("/s")
    # The tag goes before the extension, so the extension is kept. Compared
    # on the text after the last dot, as .NET's GetExtension reads it:
    # pathlib says `.hidden` has no suffix, .NET says it is all suffix.
    _, dot, ext = name.rpartition(".")
    assert server.name.endswith(f"-server.{ext}" if dot else "-server")
