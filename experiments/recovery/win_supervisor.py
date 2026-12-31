"""Windows feasibility prototype: a supervisor that puts itself in a kill-on-close job. Experiment only.
usage: win_supervisor.py <dir> <mode>     mode: normal | leak-handle
stdin is the lifeline held by the 'dispatcher'; end-of-file means it is gone."""
import json, os, subprocess, sys, time
import win_api as w

d, mode = sys.argv[1], sys.argv[2]
rep = {"pid": os.getpid(), "mode": mode}
me = w.k32.GetCurrentProcess()
rep["creation_time"] = w.creation_time(me)
rep["already_in_a_job_before_assignment"] = w.in_job(me)
job, e = w.kill_on_close_job()
rep["job_created"] = bool(job); rep["job_error"] = e
ok = bool(w.k32.AssignProcessToJobObject(job, me)) if job else False
rep["assigned_self"] = ok; rep["assign_error"] = 0 if ok else w.err()
rep["self_in_new_job"] = w.in_job(me, job) if job else None
if mode == "leak-handle" and job:
    rep["job_handle_made_inheritable"] = bool(w.k32.SetHandleInformation(job, w.HANDLE_FLAG_INHERIT, w.HANDLE_FLAG_INHERIT))
pids = os.path.join(d, "pids.json")
subprocess.Popen([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "win_workload.py"), pids],
                 stdin=subprocess.DEVNULL, close_fds=(mode != "leak-handle"))
end = time.time() + 30
while not os.path.exists(pids) and time.time() < end:
    time.sleep(0.05)
info = json.load(open(pids))
rep["workload"] = info
members = {}
for name in ("leader", "child", "detached", "breakaway"):
    pid = info.get(name)
    if isinstance(pid, int):
        h = w.open_process(pid, w.PROCESS_QUERY_LIMITED_INFORMATION)
        members[name] = w.in_job(h, job) if h else f"open failed {w.err()}"
        if h:
            w.k32.CloseHandle(h)
rep["in_job"] = members
tmp = os.path.join(d, "supervisor.json.tmp")
json.dump(rep, open(tmp, "w"))
os.replace(tmp, os.path.join(d, "supervisor.json"))
sys.stdin.buffer.read()            # blocks until the dispatcher's end of the pipe closes
os._exit(0)                        # the only job handle closes with this process
