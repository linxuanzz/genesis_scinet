"""Refresh the ledger from current measurements and known network schedules."""

from collections.abc import Iterable
from datetime import datetime, timedelta

from ..context.context import AgentContext, LinkState
from ..models.schemas import LinkSample, TelemetryAlert
from ..models.topology import Path, Topology
from ..state.ledger import Observation


def alerted_links(topology: Topology, link_id: str) -> list[str]:
    """A physical link ID addresses both directions; a directed ID addresses only one."""
    return sorted(directed for directed, link in topology.links.items() if link_id in (directed, link.link_id))


def peak_gbps(usages: list[tuple[datetime, datetime, float]], start: datetime, end: datetime) -> float:
    instants = {start, *(a for a, _, _ in usages if start < a < end)}
    return max(sum(gbps for a, b, gbps in usages if a <= at < b) for at in instants)


def apply_link_alert(ctx: AgentContext, event: TelemetryAlert, now: datetime) -> list[str]:
    """Record hard state changes before reading the affected bookings, including when none exist."""
    if event.link_id is None or event.start > now:
        return []
    if event.kind == "link_down" and event.end is not None and event.end <= now:
        return []
    links = []
    for link in alerted_links(ctx.topology, event.link_id):
        previous = ctx.link_states.get(link)
        if event.kind in {"link_down", "link_up"}:
            up = event.kind == "link_up"
            if previous is not None and previous.up != up and event.observed_at < previous.observed_at:
                continue
            if previous is not None and previous.changed_at > event.start:
                if previous.up != up:
                    continue
            else:
                end = None if up else event.end or maintenance_end(ctx, link, now)
                ctx.link_states[link] = LinkState(up, event.start, now, end)
        elif previous is not None and previous.changed_at > event.observed_at:
            continue
        links.append(link)
    return links


def maintenance_end(ctx: AgentContext, link: str, now: datetime) -> datetime | None:
    active = ctx.forecast_inputs.planned_outages(link, now, now + timedelta(microseconds=1))
    return max((end for start, end in active if start <= now < end), default=None)


def refresh(ctx: AgentContext, spans: Iterable[tuple[Path, datetime, datetime]], now: datetime,
            force: Iterable[str] = (), alert: TelemetryAlert | None = None) -> list[str]:
    """Measure now; use the maintenance calendar and registered reservations for later slots.

    An outage without a known end stays open until recovery is observed. Other future slots
    use topology capacity minus registered reservations.
    """
    ledger = ctx.ledger
    current = ledger.current_slot(now)
    forced = set(force)
    slots_by_link: dict[str, set[int]] = {link: set() for link in forced}
    if current is not None:
        for slots in slots_by_link.values():
            slots.add(current)
    for path, start, end in spans:
        start, end = max(start, now, ledger.origin), min(end, ledger.horizon_end)
        if start < end:
            slots = ledger.slots_covering(start, end)
            for link in path:
                slots_by_link.setdefault(link, set()).update(slots)
    if current is not None:
        for link, slots in slots_by_link.items():
            state = ctx.link_states.get(link)
            if state is not None and not state.up:
                slots.add(current)

    to_measure = sorted(link for link, slots in slots_by_link.items() if current is not None and current in slots and (
        link in forced or ledger.is_stale(link, current, now)
        or ledger.observed(link, current).source == "forecast"
        or ledger.observed(link, current).at < ledger.slot_start(current)))
    samples: dict[str, LinkSample] = {}
    if to_measure:
        for sample in ctx.telemetry.link_samples(to_measure, now, now + timedelta(microseconds=1), now):
            if sample.link_id not in to_measure or not (
                sample.start <= now < sample.end and sample.sampled_at <= now < sample.valid_until
            ):
                continue
            previous = samples.get(sample.link_id)
            if previous is None or (sample.sampled_at, not sample.up, -sample.available_gbps) > (
                previous.sampled_at, not previous.up, -previous.available_gbps
            ):
                samples[sample.link_id] = sample

    observations = {}
    for link, slots in slots_by_link.items():
        if not slots:
            continue
        start = max(now, ledger.slot_start(min(slots)))
        end = ledger.slot_start(max(slots) + 1)
        planned = ctx.forecast_inputs.planned_outages(link, start, end)
        registered = ctx.forecast_inputs.registered_reservations(link, start, end)
        sample = samples.get(link)
        state = ctx.link_states.get(link)
        hard_alert = link in forced and alert is not None and alert.kind in {"link_down", "link_up"}
        if sample is not None and state is not None and sample.up != state.up and (
            hard_alert or sample.sampled_at <= state.observed_at
        ):
            sample = None
        if sample is not None and not hard_alert and (state is None or sample.sampled_at > state.observed_at):
            end = None if sample.up else maintenance_end(ctx, link, now)
            changed_at = (state.changed_at if state is not None and (state.up, state.end) == (sample.up, end)
                          else sample.sampled_at)
            state = LinkState(sample.up, changed_at, sample.sampled_at, end)
            ctx.link_states[link] = state

        nominal = ctx.topology.links[link].capacity_gbps
        for slot in slots:
            slot_start, slot_end = max(now, ledger.slot_start(slot)), ledger.slot_start(slot + 1)
            known_gbps = max(0.0, nominal - peak_gbps(registered, slot_start, slot_end))
            planned_down = any(a < slot_end and slot_start < b for a, b in planned)
            if state is not None and not state.up and (state.end is None or slot_start < state.end):
                observed = Observation(0, "link_state", now, now, up=False)
            elif planned_down:
                observed = Observation(0, "maintenance", now, now, up=False)
            elif slot != current:
                observed = Observation(known_gbps, "schedule", now, now)
            else:
                old = ledger.observed(link, slot)
                observed = Observation(known_gbps, "schedule", now, now)
                if sample is not None:
                    observed = Observation(min(nominal, sample.available_gbps), sample.source, sample.sampled_at,
                                           sample.valid_until, sample.up)
                elif old.valid_until > now and old.source != "forecast" and (state is None or old.up == state.up):
                    observed = old
                if (link in forced and alert is not None and alert.kind == "link_capacity_below"
                        and alert.start <= now <= (alert.end or now)
                        and (sample is None or sample.sampled_at <= alert.observed_at)):
                    observed = Observation(min(observed.gbps, alert.measured_gbps), "link_alert",
                                           alert.observed_at, min(slot_end, observed.valid_until)
                                           if observed.valid_until > now else slot_end, observed.up)
            observations[link, slot] = observed

    ledger.put(observations)
    return to_measure
