"""What a faked `subprocess.Popen` hands back: a handle, as the real one does.

`stop` polls the handles a session holds, so a fake that returns None is not a
stand-in for `Popen` but a crash of its own.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


class Exited:
    """The WSL-side end of a process that is already over."""

    def poll(self) -> int:
        return 0


def handing_back(fake: Callable[..., Any]) -> Callable[..., Exited]:
    """`fake`, run for its effects (or its exception), returning a handle."""

    def popen(*args: Any, **kwargs: Any) -> Exited:
        fake(*args, **kwargs)
        return Exited()

    return popen
