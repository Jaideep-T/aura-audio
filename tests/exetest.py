import os, sys, time, tempfile, subprocess, sqlite3, wave
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
EXE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'dist', 'AuraAudio', 'AuraAudio.exe')
os.environ["USERNAME"] = "aura_test"        # a lock of its own: the user's player may be running
tmp = tempfile.mkdtemp(prefix="aura_exe_")
appdata = os.path.join(tmp, "appdata")
os.environ["APPDATA"] = appdata
os.environ["LOCALAPPDATA"] = os.path.join(tmp, "local")
logf = os.path.join(tmp, "local", "AuraAudio", "logs", "aura_audio.log")
from database import Database
db = Database(); db.set("muted", True); db.set("media_keys", False); db.set("minimize_to_tray", False); db.close()

def make_wav(path, secs=20.0, rate=44100):
    t = np.arange(int(secs * rate)) / rate
    d = (0.2 * np.sin(2 * np.pi * 440 * t) * 32767).astype("<i2")
    with wave.open(path, "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(rate); w.writeframes(np.repeat(d[:, None], 2, 1).tobytes())
a, b = os.path.join(tmp, "first.wav"), os.path.join(tmp, "second.wav")
make_wav(a); make_wav(b)
env = dict(os.environ, APPDATA=appdata)
p1 = subprocess.Popen([EXE, a], env=env)
t_start = time.time()
while time.time() - t_start < 60:
    if os.path.exists(logf) and "Window shown after" in open(logf, encoding="utf-8").read():
        break
    time.sleep(0.2)
print(f"first instance ready after {time.time()-t_start:.1f}s")
time.sleep(1)
t0 = time.time()
p2 = subprocess.Popen([EXE, b], env=env)
try:
    code2 = p2.wait(timeout=10)
except subprocess.TimeoutExpired:
    code2 = "still running"; p2.kill()
print(f"second instance exit: {code2} after {time.time()-t0:.1f}s")
time.sleep(4)
print("first instance alive:", p1.poll() is None)
log = open(logf, encoding="utf-8").read()
print("log lines of interest:")
for line in log.splitlines():
    if any(k in line for k in ("Now playing", "Forwarded", "ERROR", "Traceback", "WARNING")):
        print("  ", line[24:])
p1.terminate()
try: p1.wait(5)
except subprocess.TimeoutExpired: p1.kill()
time.sleep(1)
con = sqlite3.connect(os.path.join(appdata, "AuraPlay", "library.db"))
print("playlist_items rows:", con.execute("select count(*) from playlist_items").fetchone()[0])
