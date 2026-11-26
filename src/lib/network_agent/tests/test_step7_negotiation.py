"""Scheduler approval and safe circuit handoff."""

from copy import deepcopy
from datetime import timedelta

import pytest

from ..src.adapters.sense import SenseError
from ..src.models.schemas import RepairDecision
from .helpers import L1, L2, L4, TICK, runtime, t
from .test_step7_repair import setup_borrow, tight, two_priorities

class Scheduler:
    def __init__(self, decide):
        self.decide = decide
        self.calls = []

    def choose(self, proposals, now):
        self.calls.append(proposals)
        return self.decide(proposals, now)


def test_reroute_confirms_handoff_before_cancelling_old_circuit(tight):
    net, ctx = tight
    controller = ctx.transfer_controller

    class CheckSwitch:
        def switch(self, old, new, now):
            assert ctx.sense.state(old).state == ctx.sense.state(new).state == "committed"
            assert ctx.commitments["cmt-1"].circuit_id == old
            return controller.switch(old, new, now)

    ctx.transfer_controller = CheckSwitch()
    out = runtime(ctx, TICK, t(10))
    assert out["reports"]["Capacity_Shortfall"][0].action == "reroute"
    assert net._flows["si-1"].stop == t(10) and "si-2" in net._flows
    assert ctx.sense.state("si-1").state == "cancelled"


@pytest.mark.parametrize("mode", ["reject", "exception", "missing"])
def test_unconfirmed_handoff_preserves_old_circuit_and_returns_new_capacity(tight, mode):
    _, ctx = tight
    before = ctx.commitments.copy()

    class FailedSwitch:
        def switch(self, old, new, now):
            if mode == "exception":
                raise RuntimeError("switch failed without moving the transfer")
            return False

    ctx.transfer_controller = None if mode == "missing" else FailedSwitch()
    out = runtime(ctx, TICK, t(10))
    assert out["repair_results"][0].outcome == "unresolved"
    assert ctx.commitments == before and ctx.sense.state("si-1").state == "committed"
    slot = ctx.ledger.slots_covering(t(10), t(11))[0]
    assert ctx.ledger.own(L4, slot) == 0


def test_reroute_cooldown_blocks_repeated_switches(tight):
    _, ctx = tight
    ctx.last_reroute["cmt-1"] = t(10) - timedelta(seconds=1)
    out = runtime(ctx, TICK, t(10))
    assert "cooldown" in out["repair_results"][0].tried[-1]
    assert ctx.commitments["cmt-1"].circuit_id == "si-1"


def test_reroute_does_not_keep_a_shared_damaged_hop(tight):
    net, ctx = tight
    net.add_background(L1, t(9, 30), t(12), 90)
    out = runtime(ctx, TICK, t(10))
    assert out["repair_results"][0].outcome == "unresolved"
    assert list(ctx.sense._states) == ["si-1"]


@pytest.mark.parametrize("accept", [False, True])
def test_borrow_proposes_complete_plans_without_changing_live_allocations(two_priorities, accept):
    _, ctx, *_ = two_priorities
    original = ctx.commitments.copy()
    bookings = deepcopy(ctx.ledger._bookings)

    def decide(plans, now):
        assert ctx.commitments == original and ctx.ledger._bookings == bookings
        assert all(plan.kind == "borrow" for plan in plans)
        for plan in plans:
            assert {c.commitment_before.commitment_id for c in plan.changes} == {"cmt-1", "cmt-2"}
            assert plan.target_action == "restore"
            assert all(c.predicted_finish_after is None for c in plan.changes)
        # Exercise selection of a different complete candidate, not always the first one.
        return RepairDecision(proposal_id=plans[-1].proposal_id if accept else None)

    ctx.repair_coordinator = Scheduler(decide)
    out = runtime(ctx, TICK, t(10))
    assert ctx.repair_coordinator.calls
    if accept:
        chosen = ctx.repair_coordinator.calls[-1][-1]
        for change in chosen.changes:
            assert ctx.commitments[change.commitment_before.commitment_id].rate_profile == change.rate_profile_after
    else:
        assert ctx.commitments == original and ctx.ledger._bookings == bookings
        assert out["repair_results"][0].outcome == "unresolved"


def test_borrow_rechecks_capacity_after_approval(two_priorities):
    net, ctx, *_ = two_priorities
    original = ctx.commitments.copy()

    def decide(plans, now):
        net.add_background(L2, t(10), t(11), 40)
        return RepairDecision(proposal_id=plans[0].proposal_id)

    ctx.repair_coordinator = Scheduler(decide)
    out = runtime(ctx, TICK, t(10))
    assert ctx.commitments == original
    assert "no longer feasible" in out["repair_results"][0].tried[-1]


@pytest.mark.parametrize("recovered", [False, True])
def test_borrow_rolls_back_partial_execution_or_reports_it(monkeypatch, recovered):
    net, ctx = setup_borrow([30, 30], 60)
    original = ctx.commitments.copy()
    real_modify = ctx.sense.modify

    def decide(plans, now):
        assert len(plans[0].changes) == 3
        return RepairDecision(proposal_id=plans[0].proposal_id)

    def fail_second_lender(instance, intent, now):
        if instance == "si-2":
            if recovered:
                net._background[L2].clear()
            raise SenseError("modify", "injected")
        return real_modify(instance, intent, now)

    ctx.repair_coordinator = Scheduler(decide)
    monkeypatch.setattr(ctx.sense, "modify", fail_second_lender)
    out = runtime(ctx, TICK, t(10))
    if recovered:
        assert ctx.commitments == original
    else:
        assert ctx.commitments["cmt-1"].rate_profile[0].gbps == 10
        assert ctx.commitments["cmt-3"] == original["cmt-3"]
        reports = {item.commitment_id: item for item in out["reports"]["Capacity_Shortfall"]}
        assert reports["cmt-1"].outcome == reports["cmt-3"].outcome == "unresolved"
        assert any("rollback failed" in reason for result in out["repair_results"] for reason in result.tried)
        slot = ctx.ledger.current_slot(t(10))
        actual = [ctx.ledger.booking(item.reserved_offer.booking_id).slot_gbps[slot] for item in ctx.committed()]
        assert actual == [10, 30, 40]


def test_two_lenders_can_restore_the_original_rate():
    _, ctx = setup_borrow([30, 30], 60)
    out = runtime(ctx, TICK, t(10))
    assert [report.action for report in out["reports"]["Capacity_Shortfall"]] == ["lend", "lend", "restore"]
    assert [ctx.commitments[f"cmt-{i}"].rate_profile[0].gbps for i in range(1, 4)] == [10, 10, 40]
