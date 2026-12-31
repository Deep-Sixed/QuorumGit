"""POSIX (macOS / Linux) feasibility experiments for dispatcher recovery hardening.
Disposable processes only; everything started here is terminated before exit."""
import ctypes, os, platform, signal, subprocess, sys, tempfile, time

PY = sys.executable
HERE = os.path.dirname(os.path.abspath(__file__))
STARTED: list[int] = []


def sh(*argv):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=20).stdout.strip()
    except Exception as exc:                                   # noqa: BLE001
        return f"<{type(exc).__name__}>"


def state(pid):
    """'R' running, 'Z' zombie, '-' gone (ps works on both macOS and Linux)."""
    out = sh("ps", "-o", "stat=", "-p", str(pid))
    if not out or out.startswith("<"):
        return "-"
    return "Z" if out.strip().startswith("Z") else "R"


def alive(pid):
    return state(pid) == "R"


def wait_gone(pids, timeout):
    end = time.time() + timeout
    while time.time() < end and any(alive(p) for p in pids):
        time.sleep(0.05)
    return {p: alive(p) for p in pids}


def launch(probe, deadline_in=120.0, run_for="300", extra=()):
    d = tempfile.mkdtemp(prefix="qgexp-")
    out, rep = f"{d}/pids", f"{d}/report"
    driver = f'''
import os, subprocess, sys, time
r, w = os.pipe(); os.set_inheritable(r, True)
p = subprocess.Popen([{PY!r}, {HERE + "/posix_shim.py"!r}, str(r), str(time.time() + {deadline_in}), {rep!r}, {probe!r}, "--",
                      {PY!r}, {HERE + "/posix_workload.py"!r}, {out!r}, {run_for!r}, *{list(extra)!r}],
                     pass_fds=[r], start_new_session=True, stderr=open({d!r} + "/shim.err", "w"))
open({d!r} + "/shim.pid", "w").write(str(p.pid))
time.sleep(300)
'''
    drv = subprocess.Popen([PY, "-c", driver])
    end = time.time() + 20
    while not os.path.exists(out) and time.time() < end:
        time.sleep(0.05)
    time.sleep(0.5)
    leader, same, daemon = map(int, open(out).read().split())
    x = dict(drv=drv, shim=int(open(d + "/shim.pid").read()), leader=leader, same=same, daemon=daemon, rep=rep, d=d)
    STARTED.extend([drv.pid, x["shim"], leader, same, daemon])
    return x


def report_of(x):
    try:
        return open(x["rep"]).read().strip()
    except OSError:
        return "<no report>"


def cleanup(x):
    if x["drv"].poll() is None:
        x["drv"].kill()
    x["drv"].wait()
    for k in ("shim", "leader", "same", "daemon"):
        if alive(x[k]):
            try:
                os.kill(x[k], signal.SIGKILL)
            except ProcessLookupError:
                pass


def info(pid):
    return sh("ps", "-o", "pid=,ppid=,pgid=,stat=", "-p", str(pid))


print("== M0 environment")
print("platform:", platform.platform(), "| python:", sys.version.split()[0])
print("uname:", " ".join(os.uname()[:3]))
if sys.platform == "darwin":
    print("mac_ver:", platform.mac_ver()[0])
    print("kern.boottime:", sh("sysctl", "-n", "kern.boottime"))
    print("kern.bootsessionuuid present:", len(sh("sysctl", "-n", "kern.bootsessionuuid")) >= 32)
    print("kern.maxproc:", sh("sysctl", "-n", "kern.maxproc"))
    print("IOPlatformUUID present:", "IOPlatformUUID" in sh("ioreg", "-rd1", "-c", "IOPlatformExpertDevice"))
else:
    print("boot_id present:", os.path.exists("/proc/sys/kernel/random/boot_id"),
          "| pid_max:", open("/proc/sys/kernel/pid_max").read().strip())
print("os.waitid available:", hasattr(os, "waitid"), "| os.WNOWAIT:", getattr(os, "WNOWAIT", None),
      "| os.pidfd_open:", hasattr(os, "pidfd_open"))
PROBES = [p for p in ("waitid", "ctypes", "killpg") if p != "waitid" or hasattr(os, "waitid")]
print("probes to try:", PROBES)

print("\n== M3 group ownership")
x = launch(PROBES[0])
print("shim   :", info(x["shim"])); print("leader :", info(x["leader"]))
print("same   :", info(x["same"])); print("daemon :", info(x["daemon"]))
print("leader is its own group leader:", os.getpgid(x["leader"]) == x["leader"],
      "| leader's parent is the shim:", info(x["leader"]).split()[1] == str(x["shim"]),
      "| same-group child in leader's group:", os.getpgid(x["same"]) == x["leader"],
      "| daemonized grandchild left the group:", os.getpgid(x["daemon"]) != x["leader"],
      "| daemonized parent pid:", info(x["daemon"]).split()[1])
cleanup(x)

print("\n== M1 lifeline closure (dispatcher SIGKILLed)")
for probe in PROBES:
    x = launch(probe); t = time.time(); x["drv"].send_signal(signal.SIGKILL)
    s = wait_gone([x["shim"], x["leader"], x["same"]], 8)
    print(f"probe={probe}: after {time.time() - t:.2f}s shim/leader/same alive={list(s.values())} | "
          f"daemonized (escaped) alive={alive(x['daemon'])} | report: {report_of(x)}")
    cleanup(x)

print("\n== M1b worker ignores SIGTERM")
x = launch(PROBES[0], extra=["ignore_term"]); t = time.time(); x["drv"].send_signal(signal.SIGKILL)
s = wait_gone([x["shim"], x["leader"], x["same"]], 8)
print(f"after {time.time() - t:.2f}s alive={list(s.values())} | report: {report_of(x)}"); cleanup(x)

print("\n== M2 deadline enforcement (dispatcher frozen with SIGSTOP, lifeline open)")
x = launch(PROBES[0], deadline_in=3.0); x["drv"].send_signal(signal.SIGSTOP); t = time.time()
s = wait_gone([x["shim"], x["leader"], x["same"]], 10)
print(f"after {time.time() - t:.2f}s alive={list(s.values())} | report: {report_of(x)}")
x["drv"].send_signal(signal.SIGCONT); cleanup(x)

print("\n== M4 delayed reaping")
# (a) leader exits while a same-group child still runs; the parent (us) has not reaped it.
r, w = os.pipe()
leader = os.fork()
if leader == 0:
    os.setpgid(0, 0)
    kid = subprocess.Popen([PY, "-c", "import time; time.sleep(300)", "QG-EXP-M4-KID"])
    os.write(w, str(kid.pid).encode()); os._exit(0)
kid = int(os.read(r, 32)); STARTED.append(kid); time.sleep(0.5)
def probe_all(tag):
    res = {}
    for name, fn in (("kill(leader,0)", lambda: os.kill(leader, 0)), ("killpg(leader,0)", lambda: os.killpg(leader, 0))):
        try:
            fn(); res[name] = "ok"
        except OSError as exc:
            res[name] = type(exc).__name__
    if hasattr(os, "waitid"):
        res["os.waitid(WNOWAIT|WNOHANG)"] = "exited" if os.waitid(os.P_PID, leader, os.WEXITED | os.WNOWAIT | os.WNOHANG) else "running"
    try:
        libc = ctypes.CDLL(None, use_errno=True); buf = ctypes.create_string_buffer(256)
        wnowait = getattr(os, "WNOWAIT", 0x20 if sys.platform == "darwin" else 0x01000000)
        rc = libc.waitid(1, leader, buf, os.WEXITED | os.WNOHANG | wnowait)
        off = 12 if sys.platform == "darwin" else 16
        res["ctypes waitid"] = f"rc={rc} si_pid_matches={int.from_bytes(buf.raw[off:off + 4], sys.byteorder, signed=True) == leader}"
    except Exception as exc:                                    # noqa: BLE001
        res["ctypes waitid"] = type(exc).__name__
    print(f"{tag}: leader state={state(leader)} kid alive={alive(kid)} | {res}")
probe_all("(a) leader exited, unreaped, kid still running")
os.killpg(leader, signal.SIGKILL); time.sleep(0.5)
probe_all("(b) after SIGKILL to the group (leader still unreaped): zombie-only group")

print("\n== M4c PID stays pinned while the zombie is unreaped (bounded)")
def cycle(target, limit, seconds):
    n, t0, hit = 0, time.time(), False
    while n < limit and time.time() - t0 < seconds:
        pid = os.fork(); n += 1
        if pid == 0:
            os._exit(0)
        os.waitpid(pid, 0)
        if pid == target:
            hit = True; break
    return n, round(time.time() - t0, 1), hit
n, secs, hit = cycle(leader, 110000, 90)
print(f"zombie held: {n} forks in {secs}s; PID {leader} handed to another process: {hit}")
os.waitpid(leader, 0)
n, secs, hit = cycle(leader, 110000, 90)
print(f"after reaping: {n} forks in {secs}s; PID {leader} reused: {hit}")

print("\n== M5 can an escaped descendant be found for REPORTING?")
env = {**os.environ, "QG_EXP_INVOCATION": "marker-7f3a9c"}
p = subprocess.Popen([PY, "-c", "import time; time.sleep(60)", "QG-EXP-M5"], env=env, start_new_session=True)
STARTED.append(p.pid); time.sleep(0.3)
print("ps -E shows the environment marker (same user):", "QG_EXP_INVOCATION=marker-7f3a9c" in sh("ps", "-wwwE", "-p", str(p.pid)))
if sys.platform != "darwin":
    try:
        print("/proc/<pid>/environ shows the marker:", b"QG_EXP_INVOCATION=marker-7f3a9c" in open(f"/proc/{p.pid}/environ", "rb").read())
    except OSError as exc:
        print("/proc environ:", type(exc).__name__)
print("ps lstart (start-time resolution):", sh("ps", "-o", "lstart=", "-p", str(p.pid)))
p.kill(); p.wait()

if hasattr(os, "pidfd_open"):
    print("\n== L1 Linux: process-group signal through a pidfd")
    q = subprocess.Popen([PY, "-c", "import time; time.sleep(60)"], start_new_session=True); STARTED.append(q.pid)
    fd = os.pidfd_open(q.pid)
    try:
        signal.pidfd_send_signal(fd, signal.SIGTERM, None, 1 << 2); print("PIDFD_SIGNAL_PROCESS_GROUP accepted")
    except OSError as exc:
        import errno; print("PIDFD_SIGNAL_PROCESS_GROUP ->", errno.errorcode.get(exc.errno, exc.errno))
    q.kill(); q.wait()

print("\n== cleanup evidence")
left = [pid for pid in set(STARTED) if alive(pid)]
for pid in left:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
time.sleep(0.5)
print("experiment processes still alive before final sweep:", left)
print("experiment processes alive after final sweep:", [pid for pid in set(STARTED) if alive(pid)])
print("stray experiment processes in ps:", [l for l in sh("ps", "-axo", "pid=,command=").splitlines() if "QG-EXP-" in l])
