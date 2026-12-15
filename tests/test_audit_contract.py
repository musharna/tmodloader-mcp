"""The public contract, audited: what each tool says it takes and returns
against what it actually accepts and hands back.

Every call here goes through `mcp.call_tool` IN PROCESS - the SDK's own
argument validation, dispatch and output conversion - rather than calling the
Python function directly. Calling the function skips exactly the layer a
contract lives in: the generated input schema, the structured-output schema,
and the ToolError/UnexpectedToolError split that decides whether a refusal's
text reaches the caller at all. No server process and no game is started.

Tests marked `xfail(strict=True)` reproduce a real defect: each fails on the
current code for the reason in its marker, and its positive control (the
legitimate path) runs first in the same test and passes.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import os
import re
import types
import typing
import zipfile
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

from tmodloader_mcp import api as api_mod
from tmodloader_mcp import config as config_mod
from tmodloader_mcp import diag as diag_mod
from tmodloader_mcp import server as server_mod
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.session import Session
from tmodloader_mcp.triggers import (
    TriggerError,
    artifacts_for_server,
    parse,
    server_address,
)

MOD = "Biomancy"
PREFIX = "biomancy"
PORT = 7810

#: A heartbeat a live, world-loaded, armed dedicated server writes, in the
#: shapes the mod writes (`bool.ToString()` booleans) - see MOD_CONTRACT.md.
LIVE_SERVER_HEARTBEAT = (
    "gameMenu: False\ndedServ: True\nworld-ready: True\narmed: True\npolls: 7\n"
)

#: A minimal whole PNG: signature, IHDR, IEND.
PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00"
    b"\x90wS\xde"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _call(name: str, args: dict):
    """One tool call through the SDK dispatcher, in this process."""
    return asyncio.run(server_mod.mcp.call_tool(name, args))


def _out(name: str, args: dict) -> dict:
    result = _call(name, args)
    assert not result.is_error, result.content
    assert result.structured_content is not None, f"{name} returned no structure"
    return result.structured_content


@pytest.fixture
def cfg(tmp_path, monkeypatch) -> config_mod.Config:
    """A hand-built config over an empty install, wired in as the server's."""
    save = tmp_path / "tModLoader"
    save.mkdir()
    built = config_mod.Config(
        tml_dir=tmp_path / "game",
        save_dir=save,
        mod_source=tmp_path / "src",
        mod_source_win=r"C:\src",
        mod_name=MOD,
        world_win=r"C:\Worlds\Main.wld",
        taskkill=Path("/taskkill"),
        tasklist=Path("/tasklist"),
        powershell=Path("/powershell"),
    )
    monkeypatch.setattr(server_mod, "_cfg", lambda: built)
    monkeypatch.setattr(server_mod, "_session", None)
    monkeypatch.setattr(server_mod, "_last_world", None)
    return built


# ---- the advertised signature ----------------------------------------------


def _json_type(annotation) -> dict:
    """The JSON-schema fragment a parameter annotation should generate."""
    simple = {str: "string", int: "integer", float: "number", bool: "boolean"}
    if annotation in simple:
        return {"type": simple[annotation]}
    args = typing.get_args(annotation)
    if isinstance(annotation, types.UnionType) and type(None) in args:
        (inner,) = [a for a in args if a is not type(None)]
        return {"anyOf": [{"type": simple[inner]}, {"type": "null"}]}
    raise AssertionError(f"no expected schema for {annotation!r}")


def test_every_tool_advertises_exactly_its_python_signature():
    """The schema a client is handed IS the signature: same names, the same
    required set, the same defaults, the same types.

    `_serialized` and `_surfaces_refusals` sit between the SDK and the function,
    and `wraps` is all that carries the signature across. A wrapper that lost it
    would advertise `*args, **kwargs` - or nothing - and every argument a model
    sent would be rejected or dropped.
    """
    tools = asyncio.run(server_mod.mcp.list_tools())
    assert len(tools) == 24, sorted(t.name for t in tools)

    for tool in tools:
        params = inspect.signature(getattr(server_mod, tool.name)).parameters
        schema = tool.input_schema
        props = schema["properties"]

        assert list(props) == list(params), tool.name
        assert set(schema.get("required", [])) == {
            n for n, p in params.items() if p.default is inspect.Parameter.empty
        }, tool.name
        for name, param in params.items():
            fragment = {k: v for k, v in props[name].items() if k in ("type", "anyOf")}
            assert fragment == _json_type(param.annotation), (tool.name, name)
            if param.default is not inspect.Parameter.empty:
                assert props[name]["default"] == param.default, (tool.name, name)

    # The two arguments documented as REQUIRED AND DELIBERATELY WITHOUT A
    # DEFAULT are required on the wire, not only in Python.
    by_name = {t.name: t for t in tools}
    assert by_name["shot"].input_schema.get("required") == ["region"]
    assert by_name["prune_captures"].input_schema.get("required") == ["keep"]


def test_every_documented_argument_is_a_real_parameter_and_vice_versa():
    """The `Args:` block is the only documentation a model reads, so a stale
    entry names an argument the schema will reject, and a missing one is an
    argument nobody knows to send."""
    for tool in asyncio.run(server_mod.mcp.list_tools()):
        fn = getattr(server_mod, tool.name)
        doc = inspect.getdoc(fn) or ""
        block = re.search(r"^Args:\n((?:    .*\n?|\n)*)", doc, re.MULTILINE)
        documented = (
            re.findall(r"^    (\w+):", block.group(1), re.MULTILINE) if block else []
        )
        assert documented == list(inspect.signature(fn).parameters), tool.name
        # And what the model actually receives is that same docstring.
        if documented:
            assert "Args:" in tool.description, tool.name


def test_every_structured_tool_requires_every_key_it_declares():
    """`StatusOut`'s rule, for every output: absence is a null, never a missing
    key. A key the schema does not require is a key a client may not get - the
    PEP 563 regression this file's header describes made every optional key
    exactly that, and only a protocol round trip noticed."""
    hints = {
        t.name: typing.get_type_hints(getattr(server_mod, t.name))["return"]
        for t in asyncio.run(server_mod.mcp.list_tools())
    }
    checked = 0
    for tool in asyncio.run(server_mod.mcp.list_tools()):
        returned = hints[tool.name]
        if not typing.is_typeddict(returned):
            continue
        checked += 1
        assert tool.output_schema is not None, tool.name
        assert set(tool.output_schema["required"]) == set(returned.__annotations__), (
            tool.name
        )
    assert checked == 20

    # POSITIVE CONTROL: the shape survives the dispatcher's own validation.
    idle = _out("status", {})
    assert idle == {
        "running": False,
        "mode": None,
        "port": None,
        "player": None,
        "world": None,
        "joined": None,
        "started_pids": None,
    }


# ---- arguments: refused with the reason, or accepted -------------------------


@pytest.mark.parametrize(
    ("tool", "bad", "says", "good"),
    [
        (
            "api_search",
            {"query": "rain", "kind": "event"},
            "'event' is not one of type, field, property, method",
            {"query": "rain", "kind": "field"},
        ),
        (
            "api_search",
            {"query": "   "},
            "search needs something to look for",
            {"query": "rain"},
        ),
        (
            "logs",
            {"name": "client.log", "lines": -1},
            "lines=-1 is not a number of lines to return",
            {"name": "client.log", "lines": 1},
        ),
        (
            "logs",
            {"name": "../client.log"},
            "'../client.log' is not a log filename",
            {"name": "client.log"},
        ),
        (
            "log_since",
            {"name": "client.log", "offset": -1},
            "offset=-1 is not a position in a file",
            {"name": "client.log", "offset": 0},
        ),
        (
            "log_watch",
            {"name": "client.log", "contains": ""},
            "watch_for needs `contains`",
            {"name": "client.log", "contains": "second", "timeout": 0},
        ),
        (
            "prune_captures",
            {"keep": -1},
            "keep must be 0 or more, not -1",
            {"keep": 5},
        ),
        (
            "save_snapshot",
            {"label": "../escape"},
            "'../escape' is not a usable label",
            {"label": "fine"},
        ),
    ],
)
def test_a_refusal_reaches_the_caller_as_its_own_text(
    cfg, monkeypatch, tool, bad, says, good
):
    """Since mcp 2.1 anything that is not a ToolError reaches the caller as
    `Error executing tool <name>` with the reason left in the server log. Each
    of these is a documented refusal; the caller has to READ it."""
    logs_dir = cfg.tml_dir / "tModLoader-Logs"
    logs_dir.mkdir(parents=True)
    (logs_dir / "client.log").write_text("first\nsecond\n")
    index = cfg.save_dir.parent / "api.txt"
    index.write_text("Terraria.Main.raining\tfield\tbool\n")
    monkeypatch.setattr(api_mod, "ensure_index", lambda _cfg: index)
    (cfg.save_dir / "Worlds").mkdir()
    (cfg.save_dir / "Worlds" / "Main.wld").write_bytes(b"w")
    monkeypatch.setattr(session_mod, "_tml_pids", lambda _cfg: set())

    with pytest.raises(ToolError) as refused:
        _call(tool, bad)
    assert not isinstance(refused.value, UnexpectedToolError)
    assert says in str(refused.value)

    # POSITIVE CONTROL: the same tool, a legitimate argument, an answer.
    assert _out(tool, good)


def test_a_wrong_argument_type_is_rejected_before_anything_is_deleted(cfg):
    """`keep` is an integer on the wire. A string must be refused by the
    schema, not coerced into some count of files to delete."""
    old = cfg.save_dir / f"{PREFIX}-shot-n43n-003f-001-full.png"
    new = cfg.save_dir / f"{PREFIX}-shot-n43n-003f-002-full.png"
    old.write_bytes(PNG)
    new.write_bytes(PNG)
    os.utime(old, (1_000, 1_000))
    os.utime(new, (2_000, 2_000))

    with pytest.raises(ToolError, match="keep"):
        _call("prune_captures", {"keep": "all"})
    assert old.exists() and new.exists()

    assert _out("prune_captures", {"keep": 1}) == {
        "removed": [old.name],
        "remaining": [new.name],
    }
    assert not old.exists() and new.exists()


def test_read_capture_returns_the_capture_bytes_and_refuses_a_lookalike(cfg):
    name = f"{PREFIX}-shot-n43n-003f-001-topleft.png"
    (cfg.save_dir / name).write_bytes(PNG)
    (cfg.save_dir / f"{PREFIX}-diag.txt").write_text("not a capture")

    result = _call("read_capture", {"name": name})
    assert [c.type for c in result.content] == ["image"]
    assert result.content[0].mime_type == "image/png"
    assert base64.b64decode(result.content[0].data) == PNG

    with pytest.raises(ToolError, match="is not a capture name for Biomancy"):
        _call("read_capture", {"name": f"{PREFIX}-diag.txt"})


def test_wait_until_refuses_an_impossible_request_before_the_first_poll(
    cfg, monkeypatch
):
    """`wait_until` says it REFUSES WHAT CAN NEVER COME TRUE rather than
    waiting it out - which means before asking the game anything."""
    sess = Session(cfg=cfg, mode="server_client", port=PORT, player="n43n")
    asked: list[dict] = []

    def diag(self, *, server=False, target=None, timeout=60.0):
        asked.append({"server": server, "target": target})
        return diag_mod.Diag(fields={"items": 12, "world-ready": True}, records={})

    monkeypatch.setattr(Session, "diag", diag)
    monkeypatch.setattr(server_mod, "_session", sess)

    with pytest.raises(ToolError, match="'~=' is not a comparison"):
        _call("wait_until", {"field": "items", "op": "~=", "value": "3"})
    with pytest.raises(ToolError, match="`changed` takes no value"):
        _call("wait_until", {"field": "items", "op": "changed", "value": "3"})
    assert asked == []

    # POSITIVE CONTROL: a typed comparison that is true now matches on poll 1.
    got = _out("wait_until", {"field": "items", "op": ">=", "value": "10"})
    assert (got["matched"], got["last"], got["polls"], got["note"]) == (
        True,
        12,
        1,
        None,
    )
    assert asked == [{"server": False, "target": None}]


def test_api_search_reports_truncation_when_matches_were_cut(cfg, monkeypatch):
    index = cfg.save_dir.parent / "api.txt"
    index.write_text(
        "Terraria.Main.raining\tfield\tbool\n"
        "Terraria.Main.maxRaining\tfield\tfloat\n"
        "Terraria.Main.StartRain()\tmethod\tvoid\n"
    )
    monkeypatch.setattr(api_mod, "ensure_index", lambda _cfg: index)

    cut = _out("api_search", {"query": "rain", "limit": 1})
    assert cut == {
        "matches": [{"path": "Terraria.Main.raining", "kind": "field", "type": "bool"}],
        "indexed": 3,
        "truncated": True,
    }

    whole = _out("api_search", {"query": "rain", "limit": 10})
    # Exact short name first, then contains-in-name by shorter path.
    assert [m["path"] for m in whole["matches"]] == [
        "Terraria.Main.raining",
        "Terraria.Main.maxRaining",
        "Terraria.Main.StartRain()",
    ]
    assert whole["truncated"] is False


# ---- defects -----------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="heartbeat reads only <mod>-hooks-server.txt, never the "
    "<mod>-hooks-port<N>-server.txt a port-addressed server writes",
)
def test_heartbeat_finds_the_server_heartbeat_a_launched_server_writes(cfg):
    """MOD_CONTRACT.md: "A DEDICATED SERVER writes
    `<mod>-hooks-port<N>-server.txt`", and `launch` always passes `-port`, so
    that is the name every server this harness starts writes. `_wait_ready`
    watches it; the `heartbeat` tool - "why the game is not answering" - does
    not, and reports a live server as never having loaded the mod."""
    legacy = cfg.save_dir / f"{PREFIX}-hooks-server.txt"
    legacy.write_text(LIVE_SERVER_HEARTBEAT)

    # POSITIVE CONTROL: the unaddressed (pre-port responder) name is read.
    server = _out("heartbeat", {})["server"]
    assert (server["present"], server["live"], server["side"]) == (True, True, "server")

    legacy.unlink()
    (cfg.save_dir / f"{PREFIX}-hooks-port{PORT}-server.txt").write_text(
        LIVE_SERVER_HEARTBEAT
    )

    server = _out("heartbeat", {})["server"]
    assert server["present"] is True, server["diagnosis"]
    assert (server["live"], server["world_ready"], server["armed"]) == (
        True,
        True,
        True,
    )


@pytest.mark.xfail(
    strict=True,
    reason="diagnose_silence reads only <mod>-hooks-server.txt, so a live "
    "port-addressed server is diagnosed as 'no heartbeat on disk'",
)
def test_diagnose_silence_finds_the_server_heartbeat_a_launched_server_writes(cfg):
    def server_line() -> str:
        result = asyncio.run(server_mod.mcp.get_prompt("diagnose_silence", {}))
        text = "".join(m.content.text for m in result.messages)
        (line,) = [s for s in text.splitlines() if s.startswith("server heartbeat:")]
        return line

    legacy = cfg.save_dir / f"{PREFIX}-hooks-server.txt"
    legacy.write_text(LIVE_SERVER_HEARTBEAT)
    live = "server heartbeat: live, world loaded, bridge armed"
    assert server_line().startswith(live)  # POSITIVE CONTROL

    legacy.unlink()
    (cfg.save_dir / f"{PREFIX}-hooks-port{PORT}-server.txt").write_text(
        LIVE_SERVER_HEARTBEAT
    )
    line = server_line()
    assert line.startswith(live), line


def _server_that_answers_only_its_address(cfg, monkeypatch) -> Path:
    """A dedicated server modelled on `DevCommands.IsFor`: it serves a request
    that is untargeted or targeted at ITS address (case-insensitively), and
    leaves any other request on the trigger untouched, as the responder does.
    Returns the server's trigger path."""
    cfg.artifact(cfg.artifacts.commands, server=True).write_text("diag\tnoarg\tstate\n")
    real_claim = session_mod._claim_atomically
    address = server_address(PORT)
    reply = cfg.artifact(artifacts_for_server(MOD, PORT).result, server=True)

    def claim_then_serve(path: Path, text: str) -> None:
        real_claim(path, text)
        heard = parse(text)
        if heard.target is None or heard.target.casefold() == address.casefold():
            path.unlink()
            reply.write_text("ok served")

    monkeypatch.setattr(session_mod, "_claim_atomically", claim_then_serve)
    return cfg.artifact(cfg.artifacts.trigger, server=True)


@pytest.mark.xfail(
    strict=True,
    reason="a server-side request with target= is addressed to that player, "
    "which the server never matches: it times out and jams the server trigger",
)
def test_a_server_request_naming_a_target_does_not_jam_the_server(cfg, monkeypatch):
    """`diag`, `trigger` and `wait_until` all take `server` and `target`
    together. `Session._names` says `target` "is ignored here on purpose" for a
    server, but `ask` still writes it into the payload - `diag@tst2` on the
    SERVER's trigger. The server compares a target to its own address
    (`port7810`), never answers, and leaves the request where it is, so the
    call waits out its timeout and every later server-side request from this
    session is refused as "the trigger still holds 'diag@tst2'" until `stop`."""
    trigger = _server_that_answers_only_its_address(cfg, monkeypatch)
    sess = Session(cfg=cfg, mode="server_client", port=PORT, player="n43n")

    # POSITIVE CONTROL: the server answers an ordinary server-side request.
    assert sess.ask("diag", server=True, timeout=2.0).text == "ok served"
    assert not trigger.exists()

    try:
        sess.ask("diag", server=True, target="tst2", timeout=1.0)
    except TriggerError:
        pass  # refusing the combination is a fine answer; jamming is not

    assert not trigger.exists(), f"left on the server trigger: {trigger.read_text()!r}"
    assert sess.ask("diag", server=True, timeout=1.0).text == "ok served"


@pytest.mark.xfail(
    strict=True,
    reason="api_search sets truncated=len(found)==limit, so exactly `limit` "
    "matches reports truncated: true when nothing was cut",
)
def test_api_search_does_not_claim_truncation_when_every_match_fits(cfg, monkeypatch):
    index = cfg.save_dir.parent / "api.txt"
    index.write_text(
        "Terraria.Main.raining\tfield\tbool\nTerraria.Main.maxRaining\tfield\tfloat\n"
    )
    monkeypatch.setattr(api_mod, "ensure_index", lambda _cfg: index)

    assert _out("api_search", {"query": "rain", "limit": 3})["truncated"] is False

    exact = _out("api_search", {"query": "rain", "limit": 2})
    assert len(exact["matches"]) == 2 == exact["indexed"]
    assert exact["truncated"] is False


@pytest.mark.xfail(
    strict=True,
    reason="api_search accepts a negative limit and slices with it: limit=-1 "
    "silently returns every match but the last, with truncated: false",
)
def test_api_search_refuses_a_negative_limit(cfg, monkeypatch):
    """`limit` is "how many matches to return". `logs` refuses a negative
    `lines` and `prune_captures` a negative `keep` rather than slicing with
    them; this slices, so -1 means "all but the worst match"."""
    index = cfg.save_dir.parent / "api.txt"
    index.write_text(
        "Terraria.Main.raining\tfield\tbool\nTerraria.Main.maxRaining\tfield\tfloat\n"
    )
    monkeypatch.setattr(api_mod, "ensure_index", lambda _cfg: index)

    assert len(_out("api_search", {"query": "rain", "limit": 2})["matches"]) == 2

    with pytest.raises(ToolError, match="limit"):
        _call("api_search", {"query": "rain", "limit": -1})


@pytest.mark.xfail(
    strict=True,
    reason="inventory.worlds stats each .wld unguarded; one that vanishes "
    "after the glob crashes the tool as a masked FileNotFoundError",
)
def test_inventory_survives_a_world_that_vanishes_while_it_lists(cfg):
    """`players` and `mods` both treat "deleted between the check and the
    read" as an ordinary state; `worlds` sorts by `p.stat()` with nothing
    around it. A dangling `.wld` is the deterministic form of a world removed
    mid-listing (an in-game delete, a save rotating its file aside). The
    caller sees `Error executing tool inventory`, with the reason only in the
    server log."""
    worlds = cfg.save_dir / "Worlds"
    worlds.mkdir()
    (worlds / "Real.wld").write_bytes(b"w")

    assert [w["name"] for w in _out("inventory", {})["worlds"]] == ["Real"]

    (worlds / "Gone.wld").symlink_to(cfg.save_dir / "nothing-here.wld")
    listed = _out("inventory", {})["worlds"]
    assert "Real" in [w["name"] for w in listed]


@pytest.mark.xfail(
    strict=True,
    reason="logs.archives stats each Old/*.zip unguarded; one that vanishes "
    "after the glob crashes log_files as a masked FileNotFoundError",
)
def test_log_files_survives_an_archive_that_vanishes_while_it_lists(cfg):
    old = cfg.tml_dir / "tModLoader-Logs" / "Old"
    old.mkdir(parents=True)
    with zipfile.ZipFile(old / "run-1.zip", "w") as archive:
        archive.writestr("client.log", "the previous run\n")

    assert _out("log_files", {}) == {"logs": [], "archived_runs": 1}

    (old / "run-2.zip").symlink_to(cfg.tml_dir / "rotated-away.zip")
    assert _out("log_files", {})["archived_runs"] in (1, 2)


@pytest.mark.xfail(
    strict=True,
    reason="inventory.mods str()s every enabled.json entry, so [null, 3] "
    "reports enabled mods named 'None' and '3' instead of refusing the file",
)
def test_an_enabled_list_of_non_names_is_refused_not_invented(cfg):
    """`mods` refuses an `enabled.json` it cannot read - "a mod list exists
    that this cannot read, which needs a human" - and checks it is a list. It
    does not check what is IN the list, and `str()` turns `null` into a mod
    called "None" that `inventory` then reports as enabled."""
    mods = cfg.save_dir / "Mods"
    mods.mkdir()
    manifest = mods / "enabled.json"

    manifest.write_text('["Biomancy"]')
    assert _out("inventory", {})["mods"] == [
        {"name": "Biomancy", "enabled": True, "built_here": False}
    ]
    manifest.write_text('{"Biomancy": true}')
    with pytest.raises(ToolError, match="expected a list"):
        _call("inventory", {})

    manifest.write_text('[null, 3, "Biomancy"]')
    with pytest.raises(ToolError, match="enabled.json"):
        _call("inventory", {})


@pytest.mark.xfail(
    strict=True,
    reason="save_snapshots lists the label stored in snapshot.json, not the "
    "directory save_restore opens, so a renamed snapshot lists a label "
    "save_restore refuses",
)
def test_every_listed_snapshot_label_is_one_save_restore_accepts(cfg, monkeypatch):
    """`save_snapshots` says where snapshots live "so somebody can delete them
    by hand"; a folder renamed by hand is then listed under its OLD label,
    and `save_restore` with that label refuses with "there is no snapshot
    called 'before'. There is: before." - contradicting itself in one line."""
    monkeypatch.setattr(session_mod, "_tml_pids", lambda _cfg: set())
    (cfg.save_dir / "Worlds").mkdir()
    (cfg.save_dir / "Worlds" / "Main.wld").write_bytes(b"world")

    _out("save_snapshot", {"label": "before"})
    listed = [s["label"] for s in _out("save_snapshots", {})["snapshots"]]
    assert listed == ["before"]
    assert _out("save_restore", {"label": "before"})["label"] == "before"

    root = Path(_out("save_snapshots", {})["root"])
    (root / "before").rename(root / "renamed")

    for label in [s["label"] for s in _out("save_snapshots", {})["snapshots"]]:
        assert _out("save_restore", {"label": label})["label"] == label


@pytest.mark.xfail(
    strict=True,
    reason="log_watch never validates poll: a negative one is accepted when "
    "the first read matches and fails as 'sleep length must be "
    "non-negative' when it does not",
)
def test_log_watch_judges_a_negative_poll_the_same_whatever_the_log_says(cfg):
    logs_dir = cfg.tml_dir / "tModLoader-Logs"
    logs_dir.mkdir(parents=True)
    (logs_dir / "client.log").write_text("mod loaded\n")

    def outcome(contains: str) -> str:
        try:
            _call(
                "log_watch",
                {
                    "name": "client.log",
                    "contains": contains,
                    "timeout": 0.2,
                    "poll": -1,
                },
            )
        except ToolError as refused:
            assert "poll" in str(refused), str(refused)
            return "refused"
        return "accepted"

    # POSITIVE CONTROL: a valid poll behaves the same either way.
    for contains in ("loaded", "never written"):
        got = _out(
            "log_watch",
            {"name": "client.log", "contains": contains, "timeout": 0.2, "poll": 0.05},
        )
        assert got["matched"] is (contains == "loaded")

    assert outcome("loaded") == outcome("never written")


@pytest.mark.xfail(
    strict=True,
    reason="wait_until never validates poll: a negative one is accepted when "
    "the first poll matches and fails as 'sleep length must be "
    "non-negative' after a full diag when it does not",
)
def test_wait_until_judges_a_negative_poll_the_same_whatever_the_game_says(
    cfg, monkeypatch
):
    sess = Session(cfg=cfg, mode="server_client", port=PORT, player="n43n")
    monkeypatch.setattr(
        Session,
        "diag",
        lambda self, **_: diag_mod.Diag(fields={"items": 3}, records={}),
    )
    monkeypatch.setattr(server_mod, "_session", sess)

    def outcome(value: str, poll: float) -> str:
        args = {"field": "items", "op": "==", "value": value}
        try:
            _call("wait_until", {**args, "timeout": 0.3, "poll": poll})
        except ToolError as refused:
            assert "poll" in str(refused), str(refused)
            return "refused"
        return "accepted"

    # POSITIVE CONTROL: a valid poll is accepted whether or not it matches.
    assert outcome("3", 0.05) == outcome("4", 0.05) == "accepted"

    assert outcome("3", -1) == outcome("4", -1)
