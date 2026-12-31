"""Scratch probe for finding F10: does adapters.kill_group report a process
group as contained while a member it may not signal is still running?

Usage: python partial_group_kill.py <path to a QuorumGit src directory>

The "agent" is a disposable child of this script in its own session. It starts
`sleep 20` as root through passwordless sudo, in its own process group, and
then sleeps. Only processes this script starts are involved; the root-owned
`sleep 20` is left to end by itself and nothing is signalled by number.
Exit status: 0 always; the RESULT line carries the answer.
"""
import os, platform, subprocess, sys, time

sys.path.insert(0, sys.argv[1])
from quorumgit import adapters  # noqa: E402

AGENT = (
    "import subprocess, time\n"
    "out = subprocess.run(['sudo', '-n', 'sh', '-c', 'sleep 20 >/dev/null 2>&1 & echo $!'],\n"
    "    stdin=subprocess.DEVNULL, capture_output=True, text=True).stdout\n"
    "print(out.strip() or 0, flush=True)\n"
    "time.sleep(600)\n")


def describe(pid):
    out = subprocess.run(["ps", "-o", "pid=,pgid=,user=,stat=,command=", "-p", str(pid)],
                         capture_output=True, text=True).stdout.strip()
    return out or "(gone)"


print(f"{platform.system()} {platform.release()} | Python {platform.python_version()} | uid {os.getuid()}")
print("source under test:", sys.argv[1])
if subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode != 0:
    print("RESULT: not run (no passwordless sudo)")
    sys.exit(0)
agent = subprocess.Popen([sys.executable, "-c", AGENT], start_new_session=True,
                         stdout=subprocess.PIPE, text=True)
helper = int(agent.stdout.readline())
time.sleep(0.5)
print("agent pid = process group:", agent.pid)
print("helper before:", describe(helper))
try:
    in_group = helper > 0 and os.getpgid(helper) == agent.pid
except OSError:
    in_group = False
if not in_group:
    agent.kill(); agent.wait()
    print("RESULT: not run (sudo did not leave its command in the agent's process group)")
    sys.exit(0)
if hasattr(adapters, "GROUP_EXIT_SECONDS"):
    adapters.GROUP_EXIT_SECONDS = 2.0
began = time.monotonic()
contained = adapters.kill_group(agent)
print(f"kill_group returned {contained} after {time.monotonic() - began:.2f}s; agent returncode {agent.returncode}")
print("helper after: ", describe(helper))
try:
    os.kill(helper, 0)
    running = "signalable"
except PermissionError:
    running = "running, and not this user's to signal"
except ProcessLookupError:
    running = "gone"
print("helper is:", running)
if running == "gone":
    print("RESULT: inconclusive (the helper ended)")
elif contained:
    print("RESULT: DEFECT - containment reported while a group member is still running")
else:
    print("RESULT: correct - not reported as contained; the survivor is left for the owner")
