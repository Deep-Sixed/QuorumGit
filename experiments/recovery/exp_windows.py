"""Windows feasibility experiments for dispatcher recovery hardening.
Disposable processes only; everything started here is terminated before exit."""
import json, os, platform, subprocess, sys, tempfile, time, traceback
import win_api as w

PY = sys.executable
HERE = os.path.dirname(os.path.abspath(__file__))
HELD: dict[int, object] = {}          # pid -> observation handle for every experiment process


def hold(pid):
    if isinstance(pid, int) and pid not in HELD:
        h = w.open_process(pid)
        if h:
            HELD[pid] = h
    return HELD.get(pid) if isinstance(pid, int) else None


def is_alive(pid):
    h = HELD.get(pid)
    return bool(h) and not w.exited(h)


def wait_dead(pids, seconds):
    end = time.time() + seconds
    while time.time() < end and any(is_alive(p) for p in pids):
        time.sleep(0.1)
    return {p: is_alive(p) for p in pids}


def terminate_held(pids):
    for p in pids:
        h = HELD.get(p)
        if h and not w.exited(h):
            w.k32.TerminateProcess(h, 1)


def start_tree(mode):
    d = tempfile.mkdtemp(prefix="qgexp-")
    driver = (
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([{PY!r}, {os.path.join(HERE, 'win_supervisor.py')!r}, {d!r}, {mode!r}], stdin=subprocess.PIPE)\n"
        "time.sleep(300)\n"
    )
    disp = subprocess.Popen([PY, "-c", driver])
    rep_path = os.path.join(d, "supervisor.json")
    end = time.time() + 60
    while not os.path.exists(rep_path) and time.time() < end:
        time.sleep(0.1)
    rep = json.load(open(rep_path))
    names = {"supervisor": rep["pid"]}
    for k in ("leader", "child", "detached", "breakaway"):
        if isinstance(rep["workload"].get(k), int):
            names[k] = rep["workload"][k]
    for pid in names.values():
        hold(pid)
    return disp, rep, names


def section(title, fn):
    print(f"\n== {title}", flush=True)
    try:
        fn()
    except Exception:                                           # noqa: BLE001
        traceback.print_exc(file=sys.stdout)
    sys.stdout.flush()


def e0():
    print("platform:", platform.platform(), "| python:", sys.version.split()[0], "| win32_ver:", platform.win32_ver()[:2])
    print("this process already in a job (runner):", w.in_job(w.k32.GetCurrentProcess()))


def e1():
    disp, rep, names = start_tree("normal")
    print("supervisor report:", {k: rep[k] for k in ("already_in_a_job_before_assignment", "job_created",
                                                     "assigned_self", "assign_error", "self_in_new_job")})
    print("workload:", rep["workload"])
    print("members of the supervisor's job:", rep["in_job"])
    print("-- W2: kill the dispatcher (lifeline closes); supervisor exits; the only job handle closes")
    t = time.time(); disp.kill(); disp.wait()
    res = wait_dead(list(names.values()), 20)
    print(f"alive after {time.time() - t:.1f}s:", {k: res[p] for k, p in names.items()})
    terminate_held(names.values())


def e3():
    disp, rep, names = start_tree("normal")
    sup = names["supervisor"]; h = HELD[sup]
    same = w.creation_time(h) == rep["creation_time"]
    print("handle-bound check: creation time read through the handle equals the supervisor's own:", same)
    print("TerminateProcess(handle):", bool(w.k32.TerminateProcess(h, 1)) if same else "skipped")
    t = time.time(); res = wait_dead(list(names.values()), 20)
    print(f"alive after {time.time() - t:.1f}s (supervisor killed, dispatcher still alive):", {k: res[p] for k, p in names.items()})
    disp.kill(); disp.wait(); terminate_held(names.values())


def e4():
    disp, rep, names = start_tree("leak-handle")
    print("job handle made inheritable:", rep.get("job_handle_made_inheritable"), "| members:", rep["in_job"])
    w.k32.TerminateProcess(HELD[names["supervisor"]], 1)
    res = wait_dead(list(names.values()), 10)
    print("alive 10s after the supervisor was killed (a leaked job handle keeps the job open):",
          {k: res[p] for k, p in names.items()})
    disp.kill(); disp.wait(); terminate_held(names.values())
    res = wait_dead(list(names.values()), 10)
    print("alive after cleanup through held handles:", {k: res[p] for k, p in names.items()})


def spawn_cycle(target, limit, seconds, keep_if_match=False):
    n, t0 = 0, time.time()
    while n < limit and time.time() - t0 < seconds:
        q = subprocess.Popen(["ping", "-n", "30", "127.0.0.1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        n += 1
        if q.pid == target:
            if keep_if_match:
                return n, round(time.time() - t0, 1), q
            q.kill(); q.wait(); q._handle.Close()
            return n, round(time.time() - t0, 1), True
        q.kill(); q.wait(); q._handle.Close()
    return n, round(time.time() - t0, 1), None


def e5():
    p = subprocess.Popen([PY, "-c", "pass"]); p.wait(); target = p.pid
    n, secs, hit = spawn_cycle(target, 3000, 60)
    print(f"handle held on exited process {target}: {n} spawns in {secs}s; PID handed to another process: {bool(hit)}")
    p._handle.Close()
    n, secs, hit = spawn_cycle(target, 3000, 60)
    print(f"after closing the handle: {n} spawns in {secs}s; PID reused: {bool(hit)}")


def parent_pid(pid):
    ps = ["powershell", "-NoProfile", "-Command", f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').ParentProcessId"]
    return subprocess.run(ps, capture_output=True, text=True).stdout.strip()


def e7():
    # A spawns C (detached, long-lived) and exits; no handle to A is kept, so A's PID is free.
    # Nothing else is started between freeing A's PID and the spawn cycle, so a helper
    # process (PowerShell, the WMI provider host) cannot take the number first.
    code = ("import subprocess, sys\n"
            "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)', 'QG-EXP-ORPHAN'],"
            " creationflags=0x8 | 0x200, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "print(c.pid)\n")
    for attempt in (1, 2, 3):
        a = subprocess.Popen([PY, "-c", code], stdout=subprocess.PIPE, text=True)
        c_pid = int(a.stdout.read().strip()); a.wait(); a_pid = a.pid; a.stdout.close(); a._handle.Close()
        hold(c_pid)
        n, secs, b = spawn_cycle(a_pid, 6000, 120, keep_if_match=True)
        if b is None:
            print(f"attempt {attempt}: INCONCLUSIVE: PID {a_pid} was not reused within {n} spawns / {secs}s")
            terminate_held([c_pid])
            continue
        hold(b.pid)
        print(f"attempt {attempt}: PID {a_pid} reused by an unrelated process B after {n} spawns / {secs}s; C alive: {is_alive(c_pid)}")
        print("orphan C:", c_pid, "| C's recorded parent PID:", parent_pid(c_pid), "| A was:", a_pid, "| B is:", b.pid)
        print("creation times (100ns ticks): C =", w.creation_time(HELD[c_pid]), "| B =", w.creation_time(HELD[b.pid]),
              "| C created before its apparent parent B:", w.creation_time(HELD[c_pid]) < w.creation_time(HELD[b.pid]))
        out = subprocess.run(["taskkill", "/F", "/T", "/PID", str(b.pid)], capture_output=True, text=True)
        print("taskkill /F /T on the unrelated process B:", (out.stdout + out.stderr).strip().replace("\r\n", " | ")[:400])
        time.sleep(2)
        print("C (whose recorded parent PID was recycled) alive after taskkill /T on B:", is_alive(c_pid))
        if b.poll() is None:
            b.kill()
        terminate_held([c_pid])
        break


def final():
    terminate_held(list(HELD))
    res = wait_dead(list(HELD), 10)
    print("experiment processes still alive:", [p for p, a in res.items() if a])
    out = subprocess.run(["powershell", "-NoProfile", "-Command",
                          "(Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*QG-EXP-*' -and $_.Name -ne 'powershell.exe' } | Measure-Object).Count"],
                         capture_output=True, text=True)
    print("processes with an experiment marker on their command line:", out.stdout.strip())


section("W0 environment / W6 nesting", e0)
section("W1 job membership and W2 kill-on-close through the lifeline", e1)
section("W3/W5 handle-bound termination of the supervisor", e3)
section("W4 non-inheritance: what a leaked job handle does", e4)
section("W5b PID is pinned while a handle is open (bounded)", e5)
section("W7 does taskkill /T follow a recycled parent PID? (bounded)", e7)
section("cleanup evidence", final)
