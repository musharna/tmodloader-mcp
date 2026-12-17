"""Documentation drift: what README.md, docs/ and the docstrings SAY, run as
tests against the code they describe.

Every test here reads a claim out of a published document or a docstring and
asks the real code whether it is still true. Where the document can be parsed
- a table, a fenced example, a list of names - the test parses it rather than
copying it, so a later edit to the document is checked too and the test cannot
quietly agree with a copy of its own belief.

Unit tests only. Nothing here starts the server, a game, or a subprocess: the
MCP registry is introspected in-process, and the one test about `main` stubs
the transport out before calling it.

Each test carries a positive control - a valid input that must still succeed,
or a deliberately wrong value the check must reject - so a parser that matched
nothing cannot pass as a clean document.

The strict-xfail tests are real drift: the document says one thing and the
code does another. Each reason names the document line and what a reader who
followed it would see.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tomllib
from pathlib import Path

import pytest

from tmodloader_mcp import api as api_mod
from tmodloader_mcp import captures as captures_mod
from tmodloader_mcp import commands as commands_mod
from tmodloader_mcp import config as config_mod
from tmodloader_mcp import diag as diag_mod
from tmodloader_mcp import heartbeat as heartbeat_mod
from tmodloader_mcp import saves as saves_mod
from tmodloader_mcp import server as server_mod
from tmodloader_mcp import session as session_mod
from tmodloader_mcp import triggers

REPO = Path(__file__).resolve().parent.parent
README = (REPO / "README.md").read_text(encoding="utf-8")
CONTRACT = (REPO / "docs" / "MOD_CONTRACT.md").read_text(encoding="utf-8")
RESPONDER = REPO / "responder"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def _section(text: str, heading: str) -> str:
    """The body of one markdown section, up to the next heading of any level."""
    start = text.index(heading)
    rest = text[start + len(heading) :]
    # Fence-aware: a `# comment` line inside a fenced example is not a heading.
    offset, fenced = 0, False
    for line in rest.splitlines(keepends=True):
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced and re.match(r"#{1,6} ", line):
            return rest[:offset]
        offset += len(line)
    return rest


def _fences(text: str) -> list[str]:
    """Every fenced code block's body, in order."""
    return re.findall(r"^```[a-z]*\n(.*?)^```", text, flags=re.MULTILINE | re.DOTALL)


def _first_column(table: str) -> list[str]:
    """The backticked names in the first column of a markdown table."""
    names = []
    for line in table.splitlines():
        if not line.startswith("|") or set(line) <= set("|- "):
            continue
        cell = line.split("|")[1]
        names.extend(re.findall(r"`([^`]+)`", cell))
    return names


def _registered_tools() -> dict:
    return {t.name: t for t in asyncio.run(server_mod.mcp.list_tools())}


def _normalised(text: str) -> str:
    return " ".join(text.split())


def _cs_expression(source: str, inside: str, keyword: str) -> str:
    """The C# expression containing `inside`, from the `keyword` before it to
    the end of its statement (a `;`, or the `)` closing an open call)."""
    at = source.index(inside)
    start = source.rindex(keyword, 0, at) + len(keyword)
    depth, i, in_string = 0, start, False
    while True:
        ch = source[i]
        if in_string:
            if ch == "\\":
                i += 1
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return source[start:i]
        elif ch == ";" and depth == 0:
            return source[start:i]
        i += 1


def _cs_evaluate(expression: str, env: dict[str, str]) -> str:
    """Evaluate a C# string concatenation of literals and named operands.

    Every non-literal operand must be in `env` under its exact source text, so
    a message that gains an operand fails here with a KeyError naming it
    rather than being reconstructed wrongly.
    """
    parts, depth, current, in_string, i = [], 0, "", False, 0
    while i < len(expression):
        ch = expression[i]
        if in_string:
            current += ch
            if ch == "\\":
                current += expression[i + 1]
                i += 1
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
            current += ch
        elif ch in "(":
            depth += 1
            current += ch
        elif ch == ")":
            depth -= 1
            current += ch
        elif ch == "+" and depth == 0:
            parts.append(current.strip())
            current = ""
        else:
            current += ch
        i += 1
    parts.append(current.strip())

    out = []
    for part in parts:
        if part.startswith('"'):
            out.append(part[1:-1].replace('\\"', '"').replace("\\\\", "\\"))
        else:
            out.append(env[part])
    return "".join(out)


@pytest.fixture
def fake_install(tmp_path, monkeypatch):
    """An environment `config.check` accepts, with no tModLoader in it.

    `check` only asks that a few paths exist; the Windows tools are empty files
    and the mod source's Windows name is given explicitly because a tmp path is
    not under /mnt/<drive>.
    """
    tml = tmp_path / "tml"
    tml.mkdir()
    (tml / "tModLoader.dll").write_bytes(b"")
    save = tmp_path / "save"
    (save / "Worlds").mkdir(parents=True)
    (save / "Players").mkdir()
    source = tmp_path / "ModSources" / "FakeMod"
    source.mkdir(parents=True)
    (source / "build.txt").write_text("displayName = Fake\n")
    tools = tmp_path / "win"
    tools.mkdir()
    for exe in ("tasklist.exe", "taskkill.exe", "powershell.exe"):
        (tools / exe).write_bytes(b"")

    for name in list(os.environ):
        if name.startswith("TMODLOADER_"):
            monkeypatch.delenv(name)
    env = {
        "TMODLOADER_DIR": str(tml),
        "TMODLOADER_SAVE_DIR": str(save),
        "TMODLOADER_MOD_SOURCE": str(source),
        "TMODLOADER_MOD_SOURCE_WIN": r"C:\ModSources\FakeMod",
        "TMODLOADER_TASKLIST": str(tools / "tasklist.exe"),
        "TMODLOADER_TASKKILL": str(tools / "taskkill.exe"),
        "TMODLOADER_POWERSHELL": str(tools / "powershell.exe"),
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(server_mod, "_session", None)
    monkeypatch.setattr(server_mod, "_last_world", None)
    return env


@pytest.fixture
def no_config(monkeypatch):
    for name in list(os.environ):
        if name.startswith("TMODLOADER_"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(server_mod, "_session", None)


# --------------------------------------------------------------------------- #
# README: the tool surface
# --------------------------------------------------------------------------- #


def test_the_readme_tool_tables_name_exactly_the_registered_tools():
    """README "The tool surface" lists every tool, under five headings."""
    surface = README[
        README.index("## The tool surface") : README.index("## What it cannot do")
    ]
    tables = re.findall(r"(\| Tool .*?)(?:\n\n|\Z)", surface, flags=re.DOTALL)
    documented = [name for table in tables for name in _first_column(table)]
    # "`launch` / `stop`" is one row naming two tools.
    registered = set(_registered_tools())

    assert len(tables) == 5, tables
    assert len(documented) == len(set(documented)), "a tool is listed twice"
    assert set(documented) == registered
    assert len(registered) == 24
    # Positive control: the comparison can see a missing row.
    assert set(documented) - {"heartbeat"} != registered


def test_the_readme_names_both_prompts_and_the_capture_resource():
    async def surface():
        prompts = await server_mod.mcp.list_prompts()
        templates = await server_mod.mcp.list_resource_templates()
        return {p.name for p in prompts}, {t.uri_template for t in templates}

    prompts, templates = asyncio.run(surface())
    para = _normalised(_section(README, "## The tool surface"))

    assert prompts == {"diagnose_silence", "start_a_session"}
    for name in prompts:
        assert f"`{name}`" in para
    assert "Two **prompts** ship with it" in para
    assert templates == {"capture://{name}"}
    assert "`capture://{name}` resources" in para
    # Positive control: a name that is not a prompt is not in the registry.
    assert "start_session" not in prompts


def test_the_server_instructions_name_only_real_tools():
    """INSTRUCTIONS' "Typical loop" is the first thing a client shows a model."""
    loop = re.search(r"Typical loop: (.*)\.", server_mod.INSTRUCTIONS).group(1)
    named = re.findall(r"`([a-z_]+)`", loop)
    registered = set(_registered_tools())

    assert named == ["build_mod", "launch", "trigger", "diag", "shot", "stop"]
    assert set(named) <= registered
    # Positive control: a non-tool word in backticks would be caught.
    assert "start" not in registered


def _documented_args(doc: str) -> list[str]:
    """The parameter names under a Google-style `Args:` heading."""
    match = re.search(r"^\s*Args:\n(.*?)(?:\n\s*\n|\Z)", doc, re.MULTILINE | re.DOTALL)
    if match is None:
        return []
    block = match.group(1)
    indent = min(
        len(line) - len(line.lstrip()) for line in block.splitlines() if line.strip()
    )
    return [
        m.group(1)
        for line in block.splitlines()
        if (m := re.match(rf"^ {{{indent}}}(\w+):", line))
    ]


def test_every_tool_docstring_documents_exactly_its_parameters():
    """A parameter added or removed without its `Args:` line is drift the model
    sees verbatim: the docstring IS the tool description."""
    tools = _registered_tools()
    mismatched = {}
    for name, tool in tools.items():
        params = set(tool.input_schema.get("properties", {}))
        documented = set(_documented_args(tool.description or ""))
        if params != documented:
            mismatched[name] = (sorted(params), sorted(documented))

    assert not mismatched, mismatched
    # Positive control: the parser reads a real Args block, and sees a gap.
    assert _documented_args(server_mod.launch.__doc__) == [
        "mode",
        "port",
        "player",
        "world",
        "timeout",
    ]
    assert set(_documented_args(server_mod.restart.__doc__)) != {"build"}


# --------------------------------------------------------------------------- #
# README: configuration
# --------------------------------------------------------------------------- #


def _variables_read_by_config() -> set[str]:
    source = Path(config_mod.__file__).read_text(encoding="utf-8")
    return set(re.findall(r'_setting\(src, "(TMODLOADER_[A-Z_]+)"', source)) | set(
        config_mod.REQUIRED
    )


def test_the_readme_configuration_covers_every_variable_config_reads():
    table = _section(README, "## Configuration")
    in_table = set(_first_column(table))
    requirements = _section(README, "## Requirements")
    named_there = set(re.findall(r"`(TMODLOADER_[A-Z_]+)`", requirements))
    read = _variables_read_by_config()

    assert in_table == {
        "TMODLOADER_SAVE_DIR",
        "TMODLOADER_MOD_SOURCE",
        "TMODLOADER_DIR",
        "TMODLOADER_WORLD_WIN",
        "TMODLOADER_MOD_SOURCE_WIN",
        "TMODLOADER_MOD_NAME",
    }
    assert named_there == {
        "TMODLOADER_TASKLIST",
        "TMODLOADER_TASKKILL",
        "TMODLOADER_POWERSHELL",
    }
    assert in_table | named_there == read
    # Positive control: the scan of config.py found the defaulted ones too.
    assert "TMODLOADER_POWERSHELL" in read and len(read) == 9


def test_the_two_required_variables_are_the_ones_marked_required():
    rows = [
        line
        for line in _section(README, "## Configuration").splitlines()
        if "**Required.**" in line
    ]
    marked = {re.search(r"`(TMODLOADER_[A-Z_]+)`", row).group(1) for row in rows}

    assert marked == set(config_mod.REQUIRED)
    # Every other variable keeps a default or is optional: load() succeeds
    # with only the two set, and reports nothing unset.
    cfg = config_mod.load(
        {"TMODLOADER_SAVE_DIR": "/s", "TMODLOADER_MOD_SOURCE": "/m/ModSources/Mod"}
    )
    assert cfg.unset == ()
    assert config_mod.load({}).unset == config_mod.REQUIRED


def test_both_unset_variables_are_reported_together():
    """README: "Both unset variables are reported together, so this costs one
    restart, not two." """
    problems = config_mod.check(config_mod.load({}))

    tail = " is not set, and has no default because every plausible value names somebody's own install"
    assert problems == [
        "TMODLOADER_SAVE_DIR" + tail,
        "TMODLOADER_MOD_SOURCE" + tail,
    ]
    # Positive control: with one of them set, only the other is reported.
    only = config_mod.check(config_mod.load({"TMODLOADER_SAVE_DIR": "/s"}))
    assert len(only) == 1 and only[0].startswith("TMODLOADER_MOD_SOURCE is not set")


def test_the_mcp_json_block_in_the_readme_is_the_shipped_file():
    block = next(
        b
        for b in _fences(_section(README, "## Using it from Claude Code"))
        if '"mcpServers"' in b
    )
    shipped = json.loads((REPO / ".mcp.json").read_text(encoding="utf-8"))

    assert json.loads(block) == shipped
    # Positive control: a different command would not compare equal.
    other = json.loads(block)
    other["mcpServers"]["tmodloader"]["command"] = "uvx"
    assert other != shipped


def test_a_literal_placeholder_from_mcp_json_is_reported_by_name(tmp_path):
    """README: "a value passed through as literal `${TMODLOADER_SAVE_DIR}` is
    treated as absent and reported by that name." Driven with the exact env
    block `.mcp.json` ships, as a client that substituted nothing passes it."""
    shipped = json.loads((REPO / ".mcp.json").read_text(encoding="utf-8"))
    env = shipped["mcpServers"]["tmodloader"]["env"]

    problems = config_mod.check(config_mod.load(env))

    assert len(problems) == 1
    assert problems[0].startswith(
        "TMODLOADER_MOD_SOURCE is still the text ${TMODLOADER_MOD_SOURCE}, "
        "TMODLOADER_SAVE_DIR is still the text ${TMODLOADER_SAVE_DIR}. "
    )
    # Positive control: the substituted values are not reported as placeholders.
    real = config_mod.load(
        {"TMODLOADER_SAVE_DIR": str(tmp_path), "TMODLOADER_MOD_SOURCE": "/m/X"}
    )
    assert real.unexpanded == () and real.unset == ()


def test_the_mod_name_is_derived_from_the_source_folder_and_lowercased():
    """README: `<modname>-diag-<token>.txt`, lowercased, derived from
    TMODLOADER_MOD_SOURCE; `<modname>-capture.trigger` and `-commands.txt`
    stay one shared name."""
    base = {"TMODLOADER_SAVE_DIR": "/s"}
    cfg = config_mod.load({**base, "TMODLOADER_MOD_SOURCE": "/m/ModSources/Biomancy"})
    tokened = triggers.artifacts_for(cfg.mod_name, "n43n")

    assert cfg.mod_name == "Biomancy"
    assert cfg.artifacts.diag == "biomancy-diag.txt"
    assert tokened.diag == "biomancy-diag-n43n-003f.txt"
    assert tokened.shot == "biomancy-shot-n43n-003f.png"
    assert tokened.trigger == "biomancy-capture.trigger"
    assert tokened.commands == "biomancy-commands.txt"
    # The override, for a checkout named otherwise.
    named = config_mod.load(
        {
            **base,
            "TMODLOADER_MOD_SOURCE": "/m/checkout",
            "TMODLOADER_MOD_NAME": "Biomancy",
        }
    )
    assert named.artifacts.diag == "biomancy-diag.txt"


def test_the_windows_mod_source_is_derived_only_on_a_drive_mount():
    """README: derived from TMODLOADER_MOD_SOURCE on a drive mount; outside
    `/mnt/<drive>` the server asks for TMODLOADER_MOD_SOURCE_WIN by name."""
    base = {"TMODLOADER_SAVE_DIR": "/s"}
    mounted = config_mod.load(
        {**base, "TMODLOADER_MOD_SOURCE": "/mnt/d/Games/ModSources/MyMod"}
    )
    outside = config_mod.load({**base, "TMODLOADER_MOD_SOURCE": "/srv/MyMod"})

    assert mounted.mod_source_win == "D:\\Games\\ModSources\\MyMod"
    assert outside.mod_source_win is None
    assert config_mod._windows_source_problems(outside) == [
        (
            "cannot tell what /srv/MyMod is called from Windows: it is not under "
            "/mnt/<drive>, so set TMODLOADER_MOD_SOURCE_WIN. tModLoader builds "
            "inside a Windows process and cannot resolve a WSL path."
        )
    ]
    assert config_mod._windows_source_problems(mounted) == []


def test_tmodloader_dir_defaults_to_steams_layout():
    cfg = config_mod.load({})

    assert str(cfg.tml_dir) == (
        "/mnt/c/Program Files (x86)/Steam/steamapps/common/tModLoader"
    )
    assert "defaults to Steam's layout" in _section(README, "## Configuration")
    # Positive control: the variable overrides it.
    assert str(config_mod.load({"TMODLOADER_DIR": "/x/tml"}).tml_dir) == "/x/tml"


@pytest.mark.xfail(
    strict=True,
    reason=(
        "README.md:389 says the server REFUSES TO START when "
        "TMODLOADER_MOD_SOURCE_WIN contradicts TMODLOADER_MOD_SOURCE; "
        "server.main() starts regardless and only each tool call refuses"
    ),
)
def test_contradicting_mod_source_paths_stop_the_server_starting(
    fake_install, monkeypatch, tmp_path
):
    mounted = Path("/mnt/c/Users/someone/ModSources/FakeMod")
    monkeypatch.setenv("TMODLOADER_MOD_SOURCE", str(mounted))
    monkeypatch.setenv("TMODLOADER_MOD_SOURCE_WIN", r"D:\Elsewhere\OtherMod")
    cfg = config_mod.load()

    # Positive control: the contradiction IS detected - every config-reading
    # tool refuses with it.
    assert any(
        p.startswith("TMODLOADER_MOD_SOURCE_WIN is D:\\Elsewhere\\OtherMod, but ")
        for p in config_mod.check(cfg)
    )
    with pytest.raises(RuntimeError, match="currently name two"):
        server_mod._cfg()

    started = []
    monkeypatch.setattr(server_mod.mcp, "run", lambda *a, **k: started.append(a))
    with pytest.raises(config_mod.ConfigError):
        server_mod.main()
    assert started == []


@pytest.mark.xfail(
    strict=True,
    reason=(
        "config.load docstring (config.py:212) says existence is checked IN "
        "load, at server start; load() returns a Config for a missing "
        "tModLoader directory and nothing reports it until check() runs on a "
        "tool call"
    ),
)
def test_load_checks_that_the_install_exists(tmp_path):
    env = {
        "TMODLOADER_DIR": str(tmp_path / "no-such-install"),
        "TMODLOADER_SAVE_DIR": str(tmp_path),
        "TMODLOADER_MOD_SOURCE": str(tmp_path),
    }
    # Positive control: check() does report it.
    problems = config_mod.check(config_mod.load(env))
    assert f"no tModLoader install at {tmp_path / 'no-such-install'}" in problems[0]

    with pytest.raises(config_mod.ConfigError):
        config_mod.load(env)


# --------------------------------------------------------------------------- #
# README: saves, prompts, metadata
# --------------------------------------------------------------------------- #


def test_the_save_verbs_refuse_a_world_other_than_the_one_launch_loaded(
    monkeypatch,
):
    """README: "If the last `launch` loaded a different world, both refuse
    until you pass `world`." """
    cfg = config_mod.load({})
    monkeypatch.setattr(server_mod, "_last_world", r"C:\W\Driven.wld")

    with pytest.raises(saves_mod.SaveError, match="Pass `world` to say which"):
        server_mod._save_world(cfg, None, r"C:\W\Configured.wld")

    # Positive controls: naming the world, or the default BEING that world in
    # another casing, goes through.
    assert server_mod._save_world(cfg, r"C:\W\Other.wld", None) == r"C:\W\Other.wld"
    assert server_mod._save_world(cfg, None, r"c:\w\DRIVEN.WLD") == r"c:\w\DRIVEN.WLD"


def test_both_prompts_render_the_failure_when_the_config_is_unusable(no_config):
    """README: both prompts "render the failure into the text when the
    configuration is unusable"."""
    start = server_mod.start_a_session()
    silence = server_mod.diagnose_silence()

    assert start.startswith(
        "This install cannot be read, so there is nothing to launch yet:\n\n"
        "RuntimeError: configuration is unusable:\n"
        "  - TMODLOADER_SAVE_DIR is not set"
    )
    assert "Nothing could be read: the configuration is unusable." in silence
    assert "TMODLOADER_MOD_SOURCE is not set" in silence


def test_start_a_session_lists_the_worlds_actually_here(fake_install):
    """Positive control for the prompt above: a usable install renders a real
    listing, not the failure text."""
    save = Path(fake_install["TMODLOADER_SAVE_DIR"])
    (save / "Worlds" / "Riverbend.wld").write_bytes(b"x")

    text = server_mod.start_a_session()

    assert text.startswith("Start a driven session on this machine.")
    # tmp is not under /mnt/<drive>, so there is no Windows path to give.
    assert "  - Riverbend: NO WINDOWS PATH" in text
    assert "THE ONLY MODE IS `server_client`" in text


def test_the_published_versions_agree():
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    registry = json.loads((REPO / "server.json").read_text(encoding="utf-8"))
    changelog = (REPO / "CHANGELOG.md").read_text(encoding="utf-8")
    released = re.findall(r"^## \[(\d+\.\d+\.\d+)\]", changelog, flags=re.MULTILINE)

    version = project["project"]["version"]
    assert registry["version"] == version
    assert [p["version"] for p in registry["packages"]] == [version]
    assert released[0] == version
    # The README's registry marker names the server.json entry.
    marker = re.search(r"<!-- mcp-name: (\S+) -->", README).group(1)
    assert marker == registry["name"] == "io.github.musharna/tmodloader-mcp"
    # Positive control: the changelog scan found more than one release.
    assert len(released) > 3 and released[1] != version


def test_the_python_versions_the_readme_advertises_are_the_classifiers():
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    classified = sorted(
        c.rsplit(" :: ", 1)[1]
        for c in project["project"]["classifiers"]
        if re.fullmatch(r"Programming Language :: Python :: 3\.\d+", c)
    )
    badge = re.search(r'alt="Python ([0-9. |]+)"', README).group(1)

    assert classified == ["3.12", "3.13"]
    assert [v.strip() for v in badge.split("|")] == classified
    assert project["project"]["requires-python"] == ">=3.12"
    assert "- Python 3.12+" in README


# --------------------------------------------------------------------------- #
# README: the verbs, and the answers quoted "verbatim"
# --------------------------------------------------------------------------- #


def _registered_verbs(path: Path) -> list[str]:
    source = path.read_text(encoding="utf-8")
    constants = dict(
        re.findall(
            r'public const string (\w+) = "([a-z]+)";',
            (RESPONDER / "DevMutationArgs.cs").read_text(encoding="utf-8"),
        )
    )
    verbs = []
    for literal, constant in re.findall(
        r'r\.Register\((?:"([a-z]+)"|DevMutationArgs\.(\w+)),', source
    ):
        verbs.append(literal or constants[constant])
    return verbs


def test_the_readme_verb_tables_match_what_the_responder_registers():
    section = _section(README, "## What the mod side answers")
    reads, writes = re.findall(
        r"(\| Verb .*?|\| Opt-in .*?)(?:\n\n)", section, re.DOTALL
    )
    base = [v for cell in _first_column(reads) for v in cell.split(" / ")]
    opt_ins = {}
    for line in writes.splitlines()[2:]:
        cells = line.split("|")
        opt_ins[cells[1].strip(" `")] = re.findall(r"`([a-z]+)`", cells[2])

    assert sorted(base) == sorted(_registered_verbs(RESPONDER / "DevResponder.cs"))
    assert opt_ins == {
        "DevMutations": _registered_verbs(RESPONDER / "DevMutations.cs"),
        "DevCommandBridge": _registered_verbs(RESPONDER / "DevCommandBridge.cs"),
        "DevChat": _registered_verbs(RESPONDER / "DevChat.cs"),
    }
    # Positive control: the scan found the real counts, not an empty match.
    assert len(base) == 7 and len(opt_ins["DevMutations"]) == 8


def test_the_readme_quotes_the_responders_answers_verbatim():
    """README: "Every line below is real ... quoted rather than paraphrased."

    Each message is rebuilt from the C# that writes it, with the request's own
    values substituted for its operands, and must appear in the README block
    word for word (whitespace aside: the README wraps them)."""
    args = (RESPONDER / "DevMutationArgs.cs").read_text(encoding="utf-8")
    mutations = (RESPONDER / "DevMutations.cs").read_text(encoding="utf-8")
    block = _normalised(
        next(b for b in _fences(_section(README, "## The answers, verbatim")))
    )
    time_names = re.search(r'TimeNames => "([^"]+)"', args).group(1)
    max_area = re.search(r"MaxArea = (\d+) \* (\d+);", args)

    expected = {
        "spawn:1,20": "OK: "
        + _cs_evaluate(
            _cs_expression(mutations, '"OK: spawned "', "report("),
            {
                "made": "20",
                "count": "20",
                "type": "1",
                "Main.spawnTileX": "2101",
                "Main.spawnTileY": "252",
            },
        ).removeprefix("OK: "),
        "time:dusk": "REFUSED: "
        + _cs_evaluate(
            _cs_expression(args, "changes something the SERVER", "return "),
            {"Normalise(verb)": "time"},
        ),
        "give:8,5": "REFUSED: "
        + _cs_evaluate(
            _cs_expression(args, "needs a local player", "return "),
            {"Normalise(verb)": "give"},
        ),
        "spawn:0,1": "REFUSED: "
        + _cs_evaluate(
            _cs_expression(args, '"0 is not a " + what', "problem = "),
            {"what": "NPC id"},
        ),
        "spawn:banana,5": "REFUSED: "
        + _cs_evaluate(
            _cs_expression(args, "is not a positive whole", "problem = "),
            {"parts[0].Trim()": "banana", "what": "NPC id"},
        ),
        "time:teatime": "REFUSED: "
        + _cs_evaluate(
            _cs_expression(args, '"\\" is not one of "', "return "),
            {"(argument ?? string.Empty).Trim()": "teatime", "names": time_names},
        ),
        "tiles:0,0,1000,1000": "REFUSED: "
        + _cs_evaluate(
            _cs_expression(args, "one query may scan", "problem = "),
            {
                "width": "1000",
                "height": "1000",
                "((long)width * height)": "1000000",
                "MaxArea": str(int(max_area.group(1)) * int(max_area.group(2))),
            },
        ),
    }

    missing = {k: v for k, v in expected.items() if v not in block}
    assert not missing, missing
    # The refusals reach the reader with this prefix, from these two lines.
    assert 'report("REFUSED: " + side);' in mutations
    # Positive control: a message one word off is NOT found in the block.
    assert expected["time:teatime"].replace("dusk", "dusky") not in block
    assert expected["tiles:0,0,1000,1000"].endswith(
        "past the limit of 16384 one query may scan"
    )


def test_the_shot_regions_the_docstring_lists_are_the_responders():
    names = re.search(
        r'Names => "([^"]+)"',
        (RESPONDER / "ShotRegion.cs").read_text(encoding="utf-8"),
    ).group(1)
    doc = re.search(r"region: ([a-z, ]+), or (\w+)\.", server_mod.shot.__doc__)
    documented = [*doc.group(1).split(", "), doc.group(2)]

    assert documented == [n.strip() for n in names.split(",")]
    assert documented == ["topleft", "topright", "bottomleft", "bottomright", "full"]


def test_the_read_capture_example_name_is_one_read_capture_accepts(tmp_path):
    """`read_capture`'s Args give `<mod>-shot-<token>-001-topleft.png`."""
    example = re.search(
        r"`(<mod>-shot-<token>-[^`]+)`", server_mod.read_capture.__doc__
    )
    name = (
        example.group(1)
        .replace("<mod>", "fakemod")
        .replace("<token>", triggers.player_token("n43n"))
    )
    (tmp_path / name).write_bytes(b"png")
    (tmp_path / "fakemod-shot-n43n-003f.png").write_bytes(b"drop")

    assert name == "fakemod-shot-n43n-003f-001-topleft.png"
    assert captures_mod.read(tmp_path, "FakeMod", name) == b"png"
    assert captures_mod.available(tmp_path, "FakeMod") == [name]
    # Positive control: the un-renamed drop box is not a capture.
    with pytest.raises(captures_mod.CaptureError):
        captures_mod.read(tmp_path, "FakeMod", "fakemod-shot-n43n-003f.png")


# --------------------------------------------------------------------------- #
# Docstrings: argument vocabularies and numbers
# --------------------------------------------------------------------------- #


def test_wait_until_lists_the_operators_session_accepts():
    doc = re.search(r"op: One of (.*?)\.\n", server_mod.wait_until.__doc__, re.DOTALL)
    documented = tuple(re.findall(r"`([^`]+)`", doc.group(1)))

    assert documented == session_mod.OPERATORS
    for op in documented:
        session_mod._check_comparison(op, None if op == "changed" else "1")
    # Positive control: an operator outside the list is refused, naming them.
    with pytest.raises(triggers.TriggerError, match=r"The operators are ==, !="):
        session_mod._check_comparison("=~", "1")


def test_api_search_kinds_are_the_index_kinds():
    doc = re.search(
        r"kind: Narrow to one of ([a-z, ]+)\.", server_mod.api_search.__doc__
    )

    assert tuple(doc.group(1).split(", ")) == api_mod.KINDS


def test_logs_lines_zero_returns_none_and_negative_is_refused():
    """`logs` Args: "Zero returns none; a negative count is refused rather than
    guessed at." And `contains` filters BEFORE the tail."""
    from tmodloader_mcp import logs as logs_mod

    text = "a match\nb\nc match\nd\n"
    assert logs_mod.tail(text, lines=0) == []
    assert logs_mod.tail(text, contains="MATCH", lines=1) == ["c match"]
    assert logs_mod.tail(text, lines=2) == ["c match", "d"]
    with pytest.raises(ValueError, match="lines=-1 is not a number"):
        logs_mod.tail(text, lines=-1)


def test_the_timeouts_the_docstrings_quote_are_the_defaults():
    """`heartbeat` quotes `no live heartbeat within 300s`; `trigger` quotes a
    60s age bound; `stop`'s settle defaults to KILL_SETTLE."""
    import inspect

    launch_timeout = inspect.signature(server_mod.launch).parameters["timeout"]
    stop_settle = inspect.signature(server_mod.stop).parameters["settle"]

    assert "`no live heartbeat within 300s`" in _normalised(
        server_mod.heartbeat.__doc__
    )
    assert launch_timeout.default == 300.0
    assert "the 60s age bound decided instead" in _normalised(
        server_mod.trigger.__doc__
    )
    assert session_mod.CAPTURE_LOCK_STALE == 60.0
    assert stop_settle.default == session_mod.KILL_SETTLE == 10.0


@pytest.mark.xfail(
    strict=True,
    reason=(
        "save_snapshots docstring (server.py:1264) promises each snapshot "
        "'with its age in seconds'; SnapshotOut carries only `taken` (epoch "
        "seconds) and no age, so a caller reading the description looks for a "
        "field that is never there"
    ),
)
def test_save_snapshots_reports_each_snapshots_age(fake_install):
    cfg = config_mod.load()
    world = cfg.save_dir / "Worlds" / "Fake.wld"
    world.write_bytes(b"w")
    for label, taken in (("older", 1000.0), ("newer", 2000.0)):
        saves_mod.take(cfg, label, pids=lambda _cfg: set(), world="Fake")
        manifest = saves_mod.snapshot_root(cfg) / label / saves_mod.MANIFEST
        held = json.loads(manifest.read_text(encoding="utf-8"))
        manifest.write_text(json.dumps({**held, "taken": taken}), encoding="utf-8")

    listed = server_mod.save_snapshots()
    schema = _registered_tools()["save_snapshots"].output_schema
    entry = schema["$defs"]["SnapshotOut"]["properties"]

    # Positive control: the "newest first" half of the sentence holds.
    assert [s["label"] for s in listed["snapshots"]] == ["newer", "older"]
    assert listed["snapshots"][0]["taken"] == 2000.0
    assert "with its age in seconds" in server_mod.save_snapshots.__doc__

    assert "age" in entry
    assert "age" in listed["snapshots"][0]


# --------------------------------------------------------------------------- #
# launch: the modes the docs promise
# --------------------------------------------------------------------------- #


def test_launch_refuses_both_documented_impossible_modes():
    """README "What it cannot do": singleplayer and a bare server both refuse
    and say why, rather than starting something else."""
    cfg = config_mod.load({})

    with pytest.raises(session_mod.SessionError) as single:
        session_mod.launch(cfg, "singleplayer")
    with pytest.raises(session_mod.SessionError) as alone:
        session_mod.launch(cfg, "server")

    assert str(single.value) == session_mod.NO_HEADLESS_SINGLEPLAYER
    assert "`-join -player -skipselect` lands at the main menu" in str(single.value)
    assert str(alone.value) == session_mod.NO_EMPTY_SERVER
    assert "silent for 90s" in str(alone.value)
    assert "within 30s" in str(alone.value)
    assert "silent for 90s alone, answering\nwithin 30s" in README


@pytest.mark.xfail(
    strict=True,
    reason=(
        "session.launch's unknown-mode refusal (session.py:2150) says "
        "\"expected 'server' or 'server_client'\", steering the caller to "
        "'server' - a mode the launch docstring and README say is refused"
    ),
)
def test_an_unknown_mode_is_refused_naming_only_the_mode_that_works():
    cfg = config_mod.load({})

    # Positive control: the advised mode really is refused.
    with pytest.raises(session_mod.SessionError, match="never becomes ready"):
        session_mod.launch(cfg, "server")
    with pytest.raises(session_mod.SessionError) as unknown:
        session_mod.launch(cfg, "client")

    assert "'server_client'" in str(unknown.value)
    assert "'server'" not in str(unknown.value)


# --------------------------------------------------------------------------- #
# docs/MOD_CONTRACT.md: names
# --------------------------------------------------------------------------- #


def test_the_side_suffix_rule_and_its_example():
    """ "the suffix goes before the extension, and a name with no extension
    gets it appended", with `biomancy-hooks.txt` / `-server.txt`."""
    example = _fences(_section(CONTRACT, "## Where the files live"))[0]
    pairs = dict(line.split("<-")[::-1] for line in example.splitlines() if line)
    cfg = config_mod.load({"TMODLOADER_MOD_NAME": "Biomancy"})

    assert {k.strip(): v.strip() for k, v in pairs.items()} == {
        "client": "biomancy-hooks.txt",
        "server": "biomancy-hooks-server.txt",
    }
    assert cfg.artifact(cfg.artifacts.heartbeat, server=False).name == (
        "biomancy-hooks.txt"
    )
    assert cfg.artifact(cfg.artifacts.heartbeat, server=True).name == (
        "biomancy-hooks-server.txt"
    )
    assert cfg.artifact("noext", server=True).name == "noext-server"
    assert cfg.artifact(cfg.artifacts.trigger, server=True).name == (
        "biomancy-capture-server.trigger"
    )


def test_the_player_token_table_and_grammar():
    section = _section(CONTRACT, "### The player token")
    grammar = _fences(section)[0].strip()
    rows = re.findall(r"^\| `([^`]+)` +\| `([^`]+)` +\|$", section, flags=re.MULTILINE)
    case_pair = re.search(
        r"`n43n` and `N43N`.*?`(n43n-\w{4})` against `(n43n-\w{4})`", section, re.DOTALL
    )

    assert grammar == triggers.PLAYER_TOKEN_GRAMMAR
    assert rows == [
        ("n43n", "n43n-003f"),
        ("Big Bird", "big-bird-44a3"),
        ("BigBird", "bigbird-ca4c"),
    ]
    for name, token in rows:
        assert triggers.player_token(name) == token
        assert re.fullmatch(grammar, token)
    assert triggers.player_token("n43n") == case_pair.group(1)
    assert triggers.player_token("N43N") == case_pair.group(2)
    # "A name that slugs to nothing - pure punctuation - becomes player-<digest>"
    assert re.fullmatch(r"player-[0-9a-f]{4}", triggers.player_token("!!!"))
    # Positive control: the bare digest the doc warns about fails the grammar.
    assert not re.fullmatch(grammar, triggers.player_token("!!!")[len("player-") :])


def test_the_artifact_set_is_eight_names_six_agreed_with_the_mod():
    """`Artifacts`: "The eight filenames a session works with: six agreed with
    the mod, two agreed only with another session." """
    names = triggers.artifacts_for("biomancy").all
    harness_only = {
        triggers.artifacts_for("biomancy").capture_lock,
        triggers.artifacts_for("biomancy").capture_stamp,
    }
    table = _section(CONTRACT, "## The filenames")
    documented = {
        n.replace("<mod>", "biomancy")
        for n in re.findall(r"^\| `(<mod>-[^`<]+)`", table, flags=re.MULTILINE)
    }

    assert len(names) == 8 and len(set(names)) == 8
    assert harness_only == {"biomancy-capture.lock", "biomancy-capture.stamp"}
    # The untokened rows of the contract's table are the six minus those.
    assert documented == {
        "biomancy-commands.txt",
        "biomancy-hooks.txt",
        "biomancy-capture.trigger",
    }
    assert documented < set(names) - harness_only


def test_the_server_address_names_targets_and_answers_alike():
    """`diag@port7810`, and answers `<mod>-diag-port<N>-server.txt`."""
    cfg = config_mod.load({"TMODLOADER_MOD_NAME": "Biomancy"})
    served = triggers.artifacts_for_server("Biomancy", 7810)

    assert triggers.parse("diag@port7810") == triggers.Request("diag", "port7810")
    assert cfg.artifact(served.diag, server=True).name == (
        "biomancy-diag-port7810-server.txt"
    )
    assert "`biomancy-diag-port7810-server.txt`" in triggers.server_address.__doc__
    # "Only the answers take the address."
    assert served.trigger == cfg.artifacts.trigger
    assert served.commands == cfg.artifacts.commands
    assert served.capture_lock == cfg.artifacts.capture_lock
    # Positive control: no port, no address - the old untargeted shape.
    assert triggers.artifacts_for_server("Biomancy").diag == "biomancy-diag.txt"


def test_of_four_server_heartbeat_spellings_only_the_documented_one_reads_as_a_client(
    tmp_path,
):
    """`server_address` docstring: "only `<mod>-hooks-server-7810.txt` is read
    back as a client" - measured over the four spellings it could have had."""
    spellings = [
        "biomancy-hooks-port7810-server.txt",
        "biomancy-hooks-7810-server.txt",
        "biomancy-hooks-server-port7810.txt",
        "biomancy-hooks-server-7810.txt",
    ]
    for name in spellings:
        (tmp_path / name).write_text("dedServ: True\n")

    clients = [p.name for p in heartbeat_mod.client_files(tmp_path, "biomancy")]

    assert clients == ["biomancy-hooks-server-7810.txt"]
    # Positive control: real client heartbeats, both forms, are found.
    (tmp_path / "biomancy-hooks.txt").write_text("dedServ: False\n")
    (tmp_path / "biomancy-hooks-n43n-003f.txt").write_text("dedServ: False\n")
    (tmp_path / "biomancy-hooks-server.txt").write_text("dedServ: True\n")
    found = heartbeat_mod.client_files(tmp_path, "biomancy")
    assert [p.name for p in found] == [
        "biomancy-hooks-n43n-003f.txt",
        "biomancy-hooks-server-7810.txt",
        "biomancy-hooks.txt",
    ]
    assert [heartbeat_mod.player_of(p.name, "biomancy") for p in found] == [
        "n43n-003f",
        "server-7810",
        None,
    ]


# --------------------------------------------------------------------------- #
# docs/MOD_CONTRACT.md: every fenced example, parsed by the real parser
# --------------------------------------------------------------------------- #


def test_the_commands_txt_example_parses_as_described():
    section = _section(CONTRACT, "## `<mod>-commands.txt` — what you serve")
    example = _fences(section)[0]

    published = commands_mod.parse_published(example)

    assert published.names == ("shot", "diag")
    assert published.taking_an_argument == ("shot",)
    assert published.get("diag").summary == (
        "Write this side's state dump, from a live session."
    )
    assert published.tagged_replies is False
    # "`# replies: tagged`, exactly that spelling"
    assert commands_mod.parse_published(example + "# replies: tagged\n").tagged_replies
    assert not commands_mod.parse_published(
        example + "# Replies: tagged\n"
    ).tagged_replies
    assert "`# replies: tagged`, exactly" in _normalised(section)
    assert commands_mod.TAGGED_REPLIES == "# replies: tagged"


def test_the_heartbeat_example_reads_as_a_live_armed_client(tmp_path):
    section = _section(CONTRACT, "## The heartbeat")
    example = _fences(section)[0]
    path = tmp_path / "biomancy-hooks.txt"
    path.write_text(example, encoding="utf-8")

    hb = heartbeat_mod.read(path, now=path.stat().st_mtime + 44.0)
    stale = heartbeat_mod.read(path, now=path.stat().st_mtime + 46.0)

    assert re.search(r"within \*\*(\d+)\nseconds\*\*", section).group(1) == "45"
    assert triggers.HEARTBEAT_MAX_AGE == 45.0
    assert hb.side == "client" and hb.live and hb.world_ready and hb.armed
    assert hb.fields["polls"] == 194 and hb.fields["gameMenu"] is False
    assert heartbeat_mod.diagnose(hb) == (
        "live, world loaded, bridge armed — this side can answer."
    )
    assert triggers.world_is_ready(example)
    # Positive control: one second past the documented window is stale.
    assert not stale.live
    assert heartbeat_mod.diagnose(stale).startswith("heartbeat is stale (46s old)")


def test_the_trigger_payload_examples_parse_as_labelled():
    section = _section(CONTRACT, "## `<mod>-capture.trigger` — the request")
    forms, tagged = _fences(section)[:2]
    parsed = {
        line.split()[0]: triggers.parse(line.split()[0])
        for line in forms.splitlines()
        if line.strip()
    }

    assert parsed == {
        "shot": triggers.Request("shot"),
        "shot:topleft": triggers.Request("shot", argument="topleft"),
        "shot@n43n": triggers.Request("shot", target="n43n"),
        "shot:topleft@n43n": triggers.Request("shot", "n43n", "topleft"),
    }
    assert triggers.parse(tagged.strip()) == triggers.Request(
        "shot", "n43n", "topleft", "r-3fa2b4c1d9e0"
    )


def test_the_parse_docstring_rules_hold_one_by_one():
    """`triggers.parse` lists its rules in order; each is checked here."""
    parse, Request = triggers.parse, triggers.Request

    assert parse("  diag  ") == Request("diag")  # the whole string is trimmed
    assert parse("") == Request("capture")  # an empty one is `capture`
    assert parse("say:a@b@c") == Request("say", "b@c", "a")  # FIRST `@`
    assert parse("say:a:b@N43N") == Request("say", "N43N", "a:b")  # FIRST `:`
    assert parse("DIAG @ N43N ") == Request("diag", "N43N")  # trims, lowercases
    assert parse("diag@") is None  # empty half -> malformed
    assert parse("@n43n") is None
    assert parse("shot:@n43n") is None
    # The grammar is narrow: a `#beef` tail stays payload.
    assert parse("say:#beef") == Request("say", argument="#beef")
    assert parse("say:hi#r-beef") == Request("say", argument="hi", request_id="r-beef")


def test_the_compose_docstring_cases_are_refused_or_survive_as_it_says():
    published = commands_mod.parse_published(
        "shot\targ\tregion\nsay\targ\ttext\ndiag\tnoarg\tdump\n"
    )

    # "`shot:top@left` is heard as a `shot` addressed to `left`"
    with pytest.raises(triggers.TriggerError, match="would not be read back"):
        triggers.compose("shot", argument="top@left", commands=published)
    # "a leading space ... still changes what the game does"
    with pytest.raises(triggers.TriggerError, match="would not be read back"):
        triggers.compose("say", argument=" hi", commands=published)
    with pytest.raises(triggers.TriggerError, match="takes no argument"):
        triggers.compose("diag", argument="x", commands=published)
    # Positive controls: `:` survives, and a target goes last.
    assert triggers.compose("say", argument="a:b", commands=published) == "say:a:b"
    assert (
        triggers.compose("SHOT", "n43n", "topleft", commands=published)
        == "shot:topleft@n43n"
    )


def test_the_reply_examples_are_read_as_the_contract_says():
    section = _section(CONTRACT, "## The reply")
    lines = [line for line in _fences(section)[0].splitlines() if line]
    replies = [triggers.Reply("shot", line) for line in lines]

    assert [(r.ok, r.refused) for r in replies] == [
        (True, False),
        (False, False),
        (False, True),
    ]
    assert lines[0].startswith("SHOT: ") and lines[2].startswith("REFUSED ")


def test_the_state_dump_example_parses_as_described():
    section = _section(CONTRACT, "## The state dump")
    example = _fences(section)[0]

    fields = diag_mod.parse(example)

    assert fields == {
        "version": "0.8.1",
        "side": "client netmode=1",
        "npcs": "active=2 mutated=1",
        "creep-tiles": 47,
        "strains": None,
    }
    assert diag_mod.side_of(fields) == "client"
    assert diag_mod.sections(example) == {
        "npcs": [
            "idx=0 type=37 name=Old Man life=250/250 at=770,231",
            "idx=1 type=22 name=Guide life=250/250 at=2171,253",
        ]
    }
    # "A key may repeat its meaning in a composite value ... it stays a string"
    assert diag_mod.parse("creep-residue: 0=35 2=12") == {"creep-residue": "0=35 2=12"}
    assert diag_mod.parse("x: NONE\ny: 0") == {"x": None, "y": 0}


@pytest.mark.xfail(
    strict=True,
    reason=(
        "MOD_CONTRACT.md:400 says `N/A (...)` means nothing-to-report and "
        "becomes null; diag._ABSENT accepts only two exact N/A texts, so a "
        "mod writing e.g. `N/A (not loaded)` gets that string back as data"
    ),
)
def test_any_n_a_spelling_the_contract_allows_becomes_null():
    # Positive control: the two spellings the parser knows do become null.
    assert diag_mod.parse("a: N/A (never sent to clients)") == {"a": None}
    assert diag_mod.parse("a: N/A (no local player)") == {"a": None}

    assert diag_mod.parse("a: N/A (not loaded)") == {"a": None}


@pytest.mark.xfail(
    strict=True,
    reason=(
        "MOD_CONTRACT.md:398 says a plain integer arrives as an integer "
        "'whatever you called the field'; diag._TEXT_FIELDS keeps seven names "
        "(player, directive, version, ...) as strings, so a counter a mod "
        "names `directive` arrives as '5'"
    ),
)
def test_a_plain_integer_is_a_count_whatever_the_field_is_called():
    # Positive control: an arbitrary new name IS typed by shape.
    assert diag_mod.parse("brand-new-counter: 5") == {"brand-new-counter": 5}

    assert diag_mod.parse("directive: 5") == {"directive": 5}


# --------------------------------------------------------------------------- #
# docs/MOD_CONTRACT.md: the capture lock and stamp
# --------------------------------------------------------------------------- #


def test_the_lock_constants_are_the_numbers_the_contract_quotes():
    text = _normalised(CONTRACT)

    stale = re.search(r"`CAPTURE_LOCK_STALE` \((\d+)s", text).group(1)
    ceiling = re.search(r"`CAPTURE_LOCK_MAX` \((\d+) minutes\)", text).group(1)
    grace = re.search(r"`CAPTURE_LOCK_GRACE`, ~(\d+)s", text).group(1)

    assert float(stale) == session_mod.CAPTURE_LOCK_STALE
    assert float(ceiling) * 60 == session_mod.CAPTURE_LOCK_MAX
    assert float(grace) == session_mod.CAPTURE_LOCK_GRACE
    assert "capped at one second, `STAMP_WAIT_MAX`" in text
    assert session_mod.STAMP_WAIT_MAX == 1.0


def test_the_lock_file_example_is_read_as_a_deadline(tmp_path):
    section = _section(CONTRACT, "### The server's address")
    example = next(b for b in _fences(section) if b.strip().startswith("17244"))
    lock = tmp_path / "biomancy-capture.lock"

    lock.write_text(example, encoding="utf-8")
    assert session_mod._lock_deadline(lock) == 1755230489.271833
    # "two lines - the holder's pid, then the wall-clock moment"
    written = session_mod._lock_payload(1755230489.271833).split("\n")
    assert written == [str(os.getpid()), "1755230489.271833"]
    # "never accepts nan or inf", and "a bare pid" falls back to age.
    for unreadable in ("17244\nnan", "17244\ninf", "17244", "", "17244\nsoon"):
        lock.write_text(unreadable, encoding="utf-8")
        assert session_mod._lock_deadline(lock) is None, unreadable


def test_the_stamp_wait_is_capped_at_one_second(tmp_path):
    stamp = tmp_path / "biomancy-capture.stamp"
    stamp.write_text("1000.25", encoding="utf-8")

    assert session_mod._stamp_wait(stamp, now=1000.5) == 0.5
    assert session_mod._stamp_wait(stamp, now=1001.0) == 0.0
    # A stamp from a clock that ran ahead costs at most one second.
    stamp.write_text("5000.0", encoding="utf-8")
    assert session_mod._stamp_wait(stamp, now=1000.0) == 1.0


def test_what_the_harness_clears_before_a_launch(tmp_path):
    """ "Before every launch it deletes the five unsuffixed game-written names,
    both sides, and ... that launch's own per-player names. A DIFFERENT
    player's leftover files are deliberately left alone." The trigger, lock and
    stamp are not cleared; a trigger addressed to somebody else stays."""
    cfg = config_mod.Config(
        tml_dir=tmp_path,
        save_dir=tmp_path,
        mod_source=tmp_path / "Biomancy",
        mod_source_win=None,
        mod_name="Biomancy",
        world_win=None,
        taskkill=tmp_path,
        tasklist=tmp_path,
        powershell=tmp_path,
    )
    plain = cfg.artifacts
    mine = triggers.artifacts_for("Biomancy", "n43n")
    theirs = triggers.artifacts_for("Biomancy", "tst2")
    server = triggers.artifacts_for_server("Biomancy", 7810)
    game_written = [
        plain.result,
        plain.diag,
        plain.heartbeat,
        plain.shot,
        plain.commands,
    ]

    for names, side in (
        (plain, False),
        (plain, True),
        (mine, False),
        (theirs, False),
        (server, True),
    ):
        for name in names.all:
            cfg.artifact(name, server=side).write_text("x")
    cfg.artifact(plain.trigger, server=False).write_text("diag@tst2")
    cfg.artifact(plain.capture_lock, server=False).write_text(
        session_mod._lock_payload(9_999_999_999.0)
    )

    session_mod._clear_stale_artifacts(cfg, player="n43n", port=7810)
    left = {p.name for p in tmp_path.iterdir()}

    assert (
        re.search(r"deletes the (\w+) unsuffixed game-written names", CONTRACT)[1]
        == "five"
    )
    assert len(game_written) == 5
    for name in game_written:
        assert cfg.artifact(name, server=False).name not in left
        assert cfg.artifact(name, server=True).name not in left
    for names, side in ((mine, False), (server, True)):
        for name in (names.result, names.diag, names.heartbeat, names.shot):
            assert cfg.artifact(name, server=side).name not in left
    # Left alone: another player's answers, and the three shared names.
    for name in (theirs.result, theirs.diag, theirs.heartbeat, theirs.shot):
        assert name in left
    assert {
        "biomancy-capture.trigger",
        "biomancy-capture.lock",
        "biomancy-capture.stamp",
    } <= left
    # The server-side trigger held an unaddressed "x": no one can claim it,
    # so it is this session's to release (contract: "one no parser can read"
    # / "carrying no address at all").
    assert "biomancy-capture-server.trigger" not in left


# --------------------------------------------------------------------------- #
# responder/ and template/ READMEs: the file counts
# --------------------------------------------------------------------------- #


def _responder_sources() -> set[str]:
    return {p.name for p in RESPONDER.glob("*.cs")}


def _compiled_by_the_test_project() -> set[str]:
    project = (RESPONDER / "tests" / "Responder.Tests.csproj").read_text("utf-8")
    return set(re.findall(r'<Compile Include="\.\./(\w+\.cs)" />', project))


@pytest.mark.xfail(
    strict=True,
    reason=(
        "responder/README.md:217-221 says THREE files are excluded from "
        "responder/tests (FrameShot, DevResponder, DevMutations) and the "
        "template compiles 'all eleven'; there are 13 files and DevChat.cs and "
        "DevCommandBridge.cs are also excluded, so 5 go uncompiled in CI"
    ),
)
def test_the_responder_readme_counts_the_files_ci_compiles():
    text = _normalised((RESPONDER / "README.md").read_text(encoding="utf-8"))
    excluded_doc = re.search(
        r"Three files are excluded from that project: `(\w+\.cs)`, `(\w+\.cs)` "
        r"and `(\w+\.cs)`",
        text,
    ).groups()
    excluded = _responder_sources() - _compiled_by_the_test_project()

    # Positive control: the three it names are indeed excluded.
    assert set(excluded_doc) <= excluded
    assert "compiles all eleven files" in text

    assert len(_responder_sources()) == 11
    assert excluded == set(excluded_doc)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "template/README.md:59-62 says responder/tests compiles 'eight of the "
        "eleven files' and 'the other three' need Terraria; it compiles 8 of "
        "13 and leaves 5 out"
    ),
)
def test_the_template_readme_counts_the_files_ci_compiles():
    text = _normalised((REPO / "template" / "README.md").read_text("utf-8"))
    compiled = _compiled_by_the_test_project()

    # Positive control: "eight" is right.
    assert "compiles eight of the eleven files" in text
    assert len(compiled) == 8 and compiled <= _responder_sources()

    assert len(_responder_sources()) == 11
