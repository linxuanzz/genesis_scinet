"""Repair network reservations while the scheduler owns application progress and deadlines."""

import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Literal, Protocol

from ..adapters.sense import SenseError, cancel_instances
from ..context.context import AgentContext, Committed, FailedRepair, RepairConditions, ReservedOffer
from ..models.schemas import Cause, Commitment, DeviationReport, RepairAction
from ..models.topology import Path
from ..shared.link_state import refresh
from ..shared.operations import modify_held, open_circuit, record_change
from ..state.ledger import EPS_GBPS, InsufficientCapacity
from .detection import Deviation, damaged_slots, network_deviation
from .negotiation import Candidate, Modification, approve, candidate

Step = Literal["reroute", "borrow"]
TriageVerdict = Literal["retry_deferred", "repair"]
NOTHING_TO_TRY = "no local repair can preserve the network reservation"
UNLOCATED = "no link problem located; scheduler must assess the transfer"


@dataclass(frozen=True)
class RepairPlan:
    deviation: Deviation
    steps: list[Step]


@dataclass(frozen=True)
class RepairResult:
    deviation: Deviation
    committed: Committed
    action: RepairAction | None = None
    lent_to: str | None = None
    tried: tuple[str, ...] = ()

    @property
    def commitment(self) -> Commitment:
        return self.committed.commitment

    @property
    def outcome(self) -> Literal["repaired", "unresolved"]:
        return "unresolved" if self.action is None else "repaired"


@dataclass
class Triage:
    retry_deferred: list[str] = field(default_factory=list)
    to_repair: list[Deviation] = field(default_factory=list)
    conditions: dict[str, RepairConditions] = field(default_factory=dict)
    refreshed: set[str] = field(default_factory=set)


class RuntimePolicy(Protocol):
    def triage(self, ctx: AgentContext, deviation: Deviation, conditions: RepairConditions,
               now: datetime) -> TriageVerdict: ...
    def plan_local_repair(self, ctx: AgentContext, deviation: Deviation, now: datetime) -> list[Step]: ...


class RulePolicy:
    def triage(self, ctx: AgentContext, deviation: Deviation, conditions: RepairConditions,
               now: datetime) -> TriageVerdict:
        failed = ctx.failed_repairs.get(deviation.commitment_id)
        if failed is not None and failed.conditions == conditions and now < failed.retry_after:
            return "retry_deferred"
        return "repair"

    def plan_local_repair(self, ctx: AgentContext, deviation: Deviation, now: datetime) -> list[Step]:
        steps: list[Step] = []
        if alternate_paths(ctx, deviation):
            steps.append("reroute")
        if deviation.cause == "Capacity_Shortfall" and lenders(ctx, deviation, now):
            steps.append("borrow")
        return steps


def forget_changed_commitments(ctx: AgentContext, now: datetime) -> None:
    live = {c.commitment.commitment_id: c.commitment for c in ctx.committed()
            if c.reserved_offer.placement.end > now}
    for commitment_id, failed in list(ctx.failed_repairs.items()):
        if live.get(commitment_id) != failed.conditions.commitment:
            ctx.forget_repair(commitment_id)
    for commitment_id, report in list(ctx.reported_unresolved.items()):
        if live.get(commitment_id) != report.commitment:
            ctx.forget_repair(commitment_id)
    for commitment_id in ctx.last_reroute.keys() - live.keys():
        del ctx.last_reroute[commitment_id]


def alternate_paths(ctx: AgentContext, deviation: Deviation) -> list[Path]:
    offer = deviation.committed.reserved_offer
    damaged = set(deviation.links)
    return [path for path in ctx.topology.paths(offer.request.src, offer.request.dst, ctx.cfg.max_paths)
            if path != offer.placement.path and not damaged.intersection(path)]


def lenders(ctx: AgentContext, deviation: Deviation, now: datetime) -> list[Committed]:
    if deviation.cause != "Capacity_Shortfall":
        return []
    offer = deviation.committed.reserved_offer
    candidates = []
    for item in ctx.committed():
        other = item.reserved_offer
        if (other.request.priority >= offer.request.priority or other.placement.end <= now
                or item.commitment.commitment_id in ctx.reported_unresolved):
            continue
        if any(damage.link_id in other.placement.path
               and max(damage.start, now, other.placement.start) < min(damage.end, other.placement.end)
               for damage in deviation.damage):
            candidates.append(item)
    return sorted(candidates, key=lambda item: item.reserved_offer.request.priority)


def reroute_ready(ctx: AgentContext, commitment_id: str, now: datetime) -> bool:
    last = ctx.last_reroute.get(commitment_id)
    return last is None or (now - last).total_seconds() >= ctx.cfg.reroute_cooldown_seconds


def repair_conditions(ctx: AgentContext, deviation: Deviation, now: datetime) -> tuple[RepairConditions, list[str]]:
    commitment = deviation.committed.commitment
    if deviation.cause == "unlocated":
        return RepairConditions(deviation.cause, (), commitment, False, (), (), ()), []
    placement = deviation.committed.reserved_offer.placement
    paths = (placement.path, *alternate_paths(ctx, deviation))
    possible_lenders = lenders(ctx, deviation, now)
    spans = [(path, placement.start, placement.end) for path in paths[1:]]
    spans += [(item.reserved_offer.placement.path, item.reserved_offer.placement.start,
               item.reserved_offer.placement.end) for item in possible_lenders]
    refreshed = refresh(ctx, spans, now)
    spans.append((placement.path, placement.start, placement.end))
    slots = {(link, slot) for path, start, end in spans if max(start, now) < end
             for link in path for slot in ctx.ledger.slots_covering(max(start, now), end)}
    capacity = tuple((link, slot, ctx.ledger.observed(link, slot).up,
                      ctx.ledger.observed(link, slot).gbps, ctx.ledger.own(link, slot))
                     for link, slot in sorted(slots))
    return RepairConditions(deviation.cause, deviation.links, commitment,
                            ctx.transfer_controller is not None and reroute_ready(ctx, deviation.commitment_id, now),
                            paths, capacity, tuple(item.commitment for item in possible_lenders)), refreshed


def triage_all(ctx: AgentContext, policy: RuntimePolicy, deviations: list[Deviation], now: datetime) -> Triage:
    triaged = Triage()
    for deviation in deviations:
        conditions, refreshed = repair_conditions(ctx, deviation, now)
        triaged.conditions[deviation.commitment_id] = conditions
        triaged.refreshed.update(refreshed)
        previous = ctx.reported_unresolved.get(deviation.commitment_id)
        new_observation = (previous is None or previous.measured_gbps != deviation.measured_gbps
                           or previous.needs_transfer_status != deviation.needs_transfer_status)
        if deviation.cause == "unlocated" and new_observation:
            triaged.to_repair.append(deviation)
        elif policy.triage(ctx, deviation, conditions, now) == "retry_deferred":
            triaged.retry_deferred.append(deviation.commitment_id)
        else:
            triaged.to_repair.append(deviation)
    return triaged


def plan_all(ctx: AgentContext, policy: RuntimePolicy, deviations: list[Deviation], now: datetime) -> list[RepairPlan]:
    by_priority = sorted(deviations, key=lambda item: -item.committed.reserved_offer.request.priority)
    return [RepairPlan(item, [] if item.cause == "unlocated" else policy.plan_local_repair(ctx, item, now))
            for item in by_priority]


def unresolved_result(deviation: Deviation, tried: tuple[str, ...] = ()) -> RepairResult:
    if not tried:
        tried = (UNLOCATED if deviation.cause == "unlocated" else NOTHING_TO_TRY,)
    return RepairResult(deviation, deviation.committed, tried=tried)


def execute(ctx: AgentContext, plans: list[RepairPlan], now: datetime) -> list[RepairResult]:
    results = []
    changed: set[str] = set()
    for plan in plans:
        deviation = plan.deviation
        if deviation.commitment_id in changed:
            continue  # Already handled in this batch as part of a scheduler-approved allocation.
        if deviation.cause == "unlocated":
            results.append(unresolved_result(deviation))
            continue
        live = next((c for c in ctx.committed() if c.commitment.commitment_id == deviation.commitment_id), None)
        if live != deviation.committed:
            continue  # The next event will evaluate the replacement.
        damage = damaged_slots(ctx.ledger, live, now)
        if not damage:
            ctx.forget_repair(deviation.commitment_id)
            continue
        deviation = network_deviation(live, damage, deviation.measured_gbps)
        tried = []
        for step in plan.steps:
            if step == "borrow" and deviation.cause != "Capacity_Shortfall":
                continue
            repaired, failure = REPAIR_STEPS[step](ctx, deviation, now)
            results.extend(repaired)
            changed.update(result.commitment.commitment_id for result in repaired)
            if failure is None:
                break
            tried.append(f"{step}: {failure}")
        else:
            if damaged_slots(ctx.ledger, live, now):
                results.append(unresolved_result(deviation, tuple(tried)))
            else:
                ctx.forget_repair(deviation.commitment_id)
    return results


def reroute(ctx: AgentContext, deviation: Deviation, now: datetime) -> tuple[list[RepairResult], str | None]:
    # step1: Require a transfer controller and check the reroute cooldown.
    if ctx.transfer_controller is None:
        return [], "no transfer controller connected to confirm the switch"
    if not reroute_ready(ctx, deviation.commitment_id, now):
        return [], "reroute cooldown has not elapsed"

    # step2: Keep the original rate and end time. Reserve only the unelapsed part of the window.
    committed = deviation.committed
    reservation = ctx.reservations[committed.reserve_id]
    offer = committed.reserved_offer
    paths = alternate_paths(ctx, deviation)
    base = replace(offer.placement, start=max(now, offer.placement.start))
    if base.start >= base.end:
        return [], "the reservation window has ended"

    # step3: Try alternate paths until one can support the reservation and SENSE accepts it.
    refresh(ctx, [(path, base.start, base.end) for path in paths], now)
    failure = "no other path can preserve the reserved rate and time window"
    for path in paths:
        placement = replace(base, path=path)
        new_id = ctx.new_id(f"{reservation.reserve_id}/{offer.offer_id}/reroute")
        try:
            new_offer = open_circuit(ctx, offer, placement, booking_id=new_id, alias=new_id, now=now)
        except (InsufficientCapacity, SenseError) as error:
            failure = str(error)
            continue

        # step4: Confirm the transfer switch. If it fails, discard the new circuit.
        try:
            switched = ctx.transfer_controller.switch(offer.instance_id, new_offer.instance_id, now)
        except Exception as error:
            switched = False
            failure = f"transfer switch failed: {error}"
        else:
            failure = "transfer switch was not confirmed"
        if not switched:
            discard_circuit(ctx, new_offer, now)
            return [], failure

        # step5: Record the confirmed binding before releasing the old circuit.
        commitment = record_change(ctx, reservation, offer, new_offer)
        ctx.last_reroute[deviation.commitment_id] = now
        discard_circuit(ctx, offer, now)
        return [RepairResult(deviation, Committed(commitment, committed.reserve_id, new_offer), "reroute")], None

    # step6: Report the failure after all alternate paths have been tried.
    return [], failure


def discard_circuit(ctx: AgentContext, offer: ReservedOffer, now: datetime) -> None:
    _, failed = cancel_instances(ctx.sense, [offer.instance_id], now)
    if failed:
        ctx.orphans[offer.instance_id] = offer.booking_id
    else:
        ctx.ledger.free(offer.booking_id)


def borrow(ctx: AgentContext, deviation: Deviation, now: datetime) -> tuple[list[RepairResult], str | None]:
    """Offer reduced lender rates to restore the original target reservation."""
    candidates: list[Candidate] = []
    reductions: list[Modification] = []
    step = ctx.cfg.rate_step_gbps
    target = deviation.committed
    shared_damage = {(damage.link_id, damage.start) for damage in deviation.damage}
    for lender in lenders(ctx, deviation, now):
        if any((damage.link_id, damage.start) not in shared_damage
               for damage in damaged_slots(ctx.ledger, lender, now)):
            continue
        offer = lender.reserved_offer
        placement = offer.placement
        floor = max(step, offer.request.min_useful_rate_gbps or 0)
        rates = [multiple * step for multiple in range(math.ceil((placement.gbps - EPS_GBPS) / step) - 1,
                                                       math.ceil(floor / step) - 1, -1)]
        if not rates:
            continue
        for rate in rates:
            change = Modification(lender, replace(placement, gbps=rate))
            proposal = candidate(ctx, target, (*reductions, change), now)
            if proposal is not None:
                candidates.append(proposal)
                break
        if not candidates:
            reductions.append(change)
    if not candidates:
        return [], "no feasible reduction restores the reservation"
    approved, failure = approve(ctx, candidates, now)
    if approved is None:
        return [], failure

    applied: list[tuple[Modification, Committed]] = []
    for change in approved.modifications:
        item = change.committed
        try:
            offer, commitment = modify_held(ctx, ctx.reservations[item.reserve_id], item.reserved_offer,
                                           change.placement, now)
        except (InsufficientCapacity, SenseError) as error:
            retained = []
            for previous, new in reversed(applied):
                reservation = ctx.reservations[new.reserve_id]
                placement = previous.committed.reserved_offer.placement
                refresh(ctx, [(placement.path, placement.start, placement.end)], now, force=placement.path)
                try:
                    modify_held(ctx, reservation, new.reserved_offer, placement, now)
                except (InsufficientCapacity, SenseError) as rollback_error:
                    lender_deviation = replace(deviation, committed=new, measured_gbps=None)
                    retained.append(unresolved_result(lender_deviation, (f"loan rollback failed: {rollback_error}",)))
            suffix = f"; rollback failed for {[r.commitment.commitment_id for r in retained]}" if retained else ""
            return retained, f"approved borrow execution failed: {error}{suffix}"
        applied.append((change, Committed(commitment, item.reserve_id, offer)))

    results = [RepairResult(deviation, new, "lend", deviation.commitment_id) for _, new in applied]
    results.append(RepairResult(deviation, target, "restore"))
    return results, None


REPAIR_STEPS = {"reroute": reroute, "borrow": borrow}


def report(ctx: AgentContext, results: list[RepairResult], conditions: dict[str, RepairConditions],
           now: datetime) -> dict[Cause, list[DeviationReport]]:
    by_cause: dict[Cause, list[DeviationReport]] = {}
    for result in results:
        commitment = result.commitment
        commitment_id = commitment.commitment_id
        deviation = result.deviation
        offer = result.committed.reserved_offer
        message = DeviationReport(commitment_id=commitment_id, transfer_id=commitment.transfer_id,
                                  workflow_id=commitment.workflow_id, cause=deviation.cause, links=list(deviation.links),
                                  outcome=result.outcome, action=result.action, lent_to=result.lent_to,
                                  measured_gbps=deviation.measured_gbps if result.lent_to is None else None,
                                  needs_transfer_status=deviation.needs_transfer_status,
                                  latest_finish=offer.request.window.latest_finish, commitment=commitment)
        if result.action is None:
            before = conditions.get(commitment_id)
            if before is not None and before.commitment == commitment:
                ctx.failed_repairs[commitment_id] = FailedRepair(
                    before, now + timedelta(seconds=ctx.cfg.repair_retry_seconds))
            if ctx.reported_unresolved.get(commitment_id) == message:
                continue
            ctx.reported_unresolved[commitment_id] = message
        else:
            ctx.forget_repair(commitment_id)
        by_cause.setdefault(deviation.cause, []).append(message)
    return by_cause
