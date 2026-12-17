"""The tool functions in `server.py`, driven one by one.

`test_server_surface.py` pins the surface's SHAPE - which arguments exist, that
every tool is locked and surfaces its refusals. This file drives what the tools
DO with the modules beneath them, on real files wherever the thing beneath is a
directory: the logs, captures, heartbeats, worlds and characters are written
into `tmp_path` and read back through the tool, and only the game and the
Windows process tools are stood in for.

Each regression test names the defect it was seen to fail on.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

from tmodloader_mcp import config as config_mod
from tmodloader_mcp import server as server_mod

MOD = "Fakemod"
PNG = b"\x89PNG\r\n\x1a\nthe tools hand back bytes; nothing here decodes them"


def _install(tmp_path: Path) -> config_mod.Config:
    """A Config over directories that exist, with nothing in them yet."""
    tml = tmp_path / "tml"
    (tml / "tModLoader-Logs" / "Old").mkdir(parents=True)
    save = tmp_path / "save"
    save.mkdir()
    return config_mod.Config(
        tml_dir=tml,
        save_dir=save,
        mod_source=tmp_path / "src",
        mod_source_win=r"C:\src",
        mod_name=MOD,
        world_win=r"C:\T\Worlds\Configured.wld",
        taskkill=Path("/taskkill"),
        tasklist=Path("/tasklist"),
        powershell=Path("/powershell"),
    )


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """A real Config over `tmp_path`, handed to every tool by `_cfg`."""
    built = _install(tmp_path)
    monkeypatch.setattr(server_mod, "_cfg", lambda: built)
    monkeypatch.setattr(server_mod, "_session", None)
    monkeypatch.setattr(server_mod, "_last_world", None)
    return built


# ---- `_cfg` is process-global work, and prompts are not tools -----------


#: How long the first caller inside `config.check` holds the door open for a
#: second one. ONLY A BROKEN BUILD CAN BE AFFECTED BY IT: with the lock, the
#: second caller cannot arrive, so the first always waits this out and the
#: test passes; without it, the second arrives as soon as it is scheduled and
#: the barrier trips at once. A host too slow to schedule a thread inside this
#: window would make the broken build pass, never the working one fail.
_DOOR_OPEN = 1.0


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param("captures", "start_a_session", id="tool-and-prompt"),
        pytest.param("diagnose_silence", "start_a_session", id="two-prompts"),
    ],
)
def test_the_configuration_is_never_checked_by_two_calls_at_once(
    tmp_path, monkeypatch, first, second
):
    """SEEN TO FAIL on the unfixed code: peak was 2.

    `config.check` runs a link probe in the save directory under a file name
    that is unique per PROCESS, not per thread, and memoises its verdict. The
    tools never ran it twice at once because they hold `_ONE_AT_A_TIME`; the
    prompts do not, and the SDK runs a sync prompt in a worker thread exactly
    as it runs a tool. Forced into the losing interleaving, the prompt removed
    the probe the tool was linking (or the other way round) and the verdict
    "cannot support an exclusive claim" was memoised for the life of the
    process - every tool then refused as "configuration is unusable".
    """
    built = _install(tmp_path)
    monkeypatch.setattr(server_mod.config_mod, "load", lambda: built)

    guard = threading.Lock()
    inside = 0
    peak = 0
    door = threading.Barrier(2, timeout=_DOOR_OPEN)

    def check(cfg):
        nonlocal inside, peak
        with guard:
            inside += 1
            peak = max(peak, inside)
        try:
            door.wait()
        except threading.BrokenBarrierError:
            pass  # nobody else got in: what a serialised check looks like
        finally:
            with guard:
                inside -= 1
        return []

    monkeypatch.setattr(server_mod.config_mod, "check", check)

    answers: dict[str, object] = {}

    def call(name):
        answers[name] = getattr(server_mod, name)()

    threads = [threading.Thread(target=call, args=(n,)) for n in (first, second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert peak == 1, f"{peak} calls were inside config.check at once"
    # POSITIVE CONTROL: both calls ran to an answer, so the exclusion was
    # exercised by two calls that really went through `_cfg`, not by one that
    # never started.
    assert set(answers) == {first, second}
    assert all(answers.values())


# ---- api_search ---------------------------------------------------------


def _index(tmp_path: Path, monkeypatch, lines: list[str]) -> None:
    index = tmp_path / "index.tsv"
    index.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    monkeypatch.setattr(server_mod.api_mod, "ensure_index", lambda _cfg: index)


@pytest.mark.parametrize(
    ("matching", "limit", "returned", "truncated"),
    [
        # The boundary: every match fits. SEEN TO FAIL (reported True).
        (3, 3, 3, False),
        # Nothing matched and nothing was asked for. SEEN TO FAIL (True).
        (0, 0, 0, False),
        # POSITIVE CONTROLS: something really was left out.
        (4, 3, 3, True),
        (2, 0, 0, True),
        (1, 1, 1, False),
        (2, 40, 2, False),
        (0, 40, 0, False),
    ],
)
def test_truncated_says_matches_were_left_out_not_that_the_limit_was_reached(
    cfg, tmp_path, monkeypatch, matching, limit, returned, truncated
):
    """`truncated` was `len(found) == limit`. A search whose matches fit the
    limit exactly said it had cut some, and a caller who raised the limit got
    the same list back."""
    rows = [f"Terraria.Main.rain{i}\tfield\tSystem.Int32" for i in range(matching)]
    rows += ["Terraria.Player.statLife\tfield\tSystem.Int32"]
    _index(tmp_path, monkeypatch, rows)

    out = server_mod.api_search("rain", limit=limit)

    assert len(out["matches"]) == returned
    assert out["truncated"] is truncated
    assert out["indexed"] == matching + 1


@pytest.mark.parametrize(
    ("matching", "limit"),
    [(n, k) for n in range(6) for k in range(7)],
)
def test_the_search_returns_the_best_min_n_k_and_flags_exactly_the_rest(
    cfg, tmp_path, monkeypatch, matching, limit
):
    """The invariant behind the table above, over every small case: the answer
    holds `min(matches, limit)` members, best first, and `truncated` is True
    exactly when more matched than came back."""
    rows = [
        f"Terraria.Main.rain{'x' * i}\tfield\tSystem.Int32" for i in range(matching)
    ]
    _index(tmp_path, monkeypatch, rows)

    out = server_mod.api_search("rain", limit=limit)

    paths = [m["path"] for m in out["matches"]]
    assert len(paths) == min(matching, limit)
    assert paths == sorted(paths, key=len)  # shallowest first at one rank
    assert out["truncated"] is (matching > limit)


_DECODE_UNDER_ASCII_LOCALE = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from tmodloader_mcp import server

    index = Path(sys.argv[1])
    server._cfg = lambda: object()
    server.api_mod.ensure_index = lambda cfg: index
    found = server.api_search.__wrapped__.__wrapped__("caf")
    print(found["matches"][0]["path"])
    """
)


def test_the_index_is_read_as_the_utf8_the_indexer_writes_whatever_the_locale(
    tmp_path,
):
    """SEEN TO FAIL on the unfixed code with UnicodeDecodeError ('ascii').

    The index is written by `tools/ApiIndex` with .NET's `File.WriteAllText`,
    which is UTF-8. It was read back with `read_text()` and no encoding, so
    with the locale's: under a C locale with coercion and UTF-8 mode off -
    which is a real child-process environment, not a hypothetical one - one
    non-ASCII byte anywhere in 36,000 lines refused every search.

    A real interpreter, because the encoding is chosen when the process
    starts and nothing inside a running one can stand in for that.
    """
    index = tmp_path / "index.tsv"
    index.write_bytes("Terraria.Main.café\tfield\tSystem.Int32\n".encode())
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LC_", "LANG"))}
    env.update(LC_ALL="C", PYTHONCOERCECLOCALE="0", PYTHONUTF8="0")
    # The child's STDOUT is not under test, only its file reads, and an ASCII
    # stdout cannot print the answer this checks for.
    env["PYTHONIOENCODING"] = "utf-8"

    probe = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8=0",
            "-c",
            "import locale; print(locale.getencoding())",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    # The precondition, or this test proves nothing: the child's locale really
    # cannot decode UTF-8.
    assert "utf" not in probe.stdout.lower(), probe.stdout

    got = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", _DECODE_UNDER_ASCII_LOCALE, str(index)],
        env=env,
        capture_output=True,
        check=False,
    )

    assert got.returncode == 0, got.stderr.decode(errors="replace")
    # POSITIVE CONTROL: not merely "did not crash" - the non-ASCII member is
    # found, spelled as the indexer wrote it.
    assert got.stdout.decode("utf-8").strip() == "Terraria.Main.café"
