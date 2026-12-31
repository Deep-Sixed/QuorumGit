# Recovery feasibility experiments (scratch)

Throwaway experiments for dispatcher crash-recovery hardening. They are not
QuorumGit code, are never imported by it, and this branch is never merged.

- `exp_posix.py` (macOS, Linux): supervisor lifeline, deadline, group ownership,
  delayed reaping, bounded PID-pinning check, reporting of escaped descendants.
- `exp_windows.py`: job membership, kill-on-close, handle inheritance,
  nesting, handle-bound termination, bounded PID-pinning check.

Every process an experiment starts carries a `QG-EXP-` marker or is tracked by
PID or handle, and is terminated before the script exits. PID-cycling loops are
bounded by count and time and run only on isolated CI runners.

## Results

`results/` holds the unedited output of every job of
[run 53012983332](https://github.com/Deep-Sixed/QuorumGit/actions/runs/53012983332)
(commit e2ce326): platform versions, each experiment's findings, and the
script's own cleanup check. Workflow artifacts expire; these files do not.
