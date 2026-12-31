"""Disposable worker: a same-group child and a daemonized (setsid, double-fork) grandchild."""
import os, signal, subprocess, sys, time
out, run_for = sys.argv[1], float(sys.argv[2])
if "ignore_term" in sys.argv:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
same = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)", "QG-EXP-SAMEGROUP"])
r, w = os.pipe()
if os.fork() == 0:
    os.setsid()
    d = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)", "QG-EXP-DAEMONIZED"],
                         start_new_session=True, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.write(w, str(d.pid).encode()); os._exit(0)
os.wait(); daemon = int(os.read(r, 32))
with open(out + ".tmp", "w") as fh:
    fh.write(f"{os.getpid()} {same.pid} {daemon}")
os.replace(out + ".tmp", out)
time.sleep(run_for)
