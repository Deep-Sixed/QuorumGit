"""Disposable Windows worker tree. Experiment only."""
import json, os, subprocess, sys, time
out = sys.argv[1]
sleeper = [sys.executable, "-c", "import time; time.sleep(300)"]
info = {"leader": os.getpid()}
info["child"] = subprocess.Popen(sleeper + ["QG-EXP-CHILD"]).pid
DETACHED_PROCESS, CREATE_NEW_PROCESS_GROUP, CREATE_BREAKAWAY_FROM_JOB = 0x8, 0x200, 0x01000000
info["detached"] = subprocess.Popen(sleeper + ["QG-EXP-DETACHED"], creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid
try:
    info["breakaway"] = subprocess.Popen(sleeper + ["QG-EXP-BREAKAWAY"], creationflags=CREATE_BREAKAWAY_FROM_JOB,
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid
except OSError as exc:
    info["breakaway"] = f"refused: winerror {getattr(exc, 'winerror', None)}"
json.dump(info, open(out + ".tmp", "w"))
os.replace(out + ".tmp", out)
time.sleep(300)
