"""Process-global server state that no single test owns."""

import pytest

from tmodloader_mcp import server as server_mod


@pytest.fixture(autouse=True)
def _no_restart_left_to_retry():
    """A test whose `restart` fails leaves its settings behind for a retry, on
    purpose. Dropped around every test, or a later "no session to restart"
    finds them and relaunches."""
    server_mod._relaunch = None
    yield
    server_mod._relaunch = None
