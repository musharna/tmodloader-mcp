"""Audit: the command line and the user-facing edges of the tool surface.

The console script `tmodloader-mcp` is a stdio MCP server, so its "command
line" is three things: the argv `main()` is started with, the bytes on the
stdin/stdout pair that carry JSON-RPC, and the text a refused tool argument
comes back as. Each section below covers one of them, plus the two repo CLIs in
`scripts/` that CI runs on every push.

Tests marked `xfail(strict=True)` reproduce a defect that exists today; each
reason is the one-line bug. Strict, so the day one is fixed the suite says so
and the marker has to come off. Every xfail test opens with a positive control
that passes now: the legitimate path works, and only the defect fails.

Nothing here starts the server, the game or a live check. `mcp.run` is replaced
before `main()` is called, and the Windows binaries are small shell scripts
standing in at the configured paths - real processes, real fds, real pipes.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from tmodloader_mcp import api as api_mod
from tmodloader_mcp import config as config_mod
from tmodloader_mcp import diag as diag_mod
from tmodloader_mcp import server as server_mod
from tmodloader_mcp import session as session_mod
from tmodloader_mcp.session import NO_EMPTY_SERVER, Session, SessionError
from tmodloader_mcp.triggers import TriggerError

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"


def _config(root: Path, **override) -> config_mod.Config:
    """A hand-built Config under `root`; `override` replaces single fields."""
    tml = root / "tml"
    save = root / "save"
    mod = root / "src" / "Biomancy"
    for d in (tml, save, mod):
        d.mkdir(parents=True, exist_ok=True)
    fields = {
        "tml_dir": tml,
        "save_dir": save,
        "mod_source": mod,
        "mod_source_win": r"C:\src\Biomancy",
        "mod_name": "Biomancy",
        "world_win": None,
        "taskkill": root / "taskkill.exe",
        "tasklist": root / "tasklist.exe",
        "powershell": root / "powershell.exe",
    }
    fields.update(override)
    return config_mod.Config(**fields)


def _shell_script(path: Path, body: str) -> Path:
    """An executable /bin/sh script at `path`, standing in for a Windows binary."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + textwrap.dedent(body))
    path.chmod(0o755)
    return path


# ---- argv: the console script ----------------------------------------------


@pytest.fixture
def run_calls(monkeypatch):
    """Replace `mcp.run` so `main()` records instead of serving stdio."""
    calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(
        server_mod.mcp, "run", lambda *a, **k: calls.append((a, k)), raising=True
    )
    return calls


def test_bare_invocation_runs_the_stdio_server_exactly_once(monkeypatch, run_calls):
    """The way every client config in the README starts it: no arguments."""
    monkeypatch.setattr(sys, "argv", ["tmodloader-mcp"])

    assert server_mod.main() is None
    assert run_calls == [((), {})]


@pytest.mark.xfail(
    strict=True,
    reason="server.py:1841 main() ignores argv: `tmodloader-mcp --help` starts "
    "the stdio server and blocks on stdin instead of printing usage",
)
def test_help_prints_usage_and_exits_without_serving(monkeypatch, run_calls, capsys):
    # Positive control: the bare command still serves.
    monkeypatch.setattr(sys, "argv", ["tmodloader-mcp"])
    server_mod.main()
    assert run_calls == [((), {})]
    run_calls.clear()

    monkeypatch.setattr(sys, "argv", ["tmodloader-mcp", "--help"])
    with pytest.raises(SystemExit) as exited:
        server_mod.main()

    out, _ = capsys.readouterr()
    assert run_calls == []
    assert exited.value.code == 0
    assert "usage" in out.lower()


@pytest.mark.xfail(
    strict=True,
    reason="server.py:1841 main() ignores argv: an unknown flag is accepted "
    "silently and the server starts; nothing exits 2 or names the flag",
)
def test_an_unknown_flag_exits_2_on_stderr_without_serving(
    monkeypatch, run_calls, capsys
):
    monkeypatch.setattr(sys, "argv", ["tmodloader-mcp"])
    server_mod.main()
    assert run_calls == [((), {})]
    run_calls.clear()

    monkeypatch.setattr(sys, "argv", ["tmodloader-mcp", "--no-such-flag"])
    with pytest.raises(SystemExit) as exited:
        server_mod.main()

    out, err = capsys.readouterr()
    assert run_calls == []
    assert exited.value.code == 2
    assert out == ""
    assert "--no-such-flag" in err


# ---- the stdio pair: what child processes can touch -------------------------

# Run in a CHILD interpreter so its fd 0 can be a real pipe holding bytes the
# way an MCP client's request would sit there, and its fd 1 is what the parent
# captures. `which` picks the call site; the fake Windows binary drains stdin
# into a side file and writes noise on both of its own streams.
_CHILD = r"""
import json, os, sys
from pathlib import Path

r, w = os.pipe()
os.write(w, b'{"jsonrpc":"2.0","id":7,"method":"tools/list"}\n')
os.close(w)
os.dup2(r, 0)
os.close(r)

from tmodloader_mcp import build, config, session

which, root = sys.argv[1], Path(sys.argv[2])
cfg = config.Config(
    tml_dir=root / "tml", save_dir=root, mod_source=root,
    mod_source_win=r"C:\src\Biomancy", mod_name="Biomancy", world_win=None,
    taskkill=root / "taskkill.exe", tasklist=root / "tasklist.exe",
    powershell=root / "powershell.exe",
)
if which == "pid_table":
    got = {str(k): v for k, v in session._pid_table(cfg).items()}
elif which == "taskkill":
    held = session.Session(cfg=cfg, mode="server_client", port=7810, player="n43n",
                           started={4808})
    got = session.stop(cfg, held, settle=30.0)
else:
    res = build.build(cfg, timeout=30)
    got = {"ok": res.ok, "errors": res.errors, "warnings": res.warnings}
left = os.read(0, 4096).decode()
sys.stdout.write("RESULT " + json.dumps({"got": got, "stdin_left": left}) + "\n")
"""

_REQUEST = '{"jsonrpc":"2.0","id":7,"method":"tools/list"}\n'

_FAKE_BODY = {
    "pid_table": """\
        cat > "$0.stdin"
        echo "LEAK-ON-STDERR" >&2
        printf '4808 133700000000000001\\r\\n'
    """,
    "build": """\
        cat > "$0.stdin"
        echo "LEAK-ON-STDERR" >&2
        echo "Compilation finished with 0 errors and 2 warnings"
    """,
}

#: `stop` asks PowerShell for the table before and after its taskkill, so this
#: one reports the game until the fake taskkill has run.
_TABLE_UNTIL_KILLED = """\
    [ -e "$(dirname "$0")/killed" ] || printf '4808 133700000000000001\\r\\n'
"""

_EXPECTED_GOT = {
    "pid_table": {"4808": "133700000000000001"},
    "build": {"ok": True, "errors": 0, "warnings": 2},
}


def _run_child(which: str, root: Path) -> tuple[dict, subprocess.CompletedProcess]:
    fake = (
        root / "powershell.exe"
        if which == "pid_table"
        else root / "tml" / "dotnet" / "dotnet.exe"
    )
    _shell_script(fake, _FAKE_BODY[which])
    done = subprocess.run(
        [sys.executable, "-c", _CHILD, which, str(root)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert len(lines) == 1 and lines[0].startswith("RESULT "), done.stdout
    return json.loads(lines[0].removeprefix("RESULT ")), done


@pytest.mark.parametrize("which", ["pid_table", "build"])
def test_a_child_processs_output_never_reaches_the_protocol_stdout(which, tmp_path):
    """stdout IS the JSON-RPC channel. A Windows tool writing there unpiped
    would put a bare line into the client's parser. The child's output must
    come back as data - the parsed table, the build counts - and only the
    harness's own line may reach fd 1."""
    result, done = _run_child(which, tmp_path)

    assert result["got"] == _EXPECTED_GOT[which]
    assert "4808 1337" not in done.stdout
    assert "Compilation finished" not in done.stdout
    assert "LEAK-ON-STDERR" not in done.stdout
    assert "LEAK-ON-STDERR" not in done.stderr


@pytest.mark.parametrize("which", ["pid_table", "build"])
def test_a_child_process_cannot_read_the_protocol_stdin(which, tmp_path):
    """`launch` and `join` spawn with stdin=DEVNULL and a test pins it. These
    two sites run a Windows binary through WSL interop with fd 0 inherited, so
    whatever the child reads is a request the MCP client sent and the server
    will never see."""
    result, _ = _run_child(which, tmp_path)
    fake = (
        tmp_path / "powershell.exe"
        if which == "pid_table"
        else tmp_path / "tml" / "dotnet" / "dotnet.exe"
    )

    # Positive control: the fake ran and its answer was parsed.
    assert result["got"] == _EXPECTED_GOT[which]

    assert Path(f"{fake}.stdin").read_text() == ""
    assert result["stdin_left"] == _REQUEST


def test_taskkill_cannot_read_the_protocol_stdin(tmp_path):
    """`stop`'s other Windows child, with the same fd 0 on offer."""
    _shell_script(tmp_path / "powershell.exe", _TABLE_UNTIL_KILLED)
    kill = _shell_script(
        tmp_path / "taskkill.exe",
        """\
        cat > "$0.stdin"
        echo "$@" > "$0.argv"
        touch "$(dirname "$0")/killed"
        """,
    )
    done = subprocess.run(
        [sys.executable, "-c", _CHILD, "taskkill", str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout.removeprefix("RESULT "))

    # Positive control: the kill was issued, and the table then showed it done.
    assert Path(f"{kill}.argv").read_text() == "/F /PID 4808\n"
    assert result["got"] == [4808]

    assert Path(f"{kill}.stdin").read_text() == ""
    assert result["stdin_left"] == _REQUEST


# ---- tool arguments: launch(mode=...) ---------------------------------------


class _PastArgumentChecks(Exception):
    """Raised by the first collaborator `launch` reaches after validating."""


def test_an_unknown_mode_is_refused_before_anything_is_queried(monkeypatch, tmp_path):
    reached: list[str] = []

    def first_query(cfg):
        reached.append("tml_pids")
        raise _PastArgumentChecks

    monkeypatch.setattr(session_mod, "_tml_pids", first_query)
    cfg = _config(tmp_path)

    with pytest.raises(_PastArgumentChecks):
        session_mod.launch(cfg, "server_client", world=r"C:\W\One.wld")
    assert reached == ["tml_pids"]

    with pytest.raises(SessionError) as refused:
        session_mod.launch(cfg, "Server_Client", world=r"C:\W\One.wld")
    assert str(refused.value).startswith("unknown mode 'Server_Client' - expected ")
    assert reached == ["tml_pids"]


@pytest.mark.xfail(
    strict=True,
    reason="session.py:2150 an unknown mode is refused with \"expected 'server' "
    "or 'server_client'\", but 'server' is itself always refused",
)
def test_the_unknown_mode_refusal_names_only_modes_launch_accepts(
    monkeypatch, tmp_path
):
    def first_query(cfg):
        raise _PastArgumentChecks

    monkeypatch.setattr(session_mod, "_tml_pids", first_query)
    cfg = _config(tmp_path)

    with pytest.raises(SessionError) as refused:
        session_mod.launch(cfg, "bogus", world=r"C:\W\One.wld")
    advice = str(refused.value).split(" - expected ", 1)[1]
    named = re.findall(r"'([^']+)'", advice)
    assert "server_client" in named

    still_refused = {}
    for mode in named:
        try:
            session_mod.launch(cfg, mode, world=r"C:\W\One.wld")
        except _PastArgumentChecks:
            continue
        except SessionError as again:
            still_refused[mode] = str(again)
    assert still_refused == {}, (
        f"the refusal recommends {named}, and following it is refused again"
    )


def test_server_mode_refusal_is_the_measured_reason(tmp_path):
    with pytest.raises(SessionError) as refused:
        session_mod.launch(_config(tmp_path), "server", world=r"C:\W\One.wld")
    assert str(refused.value) == NO_EMPTY_SERVER


# ---- tool arguments: wait_until ---------------------------------------------


def _session_answering(monkeypatch, tmp_path, fields: dict) -> tuple[Session, list]:
    """A real Session whose `diag` returns `fields` and records each call."""
    sess = Session(
        cfg=_config(tmp_path), mode="server_client", port=7810, player="n43n"
    )
    calls: list[dict] = []

    def diag(*, server=False, target=None, timeout=60.0):
        calls.append({"server": server, "target": target})
        return diag_mod.Diag(fields=dict(fields), records={})

    monkeypatch.setattr(sess, "diag", diag)
    monkeypatch.setattr(server_mod, "_session", sess)
    return sess, calls


CLIENT_DUMP = {"side": "client netmode=1", "items": 1, "world-ready": True}
SERVER_DUMP = {"side": "server netmode=2", "items": 1, "world-ready": True}


@pytest.mark.xfail(
    strict=True,
    reason="session.py:822 an unknown wait_until field on the CLIENT is "
    "reported as 'the server reports no field', because every dump has `side`",
)
def test_an_unknown_field_on_the_client_is_not_blamed_on_the_server(
    monkeypatch, tmp_path
):
    # Positive control: the server's own dump is named as the server's.
    _session_answering(monkeypatch, tmp_path, SERVER_DUMP)
    with pytest.raises(ToolError) as on_server:
        server_mod.wait_until("itmes", "==", "1", server=True, timeout=5)
    assert str(on_server.value).startswith("the server reports no field named 'itmes'")

    _session_answering(monkeypatch, tmp_path, CLIENT_DUMP)
    with pytest.raises(ToolError) as on_client:
        server_mod.wait_until("itmes", "==", "1", timeout=5)
    text = str(on_client.value)
    assert "no field named 'itmes'" in text
    assert not text.startswith("the server"), text


def test_wait_until_refuses_a_bad_operator_before_polling(monkeypatch, tmp_path):
    _, calls = _session_answering(monkeypatch, tmp_path, CLIENT_DUMP)

    got = server_mod.wait_until("items", "==", "1", timeout=5, poll=0.1)
    assert got == {
        "matched": True,
        "last": 1,
        "polls": 1,
        "elapsed": got["elapsed"],
        "note": None,
    }
    assert len(calls) == 1

    calls.clear()
    with pytest.raises(ToolError) as refused:
        server_mod.wait_until("items", "=", "1", timeout=5)
    assert str(refused.value) == (
        "'=' is not a comparison this understands. The operators are "
        "==, !=, <, <=, >, >=, contains, changed."
    )
    assert calls == []


@pytest.mark.xfail(
    strict=True,
    reason="session.py:1714 wait_until(poll<0) polls the game once, then fails "
    "with Python's 'sleep length must be non-negative', never naming `poll`",
)
def test_wait_until_refuses_a_negative_poll_by_name_before_polling(
    monkeypatch, tmp_path
):
    _, calls = _session_answering(monkeypatch, tmp_path, CLIENT_DUMP)

    # Positive control: a wait that matches on the first reading never sleeps.
    got = server_mod.wait_until("items", "==", "1", timeout=5, poll=0.1)
    assert (got["matched"], got["polls"]) == (True, 1)

    calls.clear()
    with pytest.raises(ToolError) as refused:
        server_mod.wait_until("items", "==", "5", timeout=5, poll=-1)
    assert "poll" in str(refused.value), str(refused.value)
    assert calls == []


# ---- tool arguments: log_watch ----------------------------------------------


@pytest.fixture
def log_install(monkeypatch, tmp_path):
    cfg = _config(tmp_path)
    logs = cfg.tml_dir / "tModLoader-Logs"
    logs.mkdir()
    (logs / "client.log").write_text("[main] booting\n[main] Biomancy loaded\n")
    monkeypatch.setattr(server_mod, "_cfg", lambda: cfg)
    return cfg


def test_log_watch_without_contains_is_refused_by_name(log_install):
    got = server_mod.log_watch("client.log", "biomancy LOADED", timeout=1, poll=0.1)
    assert (got["matched"], got["lines"], got["polls"]) == (
        True,
        ["[main] Biomancy loaded"],
        1,
    )

    with pytest.raises(ToolError) as refused:
        server_mod.log_watch("client.log", "", timeout=1)
    assert str(refused.value).startswith("watch_for needs `contains`")


def test_log_watch_refuses_a_negative_poll_by_name(log_install):
    got = server_mod.log_watch("client.log", "booting", timeout=1, poll=-1)
    assert (got["matched"], got["lines"]) == (True, ["[main] booting"])

    with pytest.raises(ToolError) as refused:
        server_mod.log_watch("client.log", "never written", timeout=5, poll=-1)
    assert "poll" in str(refused.value), str(refused.value)


# ---- tool arguments: api_search(limit=...) ----------------------------------

_INDEX = (
    "Terraria.Main.raining\tfield\tSystem.Boolean\n"
    "Terraria.Main.maxRaining\tfield\tSystem.Single\n"
    "Terraria.Main.rainTime\tfield\tSystem.Double\n"
    "Terraria.Player.statLife\tfield\tSystem.Int32"
)


@pytest.fixture
def api_index(monkeypatch, tmp_path):
    cfg = _config(tmp_path)
    index = tmp_path / "index.tsv"
    index.write_text(_INDEX + "\n")
    monkeypatch.setattr(server_mod, "_cfg", lambda: cfg)
    monkeypatch.setattr(api_mod, "ensure_index", lambda _cfg, **_k: index)
    return index


def _paths(out) -> list[str]:
    return [m["path"] for m in out["matches"]]


def test_api_search_reports_truncation_when_matches_were_withheld(api_index):
    out = server_mod.api_search("rain", limit=2)
    assert _paths(out) == ["Terraria.Main.raining", "Terraria.Main.rainTime"]
    assert (out["indexed"], out["truncated"]) == (4, True)

    with pytest.raises(ToolError) as refused:
        server_mod.api_search("rain", kind="event")
    assert str(refused.value) == "'event' is not one of type, field, property, method"


def test_api_search_is_not_truncated_when_every_match_fits(api_index):
    more = server_mod.api_search("rain", limit=2)
    assert more["truncated"] is True

    exact = server_mod.api_search("rain", limit=3)
    assert len(exact["matches"]) == 3
    assert exact["truncated"] is False


def test_api_search_refuses_a_negative_limit(api_index):
    every = server_mod.api_search("rain", limit=40)
    assert _paths(every) == [
        "Terraria.Main.raining",
        "Terraria.Main.rainTime",
        "Terraria.Main.maxRaining",
    ]

    with pytest.raises(ToolError) as refused:
        server_mod.api_search("rain", limit=-1)
    assert "limit" in str(refused.value)


# ---- scripts/: exit codes and streams ----------------------------------------


def _script(name: str, *args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / name), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _repo_with_extras(root: Path, exclusions: str | None) -> Path:
    (root / "scripts").mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "x"\n\n[project.optional-dependencies]\n'
        'heavy-ml = ["torch"]\nplots = ["matplotlib"]\n\n[tool.x]\ny = 1\n'
    )
    if exclusions is not None:
        (root / "scripts" / "guardrails-no-extras.txt").write_text(exclusions)
    return root


def test_uv_extras_prints_flags_on_stdout_and_errors_on_stderr(tmp_path):
    ok = _script(
        "uv_extras.py",
        str(_repo_with_extras(tmp_path / "ok", "heavy_ml  # 2 GB\n")),
        cwd=tmp_path,
    )
    assert (ok.returncode, ok.stdout, ok.stderr) == (
        0,
        "--all-extras --no-extra heavy_ml\n",
        "",
    )

    bad = _script(
        "uv_extras.py",
        str(_repo_with_extras(tmp_path / "bad", "heavy-mll\n")),
        cwd=tmp_path,
    )
    assert (bad.returncode, bad.stdout) == (2, "")
    assert bad.stderr == (
        "::error::scripts/guardrails-no-extras.txt names ['heavy-mll'], not "
        "declared in [project.optional-dependencies] (['heavy-ml', 'plots'])\n"
    )


def test_guardrails_hooks_report_on_stdout_and_exit_1_only_on_a_hit(tmp_path):
    clean = tmp_path / "clean.py"
    clean.write_text('s = "a".replace("a", "b")\n')
    hit = tmp_path / "hit.py"
    hit.write_text('s = "a"\ns.replace("a", "b")\n')
    broken = tmp_path / "broken.py"
    broken.write_text("def (:\n")

    ok = _script("guardrails-hooks.py", str(clean), cwd=tmp_path)
    assert (ok.returncode, ok.stdout, ok.stderr) == (0, "", "")

    found = _script("guardrails-hooks.py", str(clean), str(hit), cwd=tmp_path)
    assert (found.returncode, found.stderr) == (1, "")
    assert found.stdout == (
        f"{hit}:2: bare str.replace() discards its result (silent no-op)\n"
    )

    # A syntax error is ruff's to report: a note on stderr, not a rule hit.
    skipped = _script("guardrails-hooks.py", str(broken), cwd=tmp_path)
    assert (skipped.returncode, skipped.stdout) == (0, "")
    assert skipped.stderr.startswith(f"{broken}: skipped (SyntaxError: ")


def test_guardrails_hooks_mode_flags_select_their_own_rule(tmp_path):
    waits = tmp_path / "waits.py"
    waits.write_text("page.wait_for_timeout(800)\n")

    default = _script("guardrails-hooks.py", str(waits), cwd=tmp_path)
    assert (default.returncode, default.stdout) == (0, "")

    fixed = _script("guardrails-hooks.py", "--fixed-wait", str(waits), cwd=tmp_path)
    assert fixed.returncode == 1
    assert fixed.stdout == (
        f"{waits}:1: wait_for_timeout is a fixed sleep: wait for the state "
        "(or '# qa-wait-ok: <why>' on the call)\n"
    )


# ---- the refusal boundary keeps argument errors readable ---------------------


def test_a_refused_argument_reaches_the_caller_as_its_own_text(monkeypatch, tmp_path):
    """`_surfaces_refusals` is what lets these messages out at all; pin that a
    TriggerError raised below a tool arrives verbatim, and a valid call is
    untouched."""
    _session_answering(monkeypatch, tmp_path, CLIENT_DUMP)

    got = server_mod.wait_until("world-ready", "==", "true", timeout=5)
    assert (got["matched"], got["last"]) == (True, True)

    with pytest.raises(ToolError) as refused:
        server_mod.wait_until("world-ready", "==", "maybe", timeout=5)
    assert str(refused.value) == (
        "'world-ready' is a flag reading 'true', and 'maybe' is neither "
        "`true` nor `false`"
    )
    assert isinstance(refused.value.__cause__, TriggerError)
