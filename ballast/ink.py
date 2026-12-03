"""Colour, when someone is watching."""

from __future__ import annotations

import os
import sys


class Ink:
    """ANSI, or nothing at all.

    Tests always pass ``--color never``; the strings they compare are the
    plain ones, which is why the renderer never has to strip escapes.
    """

    def __init__(self, enabled: bool = False) -> None:
        self.enabled = enabled

    def _wrap(self, code: str, text: str) -> str:
        if not self.enabled or not text:
            return text
        return f"\x1b[{code}m{text}\x1b[0m"

    def dim(self, text: str) -> str:
        return self._wrap("2", text)

    def bold(self, text: str) -> str:
        return self._wrap("1", text)

    def ok(self, text: str) -> str:
        return self._wrap("32", text)

    def bad(self, text: str) -> str:
        return self._wrap("31", text)

    def warn(self, text: str) -> str:
        return self._wrap("33", text)

    def cyan(self, text: str) -> str:
        return self._wrap("36", text)


def decide(choice: str, stream: object = None) -> bool:
    """``auto`` means: colour if this is a terminal, and not on CI."""

    if choice == "always":
        return True
    if choice == "never":
        return False
    stream = stream or sys.stdout
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("CI"):
        return False
    try:
        return bool(stream.isatty())  # type: ignore[attr-defined]
    except Exception:  # pragma: no cover - a stream without isatty
        return False
