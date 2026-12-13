"""The audio outputs of Windows: which there are, which one is the default, and which
PortAudio device each of them is.

Three sources, because none of them is enough:
  * Qt (QMediaDevices) has the current list and reports every change, but waits about
    200 ms before it does.
  * Windows itself says in a millisecond which output is the default one.
  * PortAudio plays, but only knows the devices that were there when it was started.

All three use the same endpoint ids ("{0.0.0.00000000}.{f01d82a4-...}"), so a device is
found by its id and never by its number, which changes whenever something is plugged in.

GUI thread only: the COM objects belong to the thread that made them.
"""
from __future__ import annotations

import ctypes
import logging
import os
import sys
import uuid
from functools import lru_cache
from typing import TYPE_CHECKING, NamedTuple

from lazyload import lazy

if TYPE_CHECKING:
    import sounddevice as sd
else:
    sd = lazy("sounddevice")

log = logging.getLogger(__name__)

WASAPI = "Windows WASAPI"
# Qt is only asked about devices here.  Without this it loads its own copy of FFmpeg for
# that, which takes 0.2 s; build.bat leaves those files out.
if sys.platform == "win32":
    os.environ.setdefault("QT_MEDIA_BACKEND", "windows")


class Output(NamedTuple):
    endpoint: str       # id, the same in Windows, Qt and PortAudio
    name: str           # "Headphones (WH-1000XM5)"

    @property
    def label(self) -> str:
        """What the settings store next to the id; version 3.0 stored only this."""
        return f"{self.name} [{WASAPI}]"


# ------------------------------------------------------------------- Windows
_P = ctypes.c_void_p
_enumerator: _P | None = None        # IMMDeviceEnumerator; a null pointer if there is none


@lru_cache(maxsize=1)
def _ole32():
    return ctypes.WinDLL("ole32")


def _method(obj: _P, slot: int, *types):
    """Method number *slot* of a COM object."""
    table = ctypes.cast(ctypes.cast(obj, ctypes.POINTER(_P))[0], ctypes.POINTER(_P))
    return ctypes.WINFUNCTYPE(ctypes.c_long, _P, *types)(table[slot])


def _guid(text: str):
    return (ctypes.c_ubyte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)


def _device_id(device: _P) -> str:
    """IMMDevice::GetId"""
    text = _P()
    if _method(device, 5, ctypes.POINTER(_P))(device, ctypes.byref(text)) != 0 or not text:
        return ""
    try:
        return ctypes.wstring_at(text.value)
    finally:
        _ole32().CoTaskMemFree(text)


def default_endpoint() -> str:
    """Id of the output Windows plays music on at this moment, "" if there is none."""
    global _enumerator
    if sys.platform != "win32":
        return ""
    try:
        if _enumerator is None:
            _enumerator = _P()
            ole32 = _ole32()
            ole32.CoInitializeEx(None, 2)       # Qt has done it already, except in tests
            if ole32.CoCreateInstance(_guid("BCDE0395-E52F-467C-8E3D-C4579291692E"), None, 23,
                                      _guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), ctypes.byref(_enumerator)) != 0:
                log.warning("Windows does not tell the default audio output")
        if not _enumerator:
            return ""
        device = _P()       # GetDefaultAudioEndpoint(eRender, eMultimedia)
        if _method(_enumerator, 4, ctypes.c_int, ctypes.c_int, ctypes.POINTER(_P))(
                _enumerator, 0, 1, ctypes.byref(device)) != 0 or not device:
            return ""
        try:
            return _device_id(device)
        finally:
            _method(device, 2)(device)          # Release
    except OSError:
        log.debug("Default audio output unknown", exc_info=True)
        return ""


# ------------------------------------------------------------------- Qt
def watcher(parent):
    """An object whose audioOutputsChanged reports new, lost and other default outputs."""
    from PySide6.QtMultimedia import QMediaDevices
    return QMediaDevices(parent)


def outputs() -> list[Output]:
    """Every output that is connected and switched on, by name."""
    media = sys.modules.get("PySide6.QtMultimedia")     # loaded by watcher()
    if media is not None and hasattr(media, "QMediaDevices"):
        found = [Output(bytes(d.id()).decode("utf-8", "replace"), d.description())
                 for d in media.QMediaDevices.audioOutputs()]
    else:
        found = [Output(endpoint, sd.query_devices(index)["name"]) for endpoint, index in endpoints().items()]
    return sorted(found, key=lambda o: (o.name.lower(), o.endpoint))


def names(found: list[Output]) -> list[str]:
    """What menus show: the names, numbered where two outputs have the same."""
    out: list[str] = []
    seen: dict[str, int] = {}
    for output in found:
        count = seen[output.name] = seen.get(output.name, 0) + 1
        out.append(output.name if count == 1 else f"{output.name} ({count})")
    return out


# ------------------------------------------------------------------- PortAudio
_known: dict[str, int] | None = None


def endpoints() -> dict[str, int]:
    """Endpoint id -> PortAudio device, for the outputs PortAudio knows."""
    global _known
    if _known is None:
        found = {}
        try:
            wasapi = next((api for api in sd.query_hostapis() if api["name"] == WASAPI), None)
            if wasapi is not None:
                lookup = ctypes.CDLL(sd._libname).PaWasapi_GetIMMDevice
                lookup.argtypes = [ctypes.c_int, ctypes.POINTER(_P)]
                for index in wasapi["devices"]:
                    device = _P()
                    if sd.query_devices(index)["max_output_channels"] > 0 \
                            and lookup(index, ctypes.byref(device)) == 0 and device:
                        found[_device_id(device)] = index       # the pointer stays PortAudio's own
        except Exception:
            log.warning("The audio outputs could not be read", exc_info=True)
        found.pop("", None)
        _known = found
    return _known


def default_index() -> int | None:
    """The default output through WASAPI, for PCs where it cannot be found by its id.
    PortAudio itself would pick the old MME interface, which adds 90 to 180 ms to every
    start and every skip."""
    try:
        for api in sd.query_hostapis():
            if api["name"] == WASAPI and api["default_output_device"] >= 0:
                return api["default_output_device"]
    except Exception:
        log.debug("No WASAPI output", exc_info=True)
    return None


def labelled_index(label: str) -> int | None:
    """Device of a label such as "Speakers [MME]", which version 3.0 could store."""
    try:
        apis = sd.query_hostapis()
        for index, device in enumerate(sd.query_devices()):
            if device["max_output_channels"] > 0 and f"{device['name']} [{apis[device['hostapi']]['name']}]" == label:
                return index
    except Exception:
        log.debug("No device %s", label, exc_info=True)
    return None


def restart() -> None:
    """Let PortAudio look at the devices again (35 ms).  Every stream has to be closed."""
    global _known
    _known = None
    try:
        sd._terminate()
    except Exception:
        log.debug("PortAudio was not running", exc_info=True)
    try:
        sd._initialize()
    except Exception:
        log.warning("PortAudio does not start", exc_info=True)
