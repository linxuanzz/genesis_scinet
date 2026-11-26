"""Propose network allocations, then revalidate the scheduler's choice before execution."""

from dataclasses import dataclass
from datetime import datetime

from ..context.context import AgentContext, Committed
from ..models.schemas import RepairChange, RepairDecision, RepairProposal
from ..planning.placement import Placement
from ..shared.link_state import refresh
from ..state.ledger import InsufficientCapacity
from .detection import damaged_slots


@dataclass(frozen=True)
class Modification:
    committed: Committed
    placement: Placement


@dataclass(frozen=True)
class Candidate:
    proposal: RepairProposal
    target: Committed
    modifications: tuple[Modification, ...]


def check_modifications(ctx: AgentContext, target: Committed, modifications: tuple[Modification, ...],
                        now: datetime) -> None:
    trial = ctx.ledger.fork()
    for change in modifications:
        trial.replace(change.committed.reserved_offer.booking_id, change.placement.rate_profile, now)
    if damaged_slots(trial, target, now):
        raise ValueError("proposed allocation does not restore the target's reserved rate")
    if any(damaged_slots(trial, change.committed, now) for change in modifications):
        raise ValueError("a reduced allocation still exceeds link capacity")


def candidate(ctx: AgentContext, target: Committed, modifications: tuple[Modification, ...],
              now: datetime) -> Candidate | None:
    try:
        check_modifications(ctx, target, modifications, now)
    except (InsufficientCapacity, ValueError):
        return None
    details = []
    for change in (*modifications, Modification(target, target.reserved_offer.placement)):
        offer = change.committed.reserved_offer
        details.append(RepairChange(commitment_before=change.committed.commitment, path=list(change.placement.path),
                                     rate_profile_after=change.placement.rate_profile,
                                     latest_finish=max(offer.request.window.latest_finish, offer.placement.end)))
    proposal = RepairProposal(proposal_id=ctx.new_id("repair"), kind="borrow",
                              target_commitment_id=target.commitment.commitment_id, target_action="restore",
                              effective_at=now, changes=details)
    return Candidate(proposal, target, modifications)


def approve(ctx: AgentContext, candidates: list[Candidate], now: datetime) -> tuple[Candidate | None, str | None]:
    """An approval grants only the selected allocation, while its assumptions still hold."""
    proposals = [plan.proposal for plan in candidates]
    ctx.repair_proposals.extend(proposals)
    if ctx.repair_coordinator is None:
        return None, "scheduler approval required; no coordinator connected"
    try:
        response = ctx.repair_coordinator.choose(proposals, now)
        decision = RepairDecision() if response is None else RepairDecision.model_validate(response)
    except Exception as error:
        return None, f"scheduler decision failed: {error}"
    if decision.proposal_id is None:
        return None, f"scheduler rejected: {decision.reason or 'no acceptable plan'}"
    chosen = next((plan for plan in candidates if plan.proposal.proposal_id == decision.proposal_id), None)
    if chosen is None:
        return None, "scheduler selected an unknown proposal"
    if decision.latest_finish is not None and chosen.target.reserved_offer.placement.end > decision.latest_finish:
        return None, "the target's reservation ends after the scheduler's new deadline"

    involved = [chosen.target, *(change.committed for change in chosen.modifications)]
    current = {item.commitment.commitment_id: item for item in ctx.committed()}
    if any(current.get(item.commitment.commitment_id) != item for item in involved):
        return None, "commitment changed while awaiting approval"
    placements = [item.reserved_offer.placement for item in involved]
    spans = [(placement.path, placement.start, placement.end) for placement in placements]
    refresh(ctx, spans, now, force={link for placement in placements for link in placement.path})
    if not damaged_slots(ctx.ledger, chosen.target, now):
        return None, "the original reservation is already supported"
    try:
        check_modifications(ctx, chosen.target, chosen.modifications, now)
    except (InsufficientCapacity, ValueError) as error:
        return None, f"approved plan is no longer feasible: {error}"
    return chosen, None
