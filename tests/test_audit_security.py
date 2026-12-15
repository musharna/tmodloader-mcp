"""Security audit: subprocess construction, path handling, secrets in error
text, and trust in state read back off disk.

TWO KINDS OF TEST LIVE HERE.

Passing tests pin a property that already holds and had no test driving the
real boundary: the argument vectors handed to `dotnet.exe`, `powershell.exe`
and `taskkill.exe` are run for real against stand-in executables written into
tmp_path, so a shell-joined command line or an interpolated query would fail
on what the child process actually received rather than on what a mock
recorded.

Strict-xfail tests each reproduce one bug found by this audit, and are marked
`raises=Reproduced`: only the assertion that states the bug raises that type.
A positive control in the same test that fails raises a plain AssertionError,
which `raises=` does not accept, so a broken control turns the test red rather
than hiding inside the expected failure.
"""

from __future__ import annotations

import json
import shutil
import stat
import sys
from pathlib import Path

import pytest

from tmodloader_mcp import api, build, captures, inventory, logs, saves, session
from tmodloader_mcp import config as config_mod


class Reproduced(AssertionError):
    """Raised only by the assertion that reproduces a recorded bug."""


def _xfail(reason: str):
    return pytest.mark.xfail(strict=True, raises=Reproduced, reason=reason)


def _cfg(root: Path, **overrides) -> config_mod.Config:
    save = root / "tModLoader"
    (save / "Worlds").mkdir(parents=True, exist_ok=True)
    (save / "Players").mkdir(parents=True, exist_ok=True)
    fields = {
        "tml_dir": root / "game",
        "save_dir": save,
        "mod_source": root / "src",
        "mod_source_win": r"C:\src",
        "mod_name": "Yours",
        "world_win": r"C:\Worlds\W.wld",
        "taskkill": root / "bin" / "taskkill.exe",
        "tasklist": root / "bin" / "tasklist.exe",
        "powershell": root / "bin" / "powershell.exe",
    }
    fields.update(overrides)
    return config_mod.Config(**fields)


def _stand_in(path: Path, body: str) -> Path:
    """A real executable at `path`: this interpreter running `body`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable} -I\n{body}", encoding="utf-8")
    path.chmod(stat.S_IRWXU)
    return path


def _no_pids(_cfg: config_mod.Config) -> set[int]:
    return set()


# ---- subprocess construction: driven through real child processes ----------

#: Everything a shell would act on: a quote to close the argument, a command
#: separator, both substitution forms, a background `&` and a newline.
HOSTILE_SOURCE = (
    'C:\\mods\\Yours"; touch PWNED; echo $(touch PWNED2)`touch PWNED3` & x\nz'
)


def test_build_hands_the_mod_source_to_dotnet_as_one_argument(tmp_path):
    """`-build`'s operand comes from TMODLOADER_MOD_SOURCE_WIN, and arrives at
    the child as exactly one argv element with no shell in between: nothing
    in it runs, and the working directory is the install."""
    cfg = _cfg(tmp_path, mod_source_win=HOSTILE_SOURCE)
    _stand_in(
        cfg.tml_dir / "dotnet" / "dotnet.exe",
        "import json, os, sys\n"
        "print(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd()}))\n"
        "print('Compilation finished with 0 errors and 2 warnings')\n",
    )

    result = build.build(cfg, timeout=60)

    # POSITIVE CONTROL: the build ran and its verdict was read.
    assert (result.ok, result.errors, result.warnings) == (True, 0, 2)
    seen = json.loads(result.output.splitlines()[0])
    assert seen == {
        "argv": ["tModLoader.dll", "-server", "-build", HOSTILE_SOURCE],
        "cwd": str(cfg.tml_dir),
    }
    assert sorted(p.name for p in tmp_path.rglob("PWNED*")) == []


def test_the_process_query_is_a_constant_handed_to_powershell_unchanged(tmp_path):
    """`_pid_table` runs one fixed PowerShell pipeline: argv is exactly
    `-NoProfile -Command <_PID_QUERY>`, and a query that exits non-zero is
    None (broken) rather than an empty table (nothing running)."""
    cfg = _cfg(tmp_path)
    record = tmp_path / "argv.json"
    exit_code = tmp_path / "exit-code"
    exit_code.write_text("0")
    _stand_in(
        cfg.powershell,
        "import json, sys\n"
        f"open({str(record)!r}, 'w').write(json.dumps(sys.argv[1:]))\n"
        "sys.stdout.write('123 133700000000000000\\r\\n456\\r\\nnot-a-pid 9\\r\\n')\n"
        f"sys.exit(int(open({str(exit_code)!r}).read()))\n",
    )

    # POSITIVE CONTROL: the query ran and its output was parsed.
    assert session._pid_table(cfg) == {123: "133700000000000000", 456: ""}
    assert json.loads(record.read_text()) == [
        "-NoProfile",
        "-Command",
        session._PID_QUERY,
    ]

    exit_code.write_text("1")
    assert session._pid_table(cfg) is None


def test_stop_kills_only_its_own_pid_with_a_fixed_taskkill_argv(tmp_path):
    """`stop` issues `taskkill /F /PID <n>` for a started pid whose creation
    stamp still matches, and nothing for the developer's own game or for a
    started pid that Windows has since recycled to another process."""
    cfg = _cfg(tmp_path)
    table = tmp_path / "table.txt"
    kills = tmp_path / "kills.jsonl"
    table.write_text("123 1000\n456 9999\n999 2000\n")
    _stand_in(cfg.powershell, f"print(open({str(table)!r}).read(), end='')\n")
    _stand_in(
        cfg.taskkill,
        "import json, sys\n"
        f"open({str(kills)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "pid = sys.argv[sys.argv.index('/PID') + 1]\n"
        f"rows = open({str(table)!r}).read().splitlines()\n"
        f"open({str(table)!r}, 'w').write("
        "''.join(r + '\\n' for r in rows if r.split()[0] != pid))\n",
    )
    ours = session.Session(
        cfg=cfg,
        mode="server_client",
        port=7810,
        player="n43n",
        world=cfg.world_win,
        started={123, 456},
        # 456 was recorded with another creation time: the number now
        # belongs to a different process and must not be killed.
        stamps={123: "1000", 456: "1111"},
    )

    gone = session.stop(cfg, ours, settle=5)

    # POSITIVE CONTROL: the session's own process was killed and verified gone.
    assert gone == [123]
    assert [json.loads(line) for line in kills.read_text().splitlines()] == [
        ["/F", "/PID", "123"]
    ]
    assert table.read_text() == "456 9999\n999 2000\n"
    assert ours.started == set()


def test_only_tmodloader_variables_are_echoed_into_the_config_refusal(tmp_path):
    """`check` quotes the literal text of every unsubstituted TMODLOADER_*
    variable, and that text reaches the MCP client. Another variable of the
    same environment holding a placeholder - a token, a cloud secret - is not
    named or quoted."""
    env = {
        "TMODLOADER_SAVE_DIR": "${TMODLOADER_SAVE_DIR}",
        "TMODLOADER_MOD_SOURCE": str(tmp_path / "src"),
        "GITHUB_TOKEN": "ghp_live${SUFFIX}",
        "AWS_SECRET_ACCESS_KEY": "${AWS_SECRET_ACCESS_KEY}",
    }

    cfg = config_mod.load(env)
    problems = config_mod.check(cfg)

    # POSITIVE CONTROL: the TMODLOADER placeholder is reported by name.
    assert cfg.unexpanded == (("TMODLOADER_SAVE_DIR", "${TMODLOADER_SAVE_DIR}"),)
    assert len(problems) == 1
    assert problems[0].startswith(
        "TMODLOADER_SAVE_DIR is still the text ${TMODLOADER_SAVE_DIR}. "
    )
    for leaked in ("GITHUB_TOKEN", "ghp_live", "AWS_SECRET_ACCESS_KEY", "SUFFIX"):
        assert leaked not in problems[0]


# ---- bugs, each reproduced -------------------------------------------------

LINK = "biomancy-shot-n43n-003f-002-full.png"
REAL = "biomancy-shot-n43n-003f-001-topleft.png"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
SIBLING = b'{"settings": "the user\'s own"}'


@_xfail(
    "captures.read serves a non-capture file through a capture-named symlink "
    "to a sibling in the save directory (containment checks only the parent)"
)
def test_read_refuses_a_capture_named_link_to_a_sibling_file(tmp_path):
    (tmp_path / REAL).write_bytes(PNG)
    (tmp_path / "config.json").write_bytes(SIBLING)
    (tmp_path / LINK).symlink_to(tmp_path / "config.json")

    # POSITIVE CONTROL: a real capture is served.
    assert captures.read(tmp_path, "Biomancy", REAL) == PNG

    try:
        served = captures.read(tmp_path, "Biomancy", LINK)
    except captures.CaptureError:
        return
    raise Reproduced(f"read_capture({LINK!r}) returned config.json: {served!r}")


@_xfail(
    "captures.prune unlinks the RESOLVED target of a capture-named symlink, so "
    "prune_captures deletes a non-capture sibling (config.json) and keeps the link"
)
def test_prune_never_deletes_a_non_capture_through_a_link(tmp_path):
    (tmp_path / REAL).write_bytes(PNG)

    # POSITIVE CONTROL: an ordinary prune removes the capture it names.
    assert captures.prune(tmp_path, "Biomancy", keep=0) == [REAL]
    assert not (tmp_path / REAL).exists()

    (tmp_path / "config.json").write_bytes(SIBLING)
    (tmp_path / LINK).symlink_to(tmp_path / "config.json")
    try:
        removed = captures.prune(tmp_path, "Biomancy", keep=0)
    except captures.CaptureError:
        removed = None
    if not (tmp_path / "config.json").is_file():
        raise Reproduced(
            f"prune reported {removed} removed and deleted config.json, "
            f"leaving the link behind: {(tmp_path / LINK).is_symlink()}"
        )
    assert (tmp_path / "config.json").read_bytes() == SIBLING


@_xfail(
    "api.index_path_for uses an empty or relative XDG_CACHE_HOME as-is, so the "
    "API index cache is written relative to the server's working directory"
)
@pytest.mark.parametrize("value", ["", "relative/cache"])
def test_the_api_cache_ignores_an_unusable_xdg_cache_home(tmp_path, monkeypatch, value):
    cfg = _cfg(tmp_path)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))

    # POSITIVE CONTROL: an absolute XDG_CACHE_HOME is honoured.
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert api.index_path_for(cfg) == (
        tmp_path / "xdg" / "tmodloader-mcp" / "api-absent.txt"
    )

    monkeypatch.setenv("XDG_CACHE_HOME", value)
    got = api.index_path_for(cfg)
    if got != home / ".cache" / "tmodloader-mcp" / "api-absent.txt":
        raise Reproduced(f"XDG_CACHE_HOME={value!r} put the cache at {got}")


@_xfail(
    "saves._read_record accepts a restore record whose from/undo are not "
    "strings, and restore then crashes with TypeError instead of SaveError"
)
@pytest.mark.parametrize(
    "record",
    [
        {"state": "restored", "from": None, "undo": None},
        {"state": "mixed", "from": "a", "undo": 7},
    ],
)
def test_a_malformed_restore_record_is_a_save_error(tmp_path, record):
    cfg = _cfg(tmp_path)
    world = cfg.save_dir / "Worlds" / "W.wld"
    world.write_bytes(b"world-v1")
    saves.take(cfg, "a", pids=_no_pids)

    # POSITIVE CONTROL: with the record restore wrote itself, restore works.
    assert saves.restore(cfg, "a", pids=_no_pids).files == ("Worlds/W.wld",)

    world.write_bytes(b"played-on")
    (saves.snapshot_root(cfg) / saves.RESTORE_STATE).write_text(json.dumps(record))
    try:
        saves.restore(cfg, "a", pids=_no_pids)
    except saves.SaveError:
        pass
    except TypeError as crash:
        raise Reproduced(f"{record} crashed restore: {crash}") from crash
    else:
        raise Reproduced(f"{record} was trusted and the restore went ahead")
    assert world.read_bytes() == b"played-on"


@_xfail(
    "saves.read trusts the manifest's label over its directory name, so "
    "listing() reports a label that is not the snapshot's directory"
)
@pytest.mark.parametrize("claimed", ["../../escape", "pre-test"])
def test_a_snapshot_is_known_by_its_directory_not_its_manifest(tmp_path, claimed):
    cfg = _cfg(tmp_path)
    (cfg.save_dir / "Worlds" / "W.wld").write_bytes(b"world-v1")
    saves.take(cfg, "pre-test", pids=_no_pids)

    # POSITIVE CONTROL: an untouched snapshot reads under its own name.
    assert saves.read(cfg, "pre-test").label == "pre-test"

    copied = saves.snapshot_root(cfg) / "copied"
    shutil.copytree(saves.snapshot_root(cfg) / "pre-test", copied)
    manifest = copied / saves.MANIFEST
    held = json.loads(manifest.read_text())
    manifest.write_text(json.dumps({**held, "label": claimed}))

    found = saves.read(cfg, "copied")
    labels = sorted(s.label for s in saves.listing(cfg))
    if found is not None and found.label != "copied":
        raise Reproduced(f"read('copied') is labelled {found.label!r}; listed {labels}")


@_xfail(
    "inventory.worlds stats every *.wld while sorting, so one dangling symlink "
    "(or a world deleted mid-listing) raises FileNotFoundError"
)
def test_a_dangling_world_link_does_not_break_the_world_list(tmp_path):
    worlds = tmp_path / "Worlds"
    worlds.mkdir()
    (worlds / "Keep.wld").write_bytes(b"world")

    # POSITIVE CONTROL: the real world is listed.
    assert inventory.worlds(tmp_path) == [inventory.World("Keep", None)]

    (worlds / "Gone.wld").symlink_to(tmp_path / "nowhere.wld")
    try:
        found = inventory.worlds(tmp_path)
    except FileNotFoundError as crash:
        raise Reproduced(f"inventory/launch crash: {crash}") from crash
    assert inventory.World("Keep", None) in found


@_xfail(
    "logs.archives stats every Old/*.zip while sorting, so one dangling "
    "symlink (or an archive pruned mid-listing) breaks logs(previous=True)"
)
def test_a_dangling_archive_link_does_not_hide_the_previous_run(tmp_path):
    import zipfile

    old = tmp_path / logs.LOG_DIR / logs.ARCHIVE_DIR
    old.mkdir(parents=True)
    with zipfile.ZipFile(old / "run.zip", "w") as archive:
        archive.writestr("client.log", "previous run\n")

    # POSITIVE CONTROL: the archived run is read.
    assert logs.read(tmp_path, "client.log", previous=True) == "previous run\n"

    (old / "gone.zip").symlink_to(tmp_path / "nowhere.zip")
    try:
        text = logs.read(tmp_path, "client.log", previous=True)
    except FileNotFoundError as crash:
        raise Reproduced(f"logs(previous=True) crash: {crash}") from crash
    assert text == "previous run\n"
