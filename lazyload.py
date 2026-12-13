"""Modules that are only imported when something in them is used.

    np = lazy("numpy")      # costs nothing
    np.zeros(5)             # imports numpy now

The window has to be on screen before numpy, FFmpeg, PortAudio, requests, Pillow and
mutagen are loaded: together they take longer than everything else at the start.
preload() fetches them afterwards in a thread, so the first click does not pay for it.

PyInstaller cannot see these imports.  Every file that uses lazy() therefore also
imports the module under `if TYPE_CHECKING:`, which PyInstaller does follow.
"""
from __future__ import annotations

import importlib
import logging
import threading

log = logging.getLogger(__name__)


class _Lazy:
    def __init__(self, name: str):
        self.__dict__["_name"] = name

    def __getattr__(self, attr: str):
        value = getattr(importlib.import_module(self._name), attr)      # waits for a running import
        self.__dict__[attr] = value         # from now on as fast as a plain module
        return value


def lazy(name: str):
    return _Lazy(name)


def preload(names: list[str]) -> None:
    """Import modules in a background thread, one after the other."""
    def work():
        for name in names:
            try:
                importlib.import_module(name)
            except Exception:
                log.exception("Could not load %s", name)

    threading.Thread(target=work, name="Aura-preload", daemon=True).start()
