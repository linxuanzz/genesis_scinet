"""Find network reservations affected by observed or scheduled link problems."""

from dataclasses import dataclass
from datetime import datetime

from ..context.context import AgentContext, Committed
from ..models.schemas import FLOW_ALERTS, Cause, RateSegment, TelemetryAlert, Tick
from ..shared.link_state import apply_link_alert, refresh
from ..state.ledger import EPS_GBPS, CapacityLedger


@dataclass(frozen=True)
class SlotDamage:
    link_id: str
    start: datetime
    end: datetime
    observed_gbps: float
    own_gbps: float
    up: bool


@dataclass(frozen=True)
class Deviation:
    committed: Committed
    cause: Cause
    links: tuple[str, ...]
    damage: tuple[SlotDamage, ...]
    measured_gbps: float | None = None
    needs_transfer_status: bool = False

    @property
    def commitment_id(self) -> str:
        return self.committed.commitment.commitment_id


@dataclass(frozen=True)
class Detection:
    deviations: list[Deviation]
    checked: list[str]
    refreshed: list[str]


def detect_deviations(ctx: AgentContext, event: Tick | TelemetryAlert, now: datetime) -> Detection:
    """Inspect live reservations directly. Only flow alerts supply a per-transfer rate."""
    commitments = [c for c in ctx.committed() if c.reserved_offer.placement.end > now]
    if isinstance(event, Tick):
        return inspect_bookings(ctx, commitments, now)
    if event.kind in FLOW_ALERTS:
        return detect_flow_alert(ctx, commitments, event, now)

    links = set(apply_link_alert(ctx, event, now))
    concerned = [c for c in commitments if links.intersection(c.reserved_offer.placement.path)]
    return inspect_bookings(ctx, concerned, now, links, event)


def inspect_bookings(ctx: AgentContext, commitments: list[Committed], now: datetime,
                     force: set[str] | None = None, alert: TelemetryAlert | None = None) -> Detection:
    spans = [(c.reserved_offer.placement.path, c.reserved_offer.placement.start, c.reserved_offer.placement.end)
             for c in commitments]
    refreshed = refresh(ctx, spans, now, force=force or (), alert=alert)
    deviations = []
    for committed in commitments:
        damage = damaged_slots(ctx.ledger, committed, now)
        if damage:
            deviations.append(network_deviation(committed, damage))
        else:
            previous = ctx.failed_repairs.get(committed.commitment.commitment_id)
            if previous is not None and previous.conditions.cause != "unlocated":
                ctx.forget_repair(committed.commitment.commitment_id)
    return Detection(deviations, [c.commitment.commitment_id for c in commitments], refreshed)


def detect_flow_alert(ctx: AgentContext, commitments: list[Committed], event: TelemetryAlert,
                      now: datetime) -> Detection:
    target = next((c for c in commitments if c.reserved_offer.instance_id == event.flow_id), None)
    if target is None:
        return Detection([], [], [])
    commitment = target.commitment
    checked = [commitment.commitment_id]
    measured = 0.0 if event.kind == "flow_stalled" else event.measured_gbps
    booked = reserved_rate(commitment.rate_profile, now)
    if not is_short(booked, measured, ctx.cfg.progress_lag_tolerance):
        previous = ctx.failed_repairs.get(commitment.commitment_id)
        if previous is not None and previous.conditions.cause == "unlocated":
            ctx.forget_repair(commitment.commitment_id)
        return Detection([], checked, [])

    path = target.reserved_offer.placement.path
    slot = ctx.ledger.current_slot(now)
    if slot is None:
        return Detection([], checked, [])

    if measured == 0:
        # A zero rate can also belong to a transfer that finished or has yet to start.
        status = "unknown"
        if ctx.transfer_status_source is not None:
            try:
                status = ctx.transfer_status_source.transfer_status(commitment.workflow_id, commitment.transfer_id, now)
            except Exception:
                status = "unknown"
        if ctx.commitments.get(commitment.commitment_id) != commitment:
            return Detection([], checked, [])
        if status in {"finished", "not_started"}:
            previous = ctx.reported_unresolved.get(commitment.commitment_id)
            if previous is not None and previous.cause == "unlocated":
                ctx.forget_repair(commitment.commitment_id)
            return Detection([], checked, [])
        if status != "running":
            return Detection([Deviation(target, "unlocated", (), (), measured, needs_transfer_status=True)], checked, [])

    until = ctx.ledger.slot_start(slot + 1)
    refreshed = refresh(ctx, [(path, now, until)], now, force=path)
    damage = damaged_slots(ctx.ledger, target, now, until=until)
    if not damage:
        return Detection([Deviation(target, "unlocated", (), (), measured)], checked, refreshed)

    # A flow alert can reveal a link problem shared by other reservations.
    links = {item.link_id for item in damage}
    concerned = [c for c in commitments if links.intersection(c.reserved_offer.placement.path)]
    found = inspect_bookings(ctx, concerned, now)
    deviations = [network_deviation(item.committed, item.damage, measured)
                  if item.commitment_id == commitment.commitment_id else item for item in found.deviations]
    return Detection(deviations, found.checked, sorted(set(refreshed) | set(found.refreshed)))


def network_deviation(committed: Committed, damage: tuple[SlotDamage, ...],
                      measured_gbps: float | None = None) -> Deviation:
    damaged_links = {item.link_id for item in damage}
    links = tuple(link for link in committed.reserved_offer.placement.path if link in damaged_links)
    cause = "link_down" if any(not item.up for item in damage) else "Capacity_Shortfall"
    return Deviation(committed, cause, links, damage, measured_gbps)


def is_short(expected: float, actual: float, tolerance: float) -> bool:
    return expected - actual > tolerance * expected


def reserved_rate(profile: list[RateSegment], now: datetime) -> float:
    return next((segment.gbps for segment in profile if segment.start <= now < segment.end), 0.0)


def damaged_slots(ledger: CapacityLedger, committed: Committed, now: datetime,
                  until: datetime | None = None) -> tuple[SlotDamage, ...]:
    """Find booked slots that remain in the requested time range and cannot support all bookings."""
    booking = ledger.booking(committed.reserved_offer.booking_id)
    damage = []
    for slot in sorted(booking.slot_gbps):
        start, end = ledger.slot_start(slot), ledger.slot_start(slot + 1)
        if end <= now or (until is not None and start >= until):
            continue
        for link in booking.path:
            observed, own = ledger.observed(link, slot), ledger.own(link, slot)
            if not observed.up or observed.gbps < own - EPS_GBPS:
                damage.append(SlotDamage(link, start, end, observed.gbps, own, observed.up))
    return tuple(damage)
