"""Process-global server state that no single test owns."""

import os

import pytest

from tmodloader_mcp import server as server_mod


def pytest_configure():
    """Keep mutmut's statistics mode out of the processes the tests start.

    In that mode every mutated function asks mutmut for its settings, and a
    process started outside mutants/ has none and dies. Without the variable
    mutmut uses its own copy of the mode here, and a child runs the plain code.
    """
    if os.environ.get("MUTANT_UNDER_TEST") == "stats":
        del os.environ["MUTANT_UNDER_TEST"]


@pytest.fixture(autouse=True)
def _no_restart_left_to_retry():
    """A test whose `restart` fails leaves its settings behind for a retry, on
    purpose. Dropped around every test, or a later "no session to restart"
    finds them and relaunches."""
    server_mod._relaunch = None
    yield
    server_mod._relaunch = None
