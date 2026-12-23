"""Quorum mode: 2/3 + 1 of the agents eligible to approve an operation.

Roles are global, so these tests use an isolated store where the number of
agents holding each role is known exactly.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from quorumgit import gate, registry, store
from quorumgit.config import Config
from tests.conftest import register_repo


@pytest.fixture()
def quorum_store(tmp_path):
    local = Config(data_dir=tmp_path / "quorum-data", agent=None)
    store.migrate(local)
    conn = store.connect(local)
    try:
        yield local, conn
    finally:
        conn.close()
        store.destroy(local)


def _operators(conn, *names: str) -> None:
    """Register operators; the first is bootstrapped, the rest added by it."""
    registry.add_agent(conn, names[0])
    registry.set_agent_role(conn, names[0], "operator", actor=None)
    for name in names[1:]:
        registry.add_agent(conn, name, role="operator", actor=names[0])


def _op(repo: str, n: int = 0) -> dict:
    return {"type": "protected_ref_update", "repository": repo, "n": n}


@pytest.mark.parametrize(
    ("eligible", "required"),
    [(0, 1), (1, 1), (2, 2), (3, 3), (4, 3), (5, 4), (6, 5), (7, 5), (9, 7)],
)
def test_quorum_threshold_is_two_thirds_plus_one(eligible, required):
    assert gate.quorum_threshold(eligible) == required


def test_quorum_counts_eligible_approvers(quorum_store, tmp_path):
    _local, conn = quorum_store
    _operators(conn, "a", "b", "c", "d")
    registry.add_agent(conn, "worker")
    repo = register_repo(conn, tmp_path / "q1")
    registry.set_approval_policy(conn, repo, actor="a", quorum=True)

    # Four operators may vote on a worker's request: 3 of 4 are needed.
    approval = gate.request_approval(conn, _op(repo), "worker")
    assert approval["threshold"] == 3
    assert gate.vote(conn, approval["id"], "a", True)["status"] == "pending"
    assert gate.vote(conn, approval["id"], "b", True)["status"] == "pending"
    assert gate.vote(conn, approval["id"], "c", True)["status"] == "approved"
    gate.consume_approval(conn, approval["id"], _op(repo), agent="worker")


def test_requester_exclusion_shrinks_the_eligible_set(quorum_store, tmp_path):
    """An operator's own request is decided by the others: 2 of 2, not 3 of 3."""
    _local, conn = quorum_store
    _operators(conn, "a", "b", "c")
    registry.add_agent(conn, "pusher")
    repo = register_repo(conn, tmp_path / "q2")
    registry.set_approval_policy(conn, repo, actor="a", quorum=True)

    approval = gate.request_approval(conn, _op(repo), "a")
    assert approval["threshold"] == 2
    gate.vote(conn, approval["id"], "b", True)
    assert gate.vote(conn, approval["id"], "c", True)["status"] == "approved"
    gate.consume_approval(conn, approval["id"], _op(repo), agent="pusher")


def test_quorum_consumer_vote_does_not_authorize_itself(quorum_store, tmp_path):
    """A quorum voter may execute only when the other voters still form quorum."""
    _local, conn = quorum_store
    _operators(conn, "a", "b", "c")
    repo = register_repo(conn, tmp_path / "q-consumer-voter")
    registry.set_approval_policy(
        conn, repo, actor="a", quorum=True, requester_may_vote=True
    )

    op = _op(repo)
    approval = gate.request_approval(conn, op, "a")
    assert approval["threshold"] == 3
    gate.vote(conn, approval["id"], "a", True)
    gate.vote(conn, approval["id"], "b", True)
    assert gate.vote(conn, approval["id"], "c", True)["status"] == "approved"

    # a's own vote is ignored for authorizing a. The other two operators are
    # the complete eligible set once a is excluded, and 2/3 + 1 of 2 is 2.
    assert gate.approved_instance(conn, op, consumer="a") is not None
    gate.consume_approval(conn, approval["id"], op, agent="a")
    assert gate.get_approval_by_id(conn, approval["id"])["status"] == "consumed"


@pytest.mark.parametrize(("own_vote", "others_needed"), [(False, 4), (True, 3)])
def test_consumer_vote_changes_its_own_bar(
    quorum_store, tmp_path, own_vote, others_needed
):
    """Documented: of five approvers, a voting consumer needs 3 others, else 4."""
    _local, conn = quorum_store
    _operators(conn, "a", "b", "c", "d", "e")
    repo = register_repo(conn, tmp_path / "q-consumer-bar")
    registry.set_approval_policy(
        conn, repo, actor="a", quorum=True, requester_may_vote=True
    )

    op = _op(repo)
    approval = gate.request_approval(conn, op, "a")
    if own_vote:
        gate.vote(conn, approval["id"], "a", True)
    others = ("b", "c", "d", "e")[:others_needed]
    for voter in others:
        assert gate.approved_instance(conn, op, consumer="a") is None
        gate.vote(conn, approval["id"], voter, True)
    assert gate.approved_instance(conn, op, consumer="a") is not None


def test_refusal_does_not_suggest_votes_a_complete_approval_rejects(
    quorum_store, tmp_path
):
    """a's vote completes the quorum, so a is refused and nobody can add votes."""
    _local, conn = quorum_store
    _operators(conn, "a", "b", "c", "d")
    repo = register_repo(conn, tmp_path / "q-complete")
    registry.set_approval_policy(
        conn, repo, actor="a", quorum=True, requester_may_vote=True
    )

    op = _op(repo)
    approval = gate.request_approval(conn, op, "a")
    for voter in ("a", "b", "c"):
        approval = gate.vote(conn, approval["id"], voter, True)
    assert approval["status"] == "approved"

    refusal = gate.approval_refusal(conn, op, consumer="a")
    assert refusal is not None
    assert "takes no further votes" in refusal
    assert "can vote on approval" not in refusal
    with pytest.raises(gate.GateError, match="already approved"):
        gate.vote(conn, approval["id"], "d", True)
    assert gate.approved_instance(conn, op, consumer="d") is not None


def test_status_and_usability_use_the_same_requirement(quorum_store, tmp_path):
    """A non-voting operator carrying out the operation does not lower quorum.

    Five operators are eligible on a worker's request, so 4 are needed. With 3
    yes votes the approval is pending for everyone, including an operator who
    did not vote; it becomes usable exactly when it becomes approved.
    """
    _local, conn = quorum_store
    _operators(conn, "a", "b", "c", "d", "e")
    registry.add_agent(conn, "worker")
    repo = register_repo(conn, tmp_path / "q-consumer")
    registry.set_approval_policy(conn, repo, actor="a", quorum=True)

    op = _op(repo)
    approval = gate.request_approval(conn, op, "worker")
    assert approval["threshold"] == 4
    for voter in ("a", "b", "c"):
        approval = gate.vote(conn, approval["id"], voter, True)
    assert approval["status"] == "pending"
    assert gate.approved_instance(conn, op, consumer="d") is None
    with pytest.raises(gate.GateError, match="not consumable"):
        gate.consume_approval(conn, approval["id"], op, agent="d")

    assert gate.vote(conn, approval["id"], "e", True)["status"] == "approved"
    assert gate.approved_instance(conn, op, consumer="d") is not None
    gate.consume_approval(conn, approval["id"], op, agent="d")


def test_fixed_threshold_is_a_floor(quorum_store, tmp_path):
    _local, conn = quorum_store
    _operators(conn, "a", "b", "c", "d")
    registry.add_agent(conn, "worker")
    repo = register_repo(conn, tmp_path / "q3")
    registry.set_approval_policy(conn, repo, actor="a", quorum=True, threshold=4)
    approval = gate.request_approval(conn, _op(repo), "worker")
    assert approval["threshold"] == 4


def test_new_approver_raises_quorum_for_unused_approvals(quorum_store, tmp_path):
    _local, conn = quorum_store
    _operators(conn, "a", "b")
    registry.add_agent(conn, "worker")
    repo = register_repo(conn, tmp_path / "q4")
    registry.set_approval_policy(conn, repo, actor="a", quorum=True)

    op = _op(repo)
    approval = gate.request_approval(conn, op, "worker")
    gate.vote(conn, approval["id"], "a", True)
    assert gate.vote(conn, approval["id"], "b", True)["status"] == "approved"

    # Two more operators: 2 of 4 no longer meets 2/3 + 1 (3).
    registry.add_agent(conn, "c", role="operator", actor="a")
    registry.add_agent(conn, "d", role="operator", actor="a")
    assert not gate.is_approved(conn, op)
    with pytest.raises(gate.GateError, match=r"now requires 3 \(2/3 \+ 1"):
        gate.consume_approval(conn, approval["id"], op, agent="worker")


def test_quorum_respects_approving_roles(quorum_store, tmp_path):
    _local, conn = quorum_store
    _operators(conn, "a", "b")
    registry.add_agent(conn, "r1", role="reviewer", actor="a")
    registry.add_agent(conn, "r2", role="reviewer", actor="a")
    registry.add_agent(conn, "worker")
    repo = register_repo(conn, tmp_path / "q5")
    registry.set_approval_policy(
        conn, repo, actor="a", quorum=True, roles=["operator", "reviewer"]
    )
    # Operators and reviewers both count: 4 eligible, so 3 are needed.
    approval = gate.request_approval(conn, _op(repo), "worker")
    assert approval["threshold"] == 3

    registry.set_approval_policy(conn, repo, actor="a", roles=["reviewer"])
    other = gate.request_approval(conn, _op(repo, 1), "worker")
    assert other["threshold"] == 2


def test_quorum_off_keeps_fixed_threshold(quorum_store, tmp_path):
    _local, conn = quorum_store
    _operators(conn, "a", "b", "c", "d")
    registry.add_agent(conn, "worker")
    repo = register_repo(conn, tmp_path / "q6")
    approval = gate.request_approval(conn, _op(repo), "worker")
    assert approval["threshold"] == 1
    assert gate.vote(conn, approval["id"], "a", True)["status"] == "approved"


def test_quorum_change_is_audited_and_operator_only(quorum_store, tmp_path):
    _local, conn = quorum_store
    _operators(conn, "a")
    registry.add_agent(conn, "worker")
    repo = register_repo(conn, tmp_path / "q7")
    conn.commit()
    with pytest.raises(registry.RegistryError, match="requires an operator"):
        registry.set_approval_policy(conn, repo, actor="worker", quorum=True)
    conn.rollback()
    registry.set_approval_policy(conn, repo, actor="a", quorum=True)
    row = conn.execute(
        "SELECT detail FROM audit_events WHERE event_type = "
        "'repository.policy_changed' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    detail = store.json_loads(row[0], {})
    assert detail["before"]["quorum"] is False
    assert detail["after"]["quorum"] is True


def test_cli_quorum_policy(quorum_store, tmp_path):
    local, conn = quorum_store
    _operators(conn, "a", "b", "c")
    repo = register_repo(conn, tmp_path / "q8")
    conn.commit()

    def cli(*args):
        env = {**os.environ, "QUORUMGIT_DATA_DIR": str(local.data_dir)}
        env.pop("QUORUMGIT_AGENT", None)
        return subprocess.run(
            [sys.executable, "-m", "quorumgit", *args],
            capture_output=True, text=True, env=env, check=False,
        )

    shown = cli("repo", "policy", repo, "--quorum", "--agent", "a")
    assert shown.returncode == 0, shown.stderr
    assert "2/3 + 1" in shown.stdout
    assert "3 agent(s) hold an approving role" in shown.stdout

    off = cli("repo", "policy", repo, "--no-quorum", "--agent", "a")
    assert "approval threshold: 1" in off.stdout


def _typed_op(repo: str, op_type: str, n: int = 0) -> dict:
    return {"type": op_type, "repository": repo, "n": n}


def test_override_turns_quorum_on_for_one_operation_type(quorum_store, tmp_path):
    _local, conn = quorum_store
    _operators(conn, "a", "b", "c", "d")
    registry.add_agent(conn, "worker")
    repo = register_repo(conn, tmp_path / "q-override-on")
    repo_id = registry.get_repository(conn, repo)["id"]
    registry.set_approval_policy(
        conn, repo, actor="a", operation_type="force_update", quorum=True
    )

    assert registry.approval_policy(conn, repo_id)["quorum"] is False
    assert registry.approval_policy(conn, repo_id, "force_update")["quorum"] is True
    forced = gate.request_approval(conn, _typed_op(repo, "force_update"), "worker")
    assert forced["threshold"] == 3
    plain = gate.request_approval(
        conn, _typed_op(repo, "protected_ref_update"), "worker"
    )
    assert plain["threshold"] == 1


def test_override_turns_quorum_off_and_unset_inherits(quorum_store, tmp_path):
    _local, conn = quorum_store
    _operators(conn, "a", "b", "c", "d")
    registry.add_agent(conn, "worker")
    repo = register_repo(conn, tmp_path / "q-override-off")
    repo_id = registry.get_repository(conn, repo)["id"]
    registry.set_approval_policy(conn, repo, actor="a", quorum=True)
    registry.set_approval_policy(
        conn, repo, actor="a", operation_type="out_of_scope_push", quorum=False
    )
    # An override that sets only the threshold keeps inheriting quorum mode.
    registry.set_approval_policy(
        conn, repo, actor="a", operation_type="ref_delete", threshold=2
    )

    overrides = registry.operation_policy_overrides(conn, repo_id)
    assert overrides["out_of_scope_push"]["quorum"] is False
    assert overrides["ref_delete"]["quorum"] is None
    unscoped = gate.request_approval(
        conn, _typed_op(repo, "out_of_scope_push"), "worker"
    )
    assert unscoped["threshold"] == 1
    delete = gate.request_approval(conn, _typed_op(repo, "ref_delete"), "worker")
    assert delete["threshold"] == 3

    with pytest.raises(registry.RegistryError, match="--quorum"):
        registry.set_approval_policy(
            conn, repo, actor="a", operation_type="ref_delete",
            inherit=True, quorum=True,
        )


def test_stale_quorum_approval_reopens_for_the_missing_votes(quorum_store, tmp_path):
    """New approvers raise quorum; the next eligible vote reopens and decides it."""
    _local, conn = quorum_store
    _operators(conn, "a", "b")
    registry.add_agent(conn, "worker")
    repo = register_repo(conn, tmp_path / "q-reopen")
    registry.set_approval_policy(conn, repo, actor="a", quorum=True)

    op = _op(repo)
    approval = gate.request_approval(conn, op, "worker")
    gate.vote(conn, approval["id"], "a", True)
    assert gate.vote(conn, approval["id"], "b", True)["status"] == "approved"

    # With four operators, 2 of 4 is below 2/3 + 1 (3): the approval is stale.
    registry.add_agent(conn, "c", role="operator", actor="a")
    registry.add_agent(conn, "d", role="operator", actor="a")
    assert gate.vote(conn, approval["id"], "c", True)["status"] == "approved"
    gate.consume_approval(conn, approval["id"], op, agent="worker")


def test_cli_shows_quorum_on_an_override(quorum_store, tmp_path):
    local, conn = quorum_store
    _operators(conn, "a", "b", "c")
    repo = register_repo(conn, tmp_path / "q-cli-override")
    conn.commit()

    env = {**os.environ, "QUORUMGIT_DATA_DIR": str(local.data_dir)}
    env.pop("QUORUMGIT_AGENT", None)

    def cli(*args: str) -> subprocess.CompletedProcess:
        result = subprocess.run(
            [sys.executable, "-m", "quorumgit", *args],
            env=env, capture_output=True, text=True, check=False,
        )
        assert result.returncode == 0, result.stderr
        return result

    shown = cli(
        "repo", "policy", repo, "--operation", "force_update", "--quorum",
        "--agent", "a",
    )
    assert "force_update (override): threshold 2/3 + 1" in shown.stdout
    listing = cli("repo", "policy", repo)
    assert "approval threshold: 1" in listing.stdout
    assert "  force_update: threshold 2/3 + 1" in listing.stdout
