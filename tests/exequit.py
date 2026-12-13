"""Packaged exe: closing the window and Quit in the tray menu both end the process.

Only posts messages to the process it started; mouse and keyboard stay free.
"""
import ctypes
import os
import subprocess
import sys
import tempfile
import time
import wave
from ctypes import wintypes

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
EXE = os.path.join(ROOT, "dist", "AuraAudio", "AuraAudio.exe")
tmp = tempfile.mkdtemp(prefix="aura_quit_")
os.environ["APPDATA"] = os.path.join(tmp, "appdata")
os.environ["LOCALAPPDATA"] = os.path.join(tmp, "local")
os.environ["USERNAME"] = "aura_test"        # a lock of its own: the user's player may be running
LOG = os.path.join(os.environ["LOCALAPPDATA"], "AuraAudio", "logs", "aura_audio.log")

from database import Database

user32 = ctypes.windll.user32
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
WM_CLOSE, WM_CONTEXTMENU, WM_KEYDOWN, WM_KEYUP = 0x10, 0x7B, 0x100, 0x101
VK_RETURN, VK_UP = 0x0D, 0x26
QT_TRAY_MESSAGE = 0x8000 + 101      # what the shell sends to Qt's tray icon window


def windows(pid: int) -> list[tuple[int, str, str, bool]]:
    """(handle, class, title, visible) of every top-level window of a process."""
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid:
            cls, title = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls, 256)
            user32.GetWindowTextW(hwnd, title, 256)
            found.append((hwnd, cls.value, title.value, bool(user32.IsWindowVisible(hwnd))))
        return True

    user32.EnumWindows(each, 0)
    return found


def visible(pid: int) -> list[int]:
    return [h for h, _, _, shown in windows(pid) if shown]


def main_window(pid: int) -> list[int]:
    return [h for h, _, title, shown in windows(pid) if shown and "AURA AUDIO" in title]


def wait(cond, sec: float) -> bool:
    end = time.time() + sec
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.005)
    return bool(cond())


def log_text() -> str:
    if not os.path.exists(LOG):
        return ""
    with open(LOG, encoding="utf-8") as fh:
        return fh.read()


def start(tray: bool) -> subprocess.Popen:
    db = Database()
    db.set_many({"muted": True, "media_keys": False, "minimize_to_tray": tray})
    db.close()
    if os.path.exists(LOG):
        os.remove(LOG)
    proc = subprocess.Popen([EXE, wav])
    if not wait(lambda: "Now playing" in log_text() and main_window(proc.pid), 60):
        print("  the exe did not start playing")
    time.sleep(2)
    return proc


def ended(proc: subprocess.Popen, label: str, t: float) -> bool:
    """*t*: the moment it was told to close."""
    unseen = wait(lambda: not visible(proc.pid) or proc.poll() is not None, 10)
    hidden = (time.perf_counter() - t) * 1000
    gone = unseen and wait(lambda: proc.poll() is not None, 10)
    took = (time.perf_counter() - t) * 1000
    text = log_text()
    bad = [l for l in text.splitlines() if " ERROR " in l or " WARNING " in l or "Traceback" in l]
    print(f"{label}: windows gone after {hidden:.0f} ms, process after {took:.0f} ms with code {proc.returncode}"
          f" | log problems: {bad}")
    return gone and proc.returncode == 0 and not bad and "Exited with code 0" in text


wav = os.path.join(tmp, "tone.wav")
tone = (0.2 * np.sin(2 * np.pi * 440 * np.arange(44100 * 60) / 44100) * 32767).astype("<i2")
with wave.open(wav, "wb") as w:
    w.setnchannels(2)
    w.setsampwidth(2)
    w.setframerate(44100)
    w.writeframes(np.repeat(tone[:, None], 2, 1).tobytes())

results = []
proc = None
try:
    proc = start(tray=False)
    t0 = time.perf_counter()
    for hwnd in main_window(proc.pid):
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    results.append(ended(proc, "close window", t0))

    proc = start(tray=True)
    for hwnd in main_window(proc.pid):
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
    hidden = wait(lambda: not visible(proc.pid), 5)
    time.sleep(1)
    results.append(hidden and proc.poll() is None)
    print("close to tray: window hidden", hidden, "| still running", proc.poll() is None)

    icon = [h for h, cls, _, _ in windows(proc.pid) if "TrayIconMessageWindow" in cls]
    for hwnd in icon:
        user32.PostMessageW(hwnd, QT_TRAY_MESSAGE, (300 << 16) | 300, WM_CONTEXTMENU)
    opened = wait(lambda: visible(proc.pid), 5)
    print("tray menu: icon window found", bool(icon), "| menu opened", opened)
    time.sleep(0.5)
    shown = visible(proc.pid)
    for key in (VK_UP, VK_RETURN):            # Up = last entry = Quit
        t0 = time.perf_counter()
        for hwnd in shown:
            user32.PostMessageW(hwnd, WM_KEYDOWN, key, 1)
            user32.PostMessageW(hwnd, WM_KEYUP, key, 0xC0000001)
        if key == VK_UP:
            time.sleep(0.2)
    results.append(opened and ended(proc, "Quit in tray menu", t0))
finally:
    if proc is not None and proc.poll() is None:
        proc.kill()
        proc.wait()
ok = len(results) == 3 and all(results)
print("EXE QUIT TEST", "DONE" if ok else "FAILED")
sys.exit(not ok)
