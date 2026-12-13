import os, sys, time, tempfile, subprocess, sqlite3, wave
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
EXE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'dist', 'AuraAudio', 'AuraAudio.exe')
os.environ["USERNAME"] = "aura_test"        # a lock of its own: the user's player may be running
tmp = tempfile.mkdtemp(prefix="aura_exe2_")
appdata = os.path.join(tmp, "appdata"); os.environ["APPDATA"] = appdata
os.environ["LOCALAPPDATA"] = os.path.join(tmp, "local")
from database import Database
db = Database(); db.set("muted", True); db.set("media_keys", False); db.set("minimize_to_tray", False); db.close()
files = []
for i in range(3):
    p = os.path.join(tmp, f"f{i}.wav"); files.append(p)
    t = np.arange(44100 * 15) / 44100; d = (0.2 * np.sin(2 * np.pi * 440 * t) * 32767).astype("<i2")
    with wave.open(p, "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(44100); w.writeframes(np.repeat(d[:, None], 2, 1).tobytes())
env = dict(os.environ, APPDATA=appdata)
procs = [subprocess.Popen([EXE, f], env=env) for f in files]   # simultaneous launch
time.sleep(25)
alive = [p for p in procs if p.poll() is None]
print("processes still running:", len(alive), "(expect 1)", "exit codes:", [p.poll() for p in procs])
log = open(os.path.join(tmp, "local", "AuraAudio", "logs", "aura_audio.log"), encoding="utf-8").read()
print("forwarded:", log.count("Forwarded"), "| windows:", log.count("Window shown after"), "| now playing:", log.count("Now playing"))
for p in alive: p.terminate()
for p in alive:
    try: p.wait(5)
    except subprocess.TimeoutExpired: p.kill()
time.sleep(1)
con = sqlite3.connect(os.path.join(appdata, "AuraPlay", "library.db"))
print("playlist_items rows:", con.execute("select count(*) from playlist_items").fetchone()[0], "(expect 3)")
