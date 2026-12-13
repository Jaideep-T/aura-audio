import os, sys, time, glob
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QEventLoop
from audio_engine import AudioEngine
files = sorted(glob.glob(os.path.join(os.environ["TEMP"], "aura_*", "Music", "*", "*", "*.*")))[-3:]
app = QApplication([])
e = AudioEngine()
e.set_muted(True)
e.set_crossfade(1.5)
queue = list(files[1:])
log = []
e.nextNeeded.connect(lambda: e.queue_next({"path": queue.pop(0)} if queue else None))
e.trackStarted.connect(lambda it: log.append((round(time.time() - t0, 2), os.path.basename(it["path"]))))
e.playbackFinished.connect(lambda: log.append((round(time.time() - t0, 2), "FINISHED")))
t0 = time.time()
e.play({"path": files[0]})
end = time.time() + 12
while time.time() < end and not any(x[1] == "FINISHED" for x in log):
    app.processEvents(QEventLoop.AllEvents, 20); time.sleep(0.01)
print(log)
e.shutdown()
