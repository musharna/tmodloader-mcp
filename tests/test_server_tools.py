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
