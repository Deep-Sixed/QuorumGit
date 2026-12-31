"""quorumgit command-line interface.

Exit codes: 0 success, 1 refused/violation/error, 2 usage error.
Agent identity comes from --agent or the QUORUMGIT_AGENT environment variable.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys

from . import (
    __version__,
    adapters,
    audit,
    capabilities,
    config,
    dispatcher,
    gate,
    git_objects,
    handoff,
    mcp,
    mcp_http,
    registry,
    rooms,
    store,
    trees,
    work,
)


def _agent(args, cfg) -> str:
    agent = getattr(args, "agent", None) or cfg.agent
    if not agent:
        raise SystemExit(
            "Agent identity required: pass --agent or set QUORUMGIT_AGENT."
        )
    return agent


# ------------------------------------------------------------ store commands


def cmd_init(args, cfg) -> int:
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    cfg.worktrees_dir.mkdir(parents=True, exist_ok=True)
    uri = store.ensure_running(cfg)
    store.provision_extensions(uri)
    applied = store.migrate(uri)
    store.verify_contract(uri)
    print(f"store: {uri}")
    print(f"migrations applied: {applied or 'none (up to date)'}")
    print("contract: ok")
    return 0


def cmd_status(args, cfg) -> int:
    info = store.instance_status(cfg)

    if info.get("running") is False:
        print("running: false")
        return 1
    uri = info["uri"]
    print(f"uri: {uri}")
    try:
        store.verify_contract(uri)
        print("contract: ok")
    except store.StoreError as exc:
        print(f"contract: VIOLATED — {exc}")
        return 1
    with store.session(cfg) as conn:
        for table in ("repositories", "agents", "tasks", "claims", "handoffs"):
            row = conn.execute(f"SELECT count(*) FROM {table}").fetchone()
            assert row is not None
            print(f"{table}: {row[0]}")
    return 0


def cmd_destroy(args, cfg) -> int:
    if not args.yes:
        print("Refusing to destroy without --yes.", file=sys.stderr)
        return 1
    store.destroy(cfg)
    print("store destroyed.")
    return 0


def cmd_doctor(args, cfg) -> int:
    """Inspect and optionally reconcile worktree drift and stuck ref updates."""
    with store.session(cfg) as conn:
        findings = trees.doctor_worktrees(conn, repair=args.repair)
        ref_findings = gate.doctor_ref_updates(conn, repair=args.repair)
        if args.repair:
            conn.commit()
    unresolved = False

    def state_of(finding: dict) -> str:
        nonlocal unresolved
        if finding.get("error"):
            unresolved = True
            prefix = "repair failed" if args.repair else "unresolvable"
            return f"{prefix}: {finding['error']}"
        if finding.get("repaired"):
            return "repaired"
        unresolved = True
        return "detected"

    for finding in findings:
        print(
            f"worktree {finding['worktree_id']} claim {finding['claim_id']}: "
            f"{finding['issue']} — {state_of(finding)} — {finding['path']}"
        )
    for finding in ref_findings:
        outcome = f" (git {finding['outcome']})" if finding.get("outcome") else ""
        print(
            f"ref update {finding['ref_update_id']} {finding['repository']} "
            f"{finding['refname']}: {finding['issue']}{outcome} — {state_of(finding)}"
        )
    if not findings:
        print("worktrees: ok")
    if not ref_findings:
        print("ref updates: ok")
    if not unresolved:
        if args.repair and (findings or ref_findings):
            print("worktrees: reconciled")
        return 0
    if not args.repair:
        print("re-run with `quorumgit doctor --repair` to reconcile safe cases.")
    return 1


# --------------------------------------------------------- registry commands


def cmd_repo_add(args, cfg) -> int:
    with store.session(cfg) as conn:
        repo_id = registry.add_repository(
            conn,
            args.name,
            args.path,
            protected_refs=args.protected_ref,
            protected_paths=args.protected_path,
        )
        conn.commit()
    print(f"repository {args.name} registered (id {repo_id}).")
    return 0


def cmd_repo_list(args, cfg) -> int:
    with store.session(cfg) as conn:
        for repo in registry.list_repositories(conn):
            refs = ",".join(repo["protected_refs"]) or "-"
            print(f"{repo['id']}\t{repo['name']}\t{repo['path']}\tprotected:{refs}")
    return 0


def _approver_count(agents: list[dict], policy: dict) -> int:
    return sum(1 for agent in agents if agent["role"] in policy["roles"])


def _describe_threshold(policy: dict, approvers: int) -> str:
    if not policy["quorum"]:
        return str(policy["threshold"])
    return (
        "2/3 + 1 of the agents eligible to approve each operation, at least "
        f"{policy['threshold']} ({approvers} agent(s) hold an approving role; "
        f"{gate.quorum_threshold(approvers)} of {approvers} before exclusions)"
    )


def _describe_policy(policy: dict, approvers: int) -> str:
    return (
        f"threshold {_describe_threshold(policy, approvers)}; roles "
        f"{', '.join(policy['roles']) or 'none'}; requester may vote: "
        f"{'yes' if policy['requester_may_vote'] else 'no'}"
    )


def cmd_repo_policy(args, cfg) -> int:
    with store.session(cfg) as conn:
        changing = (
            args.threshold is not None
            or args.role
            or args.requester_may_vote is not None
            or args.quorum is not None
            or args.inherit
        )
        if changing:
            registry.set_approval_policy(
                conn,
                args.name,
                actor=getattr(args, "agent", None) or cfg.agent,
                threshold=args.threshold,
                roles=args.role or None,
                requester_may_vote=args.requester_may_vote,
                quorum=args.quorum,
                operation_type=args.operation,
                inherit=args.inherit,
            )
            conn.commit()
        repo = registry.get_repository(conn, args.name)
        default = registry.approval_policy(conn, repo["id"])
        overridden = registry.operation_policy_overrides(conn, repo["id"])
        effective = {
            operation_type: registry.approval_policy(conn, repo["id"], operation_type)
            for operation_type in registry.OPERATION_TYPES
        }
        agents = registry.list_agents(conn)
    print(f"repository: {args.name}")
    if args.operation is not None:
        state = "override" if args.operation in overridden else "inherits default"
        policy = effective[args.operation]
        print(
            f"{args.operation} ({state}): "
            f"{_describe_policy(policy, _approver_count(agents, policy))}"
        )
        return 0
    approvers = _approver_count(agents, default)
    print(f"approval threshold: {_describe_threshold(default, approvers)}")
    print(f"approving roles: {', '.join(default['roles'])}")
    print(f"requester may vote: {'yes' if default['requester_may_vote'] else 'no'}")
    if overridden:
        print("per-operation overrides:")
        for operation_type in overridden:
            policy = effective[operation_type]
            print(
                f"  {operation_type}: "
                f"{_describe_policy(policy, _approver_count(agents, policy))}"
            )
    else:
        print("per-operation overrides: none")
    with store.session(cfg) as conn:
        repo = registry.get_repository(conn, args.name)
    print(f"protected refs: {', '.join(repo['protected_refs']) or '-'}")
    print(f"protected paths: {', '.join(repo['protected_paths']) or '-'}")
    print(f"allowed ref namespaces: {', '.join(repo['allowed_ref_namespaces']) or '-'}")
    return 0


def cmd_repo_protect_ref(args, cfg) -> int:
    with store.session(cfg) as conn:
        refs = registry.set_protected_ref(
            conn,
            args.name,
            args.ref,
            actor=getattr(args, "agent", None) or cfg.agent,
            remove=args.remove,
        )
        conn.commit()
    print(f"protected refs for {args.name}: {', '.join(refs) or '-'}")
    return 0


def cmd_repo_protect_path(args, cfg) -> int:
    with store.session(cfg) as conn:
        globs = registry.set_protected_path(
            conn,
            args.name,
            args.glob,
            actor=getattr(args, "agent", None) or cfg.agent,
            remove=args.remove,
        )
        conn.commit()
    print(f"protected paths for {args.name}: {', '.join(globs) or '-'}")
    return 0


def cmd_repo_allow_ref(args, cfg) -> int:
    with store.session(cfg) as conn:
        prefixes = registry.set_allowed_ref_namespace(
            conn,
            args.name,
            args.prefix,
            actor=getattr(args, "agent", None) or cfg.agent,
            remove=args.remove,
        )
        conn.commit()
    print(f"allowed ref namespaces for {args.name}: {', '.join(prefixes) or '-'}")
    return 0


def cmd_agent_add(args, cfg) -> int:
    with store.session(cfg) as conn:
        agent_id = registry.add_agent(
            conn,
            args.name,
            role=args.role,
            actor=getattr(args, "agent", None) or cfg.agent,
        )
        conn.commit()
    print(f"agent {args.name} registered as {args.role} (id {agent_id}).")
    return 0


def cmd_agent_role(args, cfg) -> int:
    with store.session(cfg) as conn:
        registry.set_agent_role(
            conn,
            args.name,
            args.role,
            actor=getattr(args, "agent", None) or cfg.agent,
        )
        conn.commit()
    print(f"agent {args.name} is now a {args.role}.")
    return 0


def cmd_agent_list(args, cfg) -> int:
    with store.session(cfg) as conn:
        for agent in registry.list_agents(conn):
            print(f"{agent['id']}\t{agent['name']}\t{agent['role']}")
    return 0


# ------------------------------------------------------------- work commands


def cmd_task_add(args, cfg) -> int:
    with store.session(cfg) as conn:
        task_id = work.create_task(conn, args.repo, args.title, args.objective)
        conn.commit()
    print(f"task {task_id} created.")
    return 0


def cmd_task_list(args, cfg) -> int:
    with store.session(cfg) as conn:
        for task in work.list_tasks(conn, repository=args.repo):
            print(f"{task['id']}\t{task['repository']}\t{task['status']}\t"
                  f"{task['title']}")
    return 0


def cmd_task_done(args, cfg) -> int:
    agent = _agent(args, cfg)
    with store.session(cfg) as conn:
        claim_id = work.complete_task(conn, args.task_id, agent, note=args.note)
        removed = args.remove_worktree and trees.cleanup_released_worktree(
            conn, claim_id, agent=agent, reason="task_done",
            event_type="worktree.task_done_cleanup",
        )
    print(f"task {args.task_id} done (claim {claim_id} released).")
    if removed:
        print("worktree removed.")
    return 0


def cmd_task_reopen(args, cfg) -> int:
    agent = _agent(args, cfg)
    with store.session(cfg) as conn:
        work.reopen_task(conn, args.task_id, agent, reason=args.reason)
    print(f"task {args.task_id} reopened.")
    return 0


def cmd_claim(args, cfg) -> int:
    agent = _agent(args, cfg)
    with store.session(cfg) as conn:
        takeover_operation = None
        takeover_approval = None
        if args.takeover:
            # Bind the approval to a stable incumbent. claim_task() and every
            # release take this same task lock, closing the stale-holder window.
            work.lock_task(conn, args.task_id)
            holder = work.active_claim_for_task(conn, args.task_id)
            if holder and not holder["expired"]:
                task = work.get_task(conn, args.task_id)
                takeover_operation = {
                    "type": "lease_takeover",
                    "repository": task["repository"],
                    "task_id": args.task_id,
                    "from_claim_id": holder["id"],
                    "from_agent": holder["agent"],
                    "to_agent": agent,
                }
                takeover_approval = gate.approved_instance(
                    conn, takeover_operation, consumer=agent
                )
                if takeover_approval is None:
                    refusal = gate.approval_refusal(
                        conn, takeover_operation, consumer=agent
                    )
                    print(
                        "[quorumgit] REFUSED: lease takeover requires approval.\n"
                        + (f"{refusal}\n" if refusal else "")
                        + "operation hash: "
                        f"{gate.operation_hash(takeover_operation)}\n"
                        "Request/approve it via `quorumgit approve request/vote` "
                        "with operation:\n"
                        f"{json.dumps(takeover_operation, sort_keys=True)}",
                        file=sys.stderr,
                    )
                    conn.commit()  # keep the conflict/audit trail
                    return 1
        try:
            claim_id, classification, _ = work.claim_task(
                conn,
                args.task_id,
                agent,
                branch=args.branch,
                scope_globs=args.scope,
                lease_hours=args.lease_hours,
                override_overlap=args.override_overlap,
                takeover_approved=takeover_operation is not None,
            )
        except work.ClaimRefused as exc:
            # A refused claim is non-destructive: the holder was not released
            # and the approval was not consumed. Commit only the conflict
            # event and audit trail.
            conn.commit()
            print(f"[quorumgit] REFUSED: {exc}", file=sys.stderr)
            return 1
        # The takeover succeeded: consume the approval in the same
        # transaction, so replacement claim + holder release + consumption
        # commit together or not at all.
        if takeover_operation is not None:
            try:
                assert takeover_approval is not None
                gate.consume_approval(
                    conn, takeover_approval["id"], takeover_operation, agent=agent
                )
            except gate.GateError as exc:
                conn.rollback()
                print(f"[quorumgit] REFUSED: {exc}", file=sys.stderr)
                return 1
        wt = None
        if not args.no_worktree:
            wt = trees.continue_or_create_worktree(conn, claim_id, cfg.worktrees_dir)
        conn.commit()
    print(f"claim {claim_id} acquired ({classification}).")
    if wt:
        print(f"worktree: {wt['path']}")
        if wt.get("continued_from_claim_id"):
            print(
                "continued retained worktree of claim "
                f"{wt['continued_from_claim_id']} (uncommitted work preserved)"
            )
        print(f"branch: {wt['branch']}")
    else:
        print(f"branch: {args.branch} (no worktree — work from your own clone "
              f"and push to the hub as {agent})")
    return 0


def cmd_renew(args, cfg) -> int:
    with store.session(cfg) as conn:
        work.renew_claim(conn, args.claim_id, _agent(args, cfg),
                         lease_hours=args.lease_hours)
        conn.commit()
    print(f"claim {args.claim_id} renewed.")
    return 0


def cmd_release(args, cfg) -> int:
    agent = _agent(args, cfg)
    with store.session(cfg) as conn:
        wt = trees.worktree_for_claim(conn, args.claim_id)
        if wt and wt["removed_at"] is None and args.remove_worktree:
            trees.remove_worktree(conn, args.claim_id, agent)
        work.release_claim(conn, args.claim_id, agent, reason=args.reason)
        conn.commit()
    print(f"claim {args.claim_id} released.")
    return 0


def cmd_checkpoint(args, cfg) -> int:
    agent = _agent(args, cfg)
    with store.session(cfg) as conn:
        commit = args.commit
        if not commit:
            wt = trees.active_worktree_for_claim(conn, args.claim_id)
            if wt is None:
                print("No active worktree for this claim; pass --commit <oid>.",
                      file=sys.stderr)
                return 1
            commit = trees.head_commit(wt["path"])
        cp_id = work.add_checkpoint(conn, args.claim_id, agent, commit,
                                    note=args.note)
        commit = work.checkpoint_commit(conn, cp_id)
        conn.commit()
    print(f"checkpoint {cp_id} at {commit}.")
    return 0


# ---------------------------------------------------------- handoff commands


def cmd_handoff_create(args, cfg) -> int:
    agent = _agent(args, cfg)
    with store.session(cfg) as conn:
        # An explicit --last-commit always wins; otherwise continue from the
        # managed worktree's HEAD.
        last_commit = args.last_commit
        if not last_commit:
            wt = trees.active_worktree_for_claim(conn, args.claim_id)
            if wt is None:
                print("Provide --last-commit (no active worktree for this claim).",
                      file=sys.stderr)
                return 1
            last_commit = trees.head_commit(wt["path"])
        record = {
            "completed": args.completed,
            "remaining": args.remaining,
            "last_commit": last_commit,
        }
        if args.files_changed:
            record["files_changed"] = args.files_changed
        if args.blockers:
            record["blockers"] = args.blockers
        if args.validation:
            record["validation"] = args.validation
        handoff_id = handoff.create_handoff(
            conn, args.claim_id, agent, record, to_agent=args.to
        )
        last_commit = handoff.get_handoff(conn, handoff_id)["record"]["last_commit"]
        conn.commit()
    print(f"handoff {handoff_id} created (last commit {last_commit}).")
    return 0


def cmd_handoff_list(args, cfg) -> int:
    with store.session(cfg) as conn:
        for h in handoff.list_handoffs(conn, status=args.status):
            print(f"{h['id']}\ttask {h['task_id']}\t{h['from_agent']} -> "
                  f"{h['to_agent'] or 'anyone'}\t{h['status']}")
    return 0


def cmd_handoff_show(args, cfg) -> int:
    with store.session(cfg) as conn:
        h = handoff.get_handoff(conn, args.handoff_id)
    print(json.dumps(h, indent=2, default=str))
    return 0


def cmd_handoff_accept(args, cfg) -> int:
    agent = _agent(args, cfg)
    with store.session(cfg) as conn:
        result = handoff.accept_handoff(conn, args.handoff_id, agent,
                                        lease_hours=args.lease_hours)
        conn.commit()
    print(f"claim {result['claim_id']} acquired via handoff.")
    print(f"worktree: {result['worktree'] or '(none — create manually)'}")
    print(f"branch: {result['branch']}")
    print(f"continue from commit: {result['last_commit']}")
    print(f"remaining work: {result['record']['remaining']}")
    return 0


def cmd_handoff_decline(args, cfg) -> int:
    with store.session(cfg) as conn:
        handoff.decline_handoff(conn, args.handoff_id, _agent(args, cfg))
        conn.commit()
    print(f"handoff {args.handoff_id} declined.")
    return 0


def cmd_handoff_cancel(args, cfg) -> int:
    with store.session(cfg) as conn:
        handoff.cancel_handoff(conn, args.handoff_id, _agent(args, cfg))
        conn.commit()
    print(f"handoff {args.handoff_id} cancelled.")
    return 0


# --------------------------------------------------------- approval commands


def _operation_from_args(args) -> dict:
    try:
        operation = json.loads(args.operation)
    except json.JSONDecodeError as exc:
        raise gate.GateError(f"Operation is not valid JSON: {exc}") from exc
    if not isinstance(operation, dict):
        raise gate.GateError("Operation must be a JSON object.")
    return operation


def cmd_approve_request(args, cfg) -> int:
    with store.session(cfg) as conn:
        approval = gate.request_approval(
            conn, _operation_from_args(args), requested_by=_agent(args, cfg)
        )
        conn.commit()
    print(
        f"approval {approval['id']} hash={approval['operation_hash']} "
        f"status={approval['status']} threshold={approval['threshold']}"
    )
    return 0


def cmd_approve_vote(args, cfg) -> int:
    with store.session(cfg) as conn:
        approval = gate.vote(conn, args.approval_id, _agent(args, cfg),
                             approve=not args.deny)
        conn.commit()
    print(
        f"approval {approval['id']} hash={approval['operation_hash']} "
        f"status={approval['status']}"
    )
    return 0


def cmd_approve_prepare(args, cfg) -> int:
    pusher = getattr(args, "agent", None) or cfg.agent
    if args.request and not pusher:
        raise SystemExit(
            "Agent identity required to --request: pass --agent or set "
            "QUORUMGIT_AGENT."
        )
    with store.session(cfg) as conn:
        plan = gate.prepare_push(
            conn,
            args.repo,
            args.ref,
            args.clone,
            None if args.delete else args.new,
            pusher=pusher,
        )
        if args.request and not plan["refusals"]:
            for entry in plan["operations"]:
                approval = gate.request_approval(
                    conn, entry["operation"], requested_by=pusher
                )
                entry["approval"] = {
                    key: approval[key] for key in ("id", "status", "threshold")
                }
            conn.commit()
        repo_id = gate.get_repository(conn, args.repo)["id"]
        quorum = any(
            gate.approval_policy(conn, repo_id, entry["operation"]["type"])["quorum"]
            for entry in plan["operations"]
        )
    if args.json:
        print(json.dumps(plan, indent=2, sort_keys=True))
        return 1 if plan["refusals"] else 0

    print(f"repository: {plan['repository']}")
    print(f"refname: {plan['refname']}")
    print(f"oldrev: {plan['oldrev']}")
    print(f"newrev: {plan['newrev']}")
    claim = plan["claim"]
    if claim is not None:
        print(f"claim: {claim['id']} by {claim['agent']} "
              f"(scopes: {', '.join(claim['scopes'])})")
    print(f"changed paths ({len(plan['paths'])}):")
    for path in plan["paths"]:
        print(f"  {path}")
    for refusal in plan["refusals"]:
        print(f"REFUSED: {refusal}")
    if not plan["operations"]:
        print("approvals required: none")
    else:
        print(f"approvals required ({len(plan['operations'])}):")
    for entry in plan["operations"]:
        operation = entry["operation"]
        print(f"  {operation['type']} {entry['hash']}")
        for path in operation.get("paths", []):
            print(f"    {path}")
        if "approval" in entry:
            approval = entry["approval"]
            print(f"    approval {approval['id']} status={approval['status']} "
                  f"threshold={approval['threshold']}")
    if quorum:
        print("note: under quorum policy the pusher's own yes vote does not count "
              "for its own push, so an approved operation may still refuse a "
              "pusher who voted.")
    if plan["operations"] and not args.request and not plan["refusals"]:
        print("re-run with --request to open these approvals.")
    return 1 if plan["refusals"] else 0


def cmd_approve_hash(args, cfg) -> int:
    print(gate.operation_hash(_operation_from_args(args)))
    return 0


# ------------------------------------------------------------- hook commands


def cmd_hook_install(args, cfg) -> int:
    with store.session(cfg) as conn:
        path = gate.install_hook(conn, args.repo)
        repo_path = registry.get_repository(conn, args.repo)["path"]
        conn.commit()
    print(f"pre-receive hook installed: {path}")
    print("reference-transaction hook installed: "
          f"{gate._effective_hook(repo_path, 'reference-transaction')}")
    return 0


def cmd_hook_pre_receive(args, cfg) -> int:
    with store.session(cfg) as conn:
        return gate.run_pre_receive(conn, args.repo, sys.stdin)


def cmd_hook_reference_transaction(args, cfg) -> int:
    if not store.database_path(cfg).exists():
        # Without a store, only unidentified local ref maintenance may pass.
        # Every push is identified (pre-receive requires it), so a store that
        # vanished after pre-receive must not wave its update through.
        if args.state == "prepared" and cfg.agent:
            print(
                "[quorumgit] REJECTED: the store is missing; cannot re-validate "
                f"this update by {cfg.agent}.",
                file=sys.stderr,
            )
            return 1
        return 0
    try:
        conn = store.connect(cfg)
    except store.StoreError as exc:
        label = "REJECTED" if args.state == "prepared" else f"WARNING ({args.state})"
        print(f"[quorumgit] {label}: {exc}", file=sys.stderr)
        return 1
    try:
        with conn:
            return gate.run_reference_transaction(
                conn, args.repo, args.state, sys.stdin
            )
    finally:
        conn.close()


# -------------------------------------------------------------------- audit


def cmd_adapter_list(args, cfg) -> int:
    print(f"profiles directory: {adapters.profiles_dir(cfg)}")
    for name in adapters.list_profiles(cfg):
        print(name)
    return 0


def cmd_adapter_probe(args, cfg) -> int:
    """Invoke a profile once with a trivial prompt: is the agent logged in?"""
    profile = adapters.load_profile(cfg, args.name)
    problems = adapters.check(profile)
    if problems:
        for problem in problems:
            print(f"PROBLEM: {problem}", file=sys.stderr)
        return 1
    result = adapters.probe(profile, cfg.data_dir / "rooms" / "_probe")
    answered = result.text.strip().strip(".").upper() == "OK"
    print(f"profile {profile.name}: replied in {result.seconds}s; "
          f"session {'reported' if result.native_session else 'not reported'}; "
          + ("answer OK" if answered else f"unexpected answer {result.text.strip()[:80]!r}"))
    return 0


def cmd_adapter_capabilities(args, cfg) -> int:
    """Probe what a profile's CLI reports: model, effort, sessions, counters."""
    profile = adapters.load_profile(cfg, args.name)
    problems = adapters.check(profile)
    if problems:
        for problem in problems:
            print(f"PROBLEM: {problem}", file=sys.stderr)
        return 1
    snapshot = capabilities.probe_capabilities(
        profile,
        cfg.data_dir / "rooms" / "_probe",
        include_host_metadata=bool(getattr(args, "include_host_metadata", False)),
    )
    if args.json:
        print(json.dumps(snapshot, indent=2, sort_keys=True))
        return 1 if snapshot["problems"] else 0

    def shown(value: dict) -> str:
        if value["status"] != "observed":
            return "unavailable"
        return f"{value['value']} ({value['method']})"

    print(f"profile {profile.name}: probed {snapshot['probed_at']}")
    print(f"  cli version: {shown(snapshot['cli_version'])}")
    for key in ("model", "effort"):
        item = snapshot[key]
        print(f"  {key}: requested {item['requested'] or '(CLI default)'}; "
              f"observed {shown(item['observed'])}; {item['check']}")
    sess = snapshot["session"]
    print(f"  session: reported {sess['reported']}; resumed {sess['resumed']}; "
          f"same id on resume {sess['resume_keeps_id']}")
    for counter in snapshot["tokens"].values():
        print(f"  tokens per {counter['scope']} ({counter['method']}): "
              f"{counter['semantics']}, verified {counter['semantics_verified']}")
        for n, turn in enumerate(counter["turns"], start=1):
            print(f"    turn {n}: " + ", ".join(
                f"{k}={v['value'] if v['status'] == 'observed' else 'unavailable'}"
                for k, v in turn.items()))
    for note in snapshot["notes"]:
        print(f"  note: {note}")
    for problem in snapshot["problems"]:
        print(f"  PROBLEM: {problem}")
    print("  ok" if not snapshot["problems"] else f"  {len(snapshot['problems'])} problem(s)")
    return 1 if snapshot["problems"] else 0


def cmd_adapter_check(args, cfg) -> int:
    """Validate an installed profile and show what it would run. Never runs it."""
    profile = adapters.load_profile(cfg, args.name)
    workdir = cfg.data_dir / "rooms" / "<room>"
    out_file = cfg.data_dir / "<scratch>" / "reply.txt"
    out = out_file if profile.result.source == "out_file" else None
    print(f"profile {profile.name}: {profile.source_path}")
    print(f"  timeout: {profile.timeout_seconds}s")
    print("  new session: " + json.dumps(adapters.build_argv(
        profile, workdir=workdir, session=None, out_file=out)))
    if profile.resume_args is not None:
        print("  resume:      " + json.dumps(adapters.build_argv(
            profile, workdir=workdir, session="<session>", out_file=out)))
    else:
        print("  resume:      (not supported; every turn starts a new session)")
    print(f"  env unset: {list(profile.env_unset)}  env set: {sorted(profile.env_set)}")
    print(f"  reply from: {profile.result.source}"
          + (f" {profile.result.path}" if profile.result.path else ""))
    problems = adapters.check(profile)
    for problem in problems:
        print(f"  PROBLEM: {problem}")
    print("  ok" if not problems else f"  {len(problems)} problem(s)")
    return 0 if not problems else 1


def cmd_audit(args, cfg) -> int:
    with store.session(cfg) as conn:
        for event in audit.events(conn, entity=args.entity,
                                  entity_id=args.entity_id, limit=args.limit):
            print(f"{event['id']}\t{event['created_at']}\t{event['event_type']}"
                  f"\t{event['entity']}:{event['entity_id']}"
                  f"\t{event['agent'] or '-'}")
    return 0


# ------------------------------------------------------------- room commands


def _body(text: str) -> str:
    """A message body: the argument itself, or stdin when it is '-'."""
    return sys.stdin.read() if text == "-" else text


def _seat(spec: str) -> tuple[str, str]:
    agent, _, profile = spec.partition(":")
    if not agent:
        raise SystemExit(f"Invalid --seat {spec!r}: expected <agent>[:<profile>].")
    return agent, profile or rooms.MANUAL_PROFILE


def cmd_room_create(args, cfg) -> int:
    with store.session(cfg) as conn:
        room = rooms.create_room(
            conn, args.name, args.topic, owner=_agent(args, cfg),
            seats=[_seat(s) for s in args.seat], max_turns=args.max_turns,
            min_turns=args.min_turns, max_attempts=args.max_attempts,
            deadline_seconds=(args.deadline_minutes * 60
                              if args.deadline_minutes else None),
        )
        conn.commit()
    print(f"room {room['name']} created: {len(args.seat)} seats, "
          f"max {room['max_turns']} turns, owner {room['owner']}")
    return 0


def cmd_room_post(args, cfg) -> int:
    with store.session(cfg) as conn:
        result = rooms.post(conn, args.name, _body(args.text), author=_agent(args, cfg))
        conn.commit()
    queued = result["queued_delivery"]
    print(f"message {result['message_id']} posted"
          + (f"; delivery {queued} queued" if queued else ""))
    return 0


def cmd_room_reply(args, cfg) -> int:
    with store.session(cfg) as conn:
        try:
            result = rooms.reply(conn, args.name, _body(args.text), agent=_agent(args, cfg))
        except rooms.ReplyClosedRoom:
            conn.commit()
            raise
        conn.commit()
    print(f"turn {result['turn']} recorded ({result['status']})"
          + (f"; room closed: {result['outcome']}" if result["outcome"] else ""))
    return 0


def cmd_room_show(args, cfg) -> int:
    with store.session(cfg) as conn:
        view = rooms.show(conn, args.name)
    if args.json:
        print(json.dumps(view, indent=2, ensure_ascii=False))
        return 0
    room = view["room"]
    print(f"room {room['name']} [{room['status']}"
          + (f": {room['outcome']}" if room["outcome"] else "")
          + f"] turns {room['turns_reserved']}/{room['max_turns']}"
          f"  owner {room['owner']}")
    print(f"topic: {room['topic']}")
    print("seats: " + ", ".join(
        f"{p['seat']}={p['agent']}({p['adapter_profile']})"
        for p in view["participants"]))
    for m in view["messages"]:
        who = m["agent"] if m["author_kind"] == "participant" else m["author_kind"]
        head = f"--- #{m['id']} {who}"
        if m["turn"] is not None:
            head += f" turn {m['turn']} [{m['status']}]"
        print(head)
        print(m["body"].rstrip())
    live = view["live_delivery"]
    if live:
        print(f"--- next: {live['agent']} (delivery {live['id']}, {live['state']})")
    return 0


def cmd_room_list(args, cfg) -> int:
    with store.session(cfg) as conn:
        for room in rooms.list_rooms(conn):
            print(f"{room['id']}\t{room['name']}\t{room['status']}"
                  f"\t{room['outcome'] or '-'}"
                  f"\t{room['turns_reserved']}/{room['max_turns']}")
    return 0


def cmd_room_requeue(args, cfg) -> int:
    with store.session(cfg) as conn:
        result = rooms.requeue(
            conn, args.name, actor=_agent(args, cfg),
            acknowledge_unverified_cleanup=args.acknowledge_unverified_cleanup)
        conn.commit()
    print(f"delivery {result['delivery']} re-queued"
          + (" (unverified cleanup acknowledged)" if result["acknowledged_workers"]
             else ""))
    return 0


def cmd_room_allow_creator(args, cfg) -> int:
    with store.session(cfg) as conn:
        rooms.set_room_creator(conn, args.name, allowed=not args.remove,
                               actor=getattr(args, "agent", None) or cfg.agent)
        conn.commit()
    verb = "may no longer" if args.remove else "may now"
    print(f"agent {args.name} {verb} create rooms")
    return 0


def cmd_room_alerts(args, cfg) -> int:
    with store.session(cfg) as conn:
        found = rooms.alerts(conn, include_acknowledged=args.all)
    for alert in found:
        state = (f"acknowledged by {alert['acknowledged_by']}"
                 if alert["acknowledged_at"] else "OPEN")
        detail = alert["detail"]
        why = detail.get("error") or detail.get("reason") or ""
        print(f"{alert['id']}\t{alert['room']}\t{alert['kind']}\t{state}"
              + (f"\t{why[:120]}" if why else "")
              + ("\tcleanup unverified: stop the agent yourself, then requeue "
                 "with --acknowledge-unverified-cleanup"
                 if detail.get("cleanup") == "unverified" else ""))
    if not found:
        print("no open alerts" if not args.all else "no alerts")
    return 0


def cmd_room_ack(args, cfg) -> int:
    with store.session(cfg) as conn:
        rooms.acknowledge_alert(conn, args.alert_id, actor=_agent(args, cfg))
        conn.commit()
    print(f"alert {args.alert_id} acknowledged")
    return 0


def _when(epoch: int, now: int) -> str:
    delta = epoch - now
    return f"in {delta}s" if delta >= 0 else f"{-delta}s ago"


def cmd_dispatch(args, cfg) -> int:
    if args.status:
        with store.session(cfg) as conn:
            info = dispatcher.status(conn)
        lease = info["lease"]
        if lease is None:
            print("dispatcher: not running (no lease)")
        elif lease["live"]:
            print(f"dispatcher: running as {lease['holder']} "
                  f"(lease expires {_when(lease['expires_at'], info['now'])})")
        else:
            print(f"dispatcher: NOT running — last holder {lease['holder']}, "
                  f"lease expired {_when(lease['expires_at'], info['now'])} "
                  "(its claimed turns are recovered on next start)")
        rooms_waiting = info["waiting_rooms"]
        print(f"rooms waiting for a turn: {len(rooms_waiting)}"
              + (f" ({', '.join(rooms_waiting)})" if rooms_waiting else ""))
        print(f"open alerts: {info['open_alerts']}"
              + (" — see `quorumgit room alerts`" if info["open_alerts"] else ""))
        return 0

    def log(message: str) -> None:
        print(f"[dispatch] {message}", flush=True)

    worker = dispatcher.Dispatcher(cfg, log=log)
    stopping = {"requested": False}

    def request_stop(signum, frame) -> None:
        # First signal: finish the turn in progress, then exit cleanly.
        # Second signal: interrupt now (the agent is killed, its turn is
        # marked uncertain).
        if stopping["requested"]:
            raise KeyboardInterrupt
        stopping["requested"] = True
        log("stop requested; finishing the current turn (signal again to interrupt)")

    previous = {}
    for name in ("SIGTERM", "SIGINT"):
        signum = getattr(signal, name, None)
        if signum is not None:
            try:
                previous[signum] = signal.signal(signum, request_stop)
            except ValueError:  # not the main thread
                pass
    log(f"holder {worker.holder}; "
        + ("draining pending turns" if args.once else "polling; Ctrl-C to stop"))
    try:
        results = worker.run(once=args.once, room_name=args.room,
                             poll_seconds=args.poll_seconds,
                             should_stop=lambda: stopping["requested"])
    except KeyboardInterrupt:
        log("interrupted")
        return 130
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
    log(f"{len(results)} turn(s) handled" + ("; stopped" if stopping["requested"] else ""))
    return 0


def cmd_room_pause(args, cfg) -> int:
    with store.session(cfg) as conn:
        room = rooms.pause(conn, args.name, actor=_agent(args, cfg))
        conn.commit()
    print(f"room {room['name']} paused: no new turn starts until it is resumed")
    return 0


def cmd_room_resume(args, cfg) -> int:
    with store.session(cfg) as conn:
        room = rooms.resume(conn, args.name, actor=_agent(args, cfg))
        conn.commit()
    print(f"room {room['name']} resumed")
    return 0


# ------------------------------------------------------------- MCP server


def cmd_mcp_serve(args, cfg) -> int:
    if args.http:
        hosts = [*args.allow_host,
                 *mcp_http.hosts_from_env(os.environ.get(mcp_http.ALLOW_HOST_ENV))]
        return mcp_http.serve_http(cfg, args.http, allowed_hosts=hosts,
                                   allowed_origins=args.allow_origin)
    if args.allow_host or args.allow_origin:
        raise SystemExit("--allow-host and --allow-origin apply only with --http.")
    return mcp.serve_stdio(cfg, os.environ.get(mcp.TOKEN_ENV))


def cmd_mcp_token_issue(args, cfg) -> int:
    with store.session(cfg) as conn:
        token = mcp.issue_token(conn, args.name, actor=_agent(args, cfg),
                                label=args.label or "")
        conn.commit()
    print(f"MCP token for {args.name} (shown once; store it as a secret):",
          file=sys.stderr)
    print(token)
    return 0


def cmd_mcp_token_list(args, cfg) -> int:
    with store.session(cfg) as conn:
        tokens = mcp.list_tokens(conn)
    for t in tokens:
        state = "revoked" if t["revoked_at"] else "active"
        print(f"{t['id']}\t{t['agent']}\t{state}\t{t['label'] or '-'}"
              f"\tissued by {t['created_by'] or '-'}")
    if not tokens:
        print("no MCP tokens")
    return 0


def cmd_mcp_token_revoke(args, cfg) -> int:
    with store.session(cfg) as conn:
        mcp.revoke_token(conn, args.token_id, actor=_agent(args, cfg))
        conn.commit()
    print(f"MCP token {args.token_id} revoked")
    return 0


def cmd_room_close(args, cfg) -> int:
    with store.session(cfg) as conn:
        room = rooms.close_room(conn, args.name, actor=_agent(args, cfg))
        conn.commit()
    print(f"room {room['name']} closed ({room['outcome']})")
    return 0


# ------------------------------------------------------------------- parser


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="quorumgit")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="command", required=True)

    def add(name, fn, configure=None, parent=None):
        sp = (parent or sub).add_parser(name)
        if configure:
            configure(sp)
        sp.set_defaults(fn=fn)
        return sp

    add("init", cmd_init)
    add("status", cmd_status)
    add("destroy", cmd_destroy,
        lambda sp: sp.add_argument("--yes", action="store_true"))
    add("doctor", cmd_doctor,
        lambda sp: sp.add_argument("--repair", action="store_true"))

    repo = sub.add_parser("repo").add_subparsers(dest="sub", required=True)
    add("add", cmd_repo_add, lambda sp: (
        sp.add_argument("name"),
        sp.add_argument("path"),
        sp.add_argument("--protected-ref", action="append", default=[],
                        help="ref needing approval for every update, such as "
                             "refs/heads/main (a bare name is taken as a branch)"),
        sp.add_argument("--protected-path", action="append", default=[],
                        help="path glob whose changes always need an approval"),
    ), parent=repo)
    add("list", cmd_repo_list, parent=repo)
    add("policy", cmd_repo_policy, lambda sp: (
        sp.add_argument("name"),
        sp.add_argument("--agent", help="operator making the change"),
        sp.add_argument("--threshold", type=int,
                        help="eligible yes votes required"),
        sp.add_argument("--role", action="append", default=[],
                        choices=registry.ROLES,
                        help="role whose votes count (repeatable; replaces "
                             "the current set)"),
        sp.add_argument("--requester-may-vote", dest="requester_may_vote",
                        action=argparse.BooleanOptionalAction, default=None),
        sp.add_argument("--quorum", action=argparse.BooleanOptionalAction,
                        default=None,
                        help="require 2/3 + 1 of the eligible approvers "
                             "(never fewer than --threshold)"),
        sp.add_argument("--operation", choices=registry.OPERATION_TYPES,
                        help="show or change the override for one operation "
                             "type instead of the repository default"),
        sp.add_argument("--inherit", action="store_true",
                        help="with --operation: remove the override so the "
                             "type inherits the default again"),
    ), parent=repo)
    add("protect-ref", cmd_repo_protect_ref, lambda sp: (
        sp.add_argument("name"),
        sp.add_argument("ref", help="ref such as refs/heads/main (a bare name "
                                    "is taken as a branch)"),
        sp.add_argument("--remove", action="store_true"),
        sp.add_argument("--agent", help="operator making the change"),
    ), parent=repo)
    add("protect-path", cmd_repo_protect_path, lambda sp: (
        sp.add_argument("name"),
        sp.add_argument("glob"),
        sp.add_argument("--remove", action="store_true"),
        sp.add_argument("--agent", help="operator making the change"),
    ), parent=repo)
    add("allow-ref", cmd_repo_allow_ref, lambda sp: (
        sp.add_argument("name"),
        sp.add_argument("prefix", help="ref namespace such as refs/tags/"),
        sp.add_argument("--remove", action="store_true"),
        sp.add_argument("--agent", help="operator making the change"),
    ), parent=repo)

    agent = sub.add_parser("agent").add_subparsers(dest="sub", required=True)
    add("add", cmd_agent_add, lambda sp: (
        sp.add_argument("name"),
        sp.add_argument("--role", choices=registry.ROLES,
                        default=registry.DEFAULT_ROLE),
        sp.add_argument("--agent", help="operator registering a non-worker"),
    ), parent=agent)
    add("role", cmd_agent_role, lambda sp: (
        sp.add_argument("name"),
        sp.add_argument("role", choices=registry.ROLES),
        sp.add_argument("--agent", help="operator making the change"),
    ), parent=agent)
    add("list", cmd_agent_list, parent=agent)

    adapter = sub.add_parser("adapter").add_subparsers(dest="sub", required=True)
    add("list", cmd_adapter_list, parent=adapter)
    add("check", cmd_adapter_check,
        lambda sp: sp.add_argument("name"), parent=adapter)
    add("probe", cmd_adapter_probe,
        lambda sp: sp.add_argument("name"), parent=adapter)

    def _capabilities_args(sp):
        sp.add_argument("name")
        sp.add_argument("--json", action="store_true",
                        help="print the capability snapshot as JSON")
        sp.add_argument("--include-host-metadata", action="store_true",
                        help="include raw hostname and full executable path in provenance")

    add("capabilities", cmd_adapter_capabilities, _capabilities_args, parent=adapter)

    task = sub.add_parser("task").add_subparsers(dest="sub", required=True)
    add("add", cmd_task_add, lambda sp: (
        sp.add_argument("--repo", required=True),
        sp.add_argument("--title", required=True),
        sp.add_argument("--objective", default=""),
    ), parent=task)
    add("list", cmd_task_list,
        lambda sp: sp.add_argument("--repo"), parent=task)
    add("done", cmd_task_done, lambda sp: (
        sp.add_argument("task_id", type=int),
        sp.add_argument("--agent"),
        sp.add_argument("--note", default=""),
        sp.add_argument("--remove-worktree", action="store_true",
                        help="remove the claim's worktree; refused if it has "
                             "uncommitted changes"),
    ), parent=task)
    add("reopen", cmd_task_reopen, lambda sp: (
        sp.add_argument("task_id", type=int),
        sp.add_argument("--agent", help="operator reopening the task"),
        sp.add_argument("--reason", required=True),
    ), parent=task)

    add("claim", cmd_claim, lambda sp: (
        sp.add_argument("task_id", type=int),
        sp.add_argument("--agent"),
        sp.add_argument("--branch", required=True),
        sp.add_argument("--scope", action="append", default=[]),
        sp.add_argument("--lease-hours", type=float,
                        default=work.DEFAULT_LEASE_HOURS),
        sp.add_argument("--override-overlap", action="store_true"),
        sp.add_argument("--no-worktree", action="store_true",
                        help="reserve the claim without creating a worktree "
                             "(hub deployments: work from your own clone)"),
        sp.add_argument("--takeover", action="store_true"),
    ))
    add("renew", cmd_renew, lambda sp: (
        sp.add_argument("claim_id", type=int),
        sp.add_argument("--agent"),
        sp.add_argument("--lease-hours", type=float,
                        default=work.DEFAULT_LEASE_HOURS),
    ))
    add("release", cmd_release, lambda sp: (
        sp.add_argument("claim_id", type=int),
        sp.add_argument("--agent"),
        sp.add_argument("--reason", default="released"),
        sp.add_argument("--remove-worktree", action="store_true"),
    ))
    add("checkpoint", cmd_checkpoint, lambda sp: (
        sp.add_argument("claim_id", type=int),
        sp.add_argument("--agent"),
        sp.add_argument("--note", default=""),
        sp.add_argument("--commit", help="commit OID (required when the claim "
                                         "has no worktree)"),
    ))

    ho = sub.add_parser("handoff").add_subparsers(dest="sub", required=True)
    add("create", cmd_handoff_create, lambda sp: (
        sp.add_argument("claim_id", type=int),
        sp.add_argument("--agent"),
        sp.add_argument("--completed", required=True),
        sp.add_argument("--remaining", required=True),
        sp.add_argument("--to"),
        sp.add_argument("--files-changed", action="append", default=[]),
        sp.add_argument("--blockers", action="append", default=[]),
        sp.add_argument("--validation", default=""),
        sp.add_argument("--last-commit"),
    ), parent=ho)
    add("list", cmd_handoff_list,
        lambda sp: sp.add_argument("--status"), parent=ho)
    add("show", cmd_handoff_show,
        lambda sp: sp.add_argument("handoff_id", type=int), parent=ho)
    add("accept", cmd_handoff_accept, lambda sp: (
        sp.add_argument("handoff_id", type=int),
        sp.add_argument("--agent"),
        sp.add_argument("--lease-hours", type=float,
                        default=work.DEFAULT_LEASE_HOURS),
    ), parent=ho)
    add("decline", cmd_handoff_decline, lambda sp: (
        sp.add_argument("handoff_id", type=int),
        sp.add_argument("--agent"),
    ), parent=ho)
    add("cancel", cmd_handoff_cancel, lambda sp: (
        sp.add_argument("handoff_id", type=int),
        sp.add_argument("--agent"),
    ), parent=ho)

    ap = sub.add_parser("approve").add_subparsers(dest="sub", required=True)
    add("request", cmd_approve_request, lambda sp: (
        sp.add_argument("operation", help="operation JSON object"),
        sp.add_argument("--agent"),
    ), parent=ap)
    add("vote", cmd_approve_vote, lambda sp: (
        sp.add_argument("approval_id", type=int),
        sp.add_argument("--agent"),
        sp.add_argument("--deny", action="store_true"),
    ), parent=ap)
    add("prepare", cmd_approve_prepare, lambda sp: (
        sp.add_argument("--repo", required=True),
        sp.add_argument("--ref", required=True,
                        help="ref to push (a bare name means refs/heads/<name>)"),
        sp.add_argument("--new", default="HEAD",
                        help="revision in your clone to push (default HEAD)"),
        sp.add_argument("--delete", action="store_true",
                        help="plan deleting the ref instead"),
        sp.add_argument("-C", dest="clone", default=".",
                        help="your clone (default: current directory)"),
        sp.add_argument("--request", action="store_true",
                        help="open an approval for every required operation"),
        sp.add_argument("--json", action="store_true"),
        sp.add_argument("--agent"),
    ), parent=ap)
    add("hash", cmd_approve_hash,
        lambda sp: sp.add_argument("operation"), parent=ap)

    hook = sub.add_parser("hook").add_subparsers(dest="sub", required=True)
    add("install", cmd_hook_install,
        lambda sp: sp.add_argument("--repo", required=True), parent=hook)
    add("pre-receive", cmd_hook_pre_receive,
        lambda sp: sp.add_argument("--repo", required=True), parent=hook)
    add("reference-transaction", cmd_hook_reference_transaction, lambda sp: (
        sp.add_argument("--repo", required=True),
        sp.add_argument("state"),
    ), parent=hook)

    add("audit", cmd_audit, lambda sp: (
        sp.add_argument("--entity"),
        sp.add_argument("--entity-id", type=int),
        sp.add_argument("--limit", type=int, default=100),
    ))
    add("dispatch", cmd_dispatch, lambda sp: (
        sp.add_argument("--once", action="store_true",
                        help="run pending turns until none remain, then exit"),
        sp.add_argument("--room", help="only drive this room"),
        sp.add_argument("--poll-seconds", type=float,
                        default=dispatcher.DEFAULT_POLL_SECONDS),
        sp.add_argument("--status", action="store_true",
                        help="report the lease, waiting rooms and open alerts; "
                             "runs nothing"),
    ))

    room = sub.add_parser("room").add_subparsers(dest="sub", required=True)
    add("create", cmd_room_create, lambda sp: (
        sp.add_argument("name"),
        sp.add_argument("--topic", required=True),
        sp.add_argument("--seat", action="append", required=True,
                        metavar="AGENT[:PROFILE]",
                        help="seat an agent; repeat in turn order "
                             f"(profile defaults to {rooms.MANUAL_PROFILE!r})"),
        sp.add_argument("--max-turns", type=int, default=rooms.DEFAULT_MAX_TURNS),
        sp.add_argument("--min-turns", type=int, default=rooms.DEFAULT_MIN_TURNS),
        sp.add_argument("--max-attempts", type=int,
                        default=rooms.DEFAULT_MAX_ATTEMPTS),
        sp.add_argument("--deadline-minutes", type=int,
                        help="close the room this long after creation"),
        sp.add_argument("--agent", help="room owner"),
    ), parent=room)
    add("post", cmd_room_post, lambda sp: (
        sp.add_argument("name"),
        sp.add_argument("text", help="message text, or '-' to read stdin"),
        sp.add_argument("--agent", help="room owner or an operator"),
    ), parent=room)
    add("reply", cmd_room_reply, lambda sp: (
        sp.add_argument("name"),
        sp.add_argument("text", help="reply text, or '-' to read stdin; its "
                                     "last line must be STATUS: CONTINUE|"
                                     "CONSENSUS|BLOCKED"),
        sp.add_argument("--agent", help="the seated agent whose turn it is"),
    ), parent=room)
    add("show", cmd_room_show, lambda sp: (
        sp.add_argument("name"),
        sp.add_argument("--json", action="store_true"),
    ), parent=room)
    add("list", cmd_room_list, parent=room)
    add("requeue", cmd_room_requeue, lambda sp: (
        sp.add_argument("name"),
        sp.add_argument("--agent", help="room owner or an operator"),
        sp.add_argument(
            "--acknowledge-unverified-cleanup", action="store_true",
            help="confirm you have checked for, and stopped, an agent process "
                 "that QuorumGit could not show to be stopped"),
    ), parent=room)
    add("alerts", cmd_room_alerts, lambda sp: (
        sp.add_argument("--all", action="store_true",
                        help="include acknowledged alerts"),
    ), parent=room)
    add("ack", cmd_room_ack, lambda sp: (
        sp.add_argument("alert_id", type=int),
        sp.add_argument("--agent", help="room owner or an operator"),
    ), parent=room)
    add("allow-creator", cmd_room_allow_creator, lambda sp: (
        sp.add_argument("name", help="agent to authorize"),
        sp.add_argument("--remove", action="store_true"),
        sp.add_argument("--agent", help="operator making the change"),
    ), parent=room)
    add("close", cmd_room_close, lambda sp: (
        sp.add_argument("name"),
        sp.add_argument("--agent", help="room owner or an operator"),
    ), parent=room)
    add("pause", cmd_room_pause, lambda sp: (
        sp.add_argument("name"),
        sp.add_argument("--agent", help="operator pausing the room"),
    ), parent=room)
    add("resume", cmd_room_resume, lambda sp: (
        sp.add_argument("name"),
        sp.add_argument("--agent", help="operator resuming the room"),
    ), parent=room)

    mcp_parser = sub.add_parser(
        "mcp", help="the MCP server for conversation rooms"
    ).add_subparsers(dest="sub", required=True)
    add("serve", cmd_mcp_serve, lambda sp: (
        sp.add_argument("--http", metavar="HOST:PORT",
                        help="serve Streamable HTTP on a loopback address "
                             "(e.g. 127.0.0.1:8765) instead of stdio; every "
                             "request authenticates with its own bearer token"),
        sp.add_argument("--allow-host", action="append", default=[],
                        metavar="NAME[:PORT]",
                        help="also accept this Host header (the name your TLS "
                             "proxy forwards with); repeatable"),
        sp.add_argument("--allow-origin", action="append", default=[],
                        metavar="SCHEME://HOST[:PORT]",
                        help="accept requests carrying this browser Origin; "
                             "repeatable (default: none)"),
    ), parent=mcp_parser)
    token = mcp_parser.add_parser("token").add_subparsers(dest="token_sub",
                                                          required=True)
    add("issue", cmd_mcp_token_issue, lambda sp: (
        sp.add_argument("name", help="agent the token acts as"),
        sp.add_argument("--label", help="a note to tell tokens apart"),
        sp.add_argument("--agent", help="operator issuing the token"),
    ), parent=token)
    add("list", cmd_mcp_token_list, parent=token)
    add("revoke", cmd_mcp_token_revoke, lambda sp: (
        sp.add_argument("token_id", type=int),
        sp.add_argument("--agent", help="operator revoking the token"),
    ), parent=token)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = config.load()
    try:
        return args.fn(args, cfg)
    except (
        store.StoreError,
        registry.RegistryError,
        work.WorkError,
        trees.WorktreeError,
        gate.GateError,
        handoff.HandoffError,
        rooms.RoomError,
        config.ConfigError,
        adapters.AdapterError,
        dispatcher.DispatcherError,
        git_objects.GitObjectError,
        mcp.McpError,
    ) as exc:
        print(f"[quorumgit] ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
