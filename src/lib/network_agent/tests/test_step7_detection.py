"""Detection uses network reservations and observations; transfer progress belongs upstairs."""

import pytest

from ..src.adapters.telemetry import MockAlerts
from ..src.models.schemas import LinkSample, Subscribe
from ..src.runtime.detection import is_short
from .helpers import (L2, L2_BACK, L3, L4, TICK, book, flow_alert, link_alert, make_committed_ctx, make_ctx,
                      make_net, modify, reports, runtime, t, tr)


def test_tick_ignores_late_start_and_never_checks_what_remains():
    net = make_net()
    ctx = make_committed_ctx(net)
    net.start_flow("si-1", t(11), 50 * 10**12)
    out = runtime(ctx, TICK, t(11, 15))
    assert out["checked"] == ["cmt-1"] and out["deviations"] == [] and not reports(out)


def test_link_down_reaches_running_and_future_bookings_even_when_already_known():
    net = make_net()
    ctx = make_committed_ctx(net, "q1/T1/1", "q1/T2/2")
    ctx.transfer_controller = None
    net.start_flow("si-1", t(9), 50 * 10**12)
    event = link_alert("link_down", "L2", t(10))
    for now in (t(10), t(10, 2)):
        out = runtime(ctx, event, now)
        assert out["checked"] == ["cmt-1", "cmt-2"]
        assert [d.cause for d in out["deviations"]] == ["link_down", "link_down"]
    assert net.flow_trace("si-2", t(10, 2)).first_byte is None


def test_directed_link_and_unrelated_routes():
    ctx = make_committed_ctx(make_net())
    assert runtime(ctx, link_alert("link_down", L4, t(10)), t(10))["checked"] == []
    assert runtime(ctx, link_alert("link_down", L2_BACK, t(10)), t(10))["checked"] == []


def test_link_down_at_a_previously_sampled_instant_takes_effect():
    ctx = make_committed_ctx(make_net())
    assert ctx.link_states[L2].up
    assert [d.cause for d in runtime(ctx, link_alert("link_down", L2, t(9)), t(9))["deviations"]] == ["link_down"]


def test_running_and_future_reservations_can_both_reroute_with_their_existing_windows():
    net = make_net(0)
    ctx = make_ctx(net)
    book(ctx, "q1", tr("T1", nbytes=9 * 10**12), 1)
    modify(ctx, "q1/T1/1", t(9), t(11), 20)
    book(ctx, "q2", tr("T2", nbytes=9 * 10**12, window=(t(12), t(15))), 1)
    modify(ctx, "q2/T2/1", t(12), t(14), 20, reserve_id="rsv-2")
    net.start_flow("si-1", t(9), 20 * 10**12)
    result = runtime(ctx, link_alert("link_down", L2, t(10)), t(10))
    assert reports(result) == [("cmt-1", "link_down", "repaired", "reroute"),
                               ("cmt-2", "link_down", "repaired", "reroute")]
    running, future = (c.commitment.rate_profile[0] for c in ctx.committed())
    assert (running.start, running.end, future.start, future.end) == (t(10), t(11), t(12), t(14))
    assert running.gbps == future.gbps == 20


def test_link_alert_persists_without_bookings_or_current_measurement(monkeypatch):
    net = make_net()
    ctx = make_committed_ctx(net, "q1/T1/2")
    ctx.transfer_controller = None
    monkeypatch.setattr(ctx.telemetry, "link_samples", lambda *args: [])
    down = link_alert("link_down", L2, t(10))
    assert reports(runtime(ctx, down, t(10))) == [("cmt-1", "link_down", "unresolved", None)]
    up = link_alert("link_up", L2, t(10, 10))
    assert runtime(ctx, up, t(10, 10))["deviations"] == []
    assert runtime(ctx, down, t(10, 11))["checked"] == []
    assert ctx.link_states[L2].up


def test_older_down_measurement_cannot_undo_a_link_up_alert(monkeypatch):
    net = make_net()
    ctx = make_committed_ctx(net)
    ctx.transfer_controller = None
    runtime(ctx, link_alert("link_down", L2, t(10)), t(10))
    runtime(ctx, link_alert("link_up", L2, t(10, 1)), t(10, 1))

    def lagged_sample(links, start, end, now):
        return [LinkSample(link_id=L2, start=start, end=end, up=False, available_gbps=0,
                           sampled_at=t(10), valid_until=t(11), source="lagged")]

    monkeypatch.setattr(ctx.telemetry, "link_samples", lagged_sample)
    out = runtime(ctx, TICK, t(10, 15))
    assert not out["deviations"] and ctx.link_states[L2].up


def test_capacity_shortfall_measurement_does_not_project_into_future_reservations():
    net = make_net()
    ctx = make_committed_ctx(net, "q1/T1/2")
    net.add_background(L2, t(10), t(12, 30), 30, registered=False)
    out = runtime(ctx, link_alert("link_capacity_below", L2, t(10), measured_gbps=10), t(10))
    assert out["checked"] == ["cmt-1"] and out["deviations"] == []
    out = runtime(ctx, TICK, t(12))
    assert [(d.commitment_id, d.cause) for d in out["deviations"]] == [("cmt-1", "Capacity_Shortfall")]


def test_planned_recovery_does_not_put_later_booking_at_risk():
    net = make_net()
    ctx = make_committed_ctx(net, "q1/T1/2")
    net.add_outage("L2", t(10), t(11))
    out = runtime(ctx, link_alert("link_down", L2, t(10)), t(10))
    assert out["checked"] == ["cmt-1"] and out["deviations"] == []


def test_known_future_maintenance_is_detected_by_a_tick():
    net = make_net()
    ctx = make_committed_ctx(net)
    net.add_outage("L3", t(11), t(11, 15))
    [deviation] = runtime(ctx, TICK, t(10))["deviations"]
    assert (deviation.cause, deviation.links, deviation.damage[0].start) == ("link_down", (L3,), t(11))


def test_expired_reservations_and_past_damage_are_ignored():
    net = make_net()
    ctx = make_committed_ctx(net)
    net.add_outage("L2", t(9, 30), t(9, 45))
    assert runtime(ctx, TICK, t(10))["deviations"] == []
    assert runtime(ctx, link_alert("link_down", L2, t(12)), t(12))["checked"] == []


def test_a_slow_flow_without_link_damage_is_reported_without_mutation():
    ctx = make_committed_ctx(make_net())
    before = ctx.commitments.copy()
    out = runtime(ctx, flow_alert(24), t(10))
    [report] = out["reports"]["unlocated"]
    assert (report.outcome, report.measured_gbps, report.action) == ("unresolved", 24, None)
    assert all(not plan.steps for plan in out["plans"]) and out["repair_proposals"] == []
    assert ctx.commitments == before and ctx.sense.state("si-1").state == "committed"
    assert runtime(ctx, TICK, t(10, 1))["deviations"] == []
    assert ctx.reported_unresolved["cmt-1"] == report


class SchedulerStatus:
    def __init__(self, status):
        self.status = status
        self.requests = []

    def transfer_status(self, workflow_id, transfer_id, now):
        self.requests.append((workflow_id, transfer_id, now))
        if isinstance(self.status, Exception):
            raise self.status
        return self.status


def test_zero_traffic_without_a_status_source_requests_confirmation():
    net = make_net()
    ctx = make_committed_ctx(net)
    net.start_flow("si-1", t(9), 10**12)
    [alert] = MockAlerts(net).poll([Subscribe(kind="flow_stalled", targets=["si-1"], min_duration_seconds=60)], t(10))

    out = runtime(ctx, alert, t(10))
    [report] = out["reports"]["unlocated"]
    assert (report.outcome, report.measured_gbps, report.needs_transfer_status) == ("unresolved", 0, True)
    assert ctx.sense.state("si-1").state == "committed"


@pytest.mark.parametrize("status", ["finished", "not_started"])
def test_zero_traffic_checks_with_scheduler_before_searching_for_link_damage(status):
    net = make_net()
    ctx = make_committed_ctx(net)
    ctx.transfer_status_source = SchedulerStatus(status)
    instance = ctx.committed()[0].commitment
    net.add_outage("L2", t(10), t(11), planned=False)

    out = runtime(ctx, flow_alert(0), t(10))
    assert ctx.transfer_status_source.requests == [(instance.workflow_id, instance.transfer_id, t(10))]
    assert not out["deviations"] and not out["refreshed"] and not reports(out)
    assert ctx.sense.state("si-1").state == "committed"


def test_status_timeout_asks_for_confirmation_and_allows_replaying_the_alert():
    ctx = make_committed_ctx(make_net())
    source = ctx.transfer_status_source = SchedulerStatus(TimeoutError("scheduler unavailable"))
    alert = flow_alert(0)

    waiting = runtime(ctx, alert, t(10))
    assert waiting["reports"]["unlocated"][0].needs_transfer_status
    assert not waiting["refreshed"]
    assert not reports(runtime(ctx, alert, t(10)))

    source.status = "running"
    resolved = runtime(ctx, alert, t(10))
    assert not resolved["duplicate_event"] and resolved["refreshed"]
    [report] = resolved["reports"]["unlocated"]
    assert report.measured_gbps == 0 and not report.needs_transfer_status
    assert runtime(ctx, alert, t(10))["duplicate_event"]


def test_a_slow_flow_can_locate_network_damage_and_reach_other_bookings():
    net = make_net()
    ctx = make_committed_ctx(net, "q1/T1/1", "q1/T2/2")
    ctx.transfer_controller = None
    ctx.transfer_status_source = SchedulerStatus("running")
    net.add_outage("L2", t(10), t(14), planned=False)
    out = runtime(ctx, flow_alert(0), t(10))
    assert out["checked"] == ["cmt-1", "cmt-2"]
    assert all(d.cause == "link_down" for d in out["deviations"])
    assert out["deviations"][0].measured_gbps == 0


@pytest.mark.parametrize(("rate", "deviates"), [(38, False), (37.99, True), (40, False)])
def test_flow_alert_selected_rate_and_tolerance(rate, deviates):
    ctx = make_committed_ctx(make_net())
    assert bool(runtime(ctx, flow_alert(rate), t(10))["deviations"]) is deviates
    assert not runtime(ctx, flow_alert(0, flow_id="other"), t(10))["deviations"]
    assert is_short(40, rate, ctx.cfg.progress_lag_tolerance) is deviates


def test_alert_from_mock_telemetry_and_malformed_event_fallback():
    net = make_net()
    ctx = make_committed_ctx(net)
    ctx.transfer_controller = None
    net.add_outage("L2", t(10), t(10, 30), planned=False)
    [alert] = MockAlerts(net).poll([Subscribe(kind="link_down", targets=[L2])], t(10, 5))
    assert reports(runtime(ctx, alert.model_dump(), t(10, 5))) == [("cmt-1", "link_down", "unresolved", None)]
    out = runtime(ctx, {"kind": "link_down", "flow_id": "si-1"}, t(10, 6))
    assert out["checked"] == ["cmt-1"] and out["invalid_event"]
