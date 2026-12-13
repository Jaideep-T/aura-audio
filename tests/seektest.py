import os, sys, time, glob, logging
logging.basicConfig(level=logging.INFO)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["QT_QPA_PLATFORM"] = "offscreen"
import av
from audio_engine import Source
files = sorted(glob.glob(os.path.join(os.environ["TEMP"], "aura_*", "Music", "*", "*", "*.*")))[-3:]
for f in files:
    s = Source({"path": f}, 48000)
    print(os.path.basename(f), "dur", s.duration)
    s.read(4096)
    s.seek(2.5)
    a = s.read(2048)
    print("  after seek pos", round(s.pos, 3), "len", len(a))
    total = 0
    while True:
        b = s.read(4096)
        if len(b) == 0: break
        total += len(b)
    print("  remaining secs", round(total / 48000, 3))
    s.close()

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QEventLoop
from audio_engine import AudioEngine
app = QApplication([])
e = AudioEngine()
e.set_muted(True)
e.queue_next(None)
def pump(sec):
    end = time.time() + sec
    while time.time() < end:
        app.processEvents(QEventLoop.AllEvents, 20); time.sleep(0.01)
for f in files:
    e.play({"path": f}); pump(0.5)
    print(os.path.basename(f), "pos", round(e.position(), 2))
    e.seek(2.5); pump(0.5)
    print("  after seek+0.5s", round(e.position(), 2), e.state)
e.shutdown()
