"""Graph B demo with verbose state and protocol traces."""

from .helpers import L2, L4, TICK, book, flow_alert, follow_reroutes, make_committed_ctx, make_ctx, make_net, modify, reports, t, tr
from .printing import RuntimeSession
from .test_step7_repair import setup_borrow

TB = 10**12


def outage():
    net = make_net()
    ctx = make_committed_ctx(net)
    s = RuntimeSession("Outage: L2 down 09:30–09:45 under T1 (50 TB, 09:00 @ 40 Gbps)", net, ctx)
    net.start_flow("si-1", t(9), 50 * TB)
    net.add_outage("L2", t(9, 30), t(9, 45))
    s.event("L2 is down 09:30–09:45; the WMS keeps sending once it is back")
    runs = [s.run(TICK, t(9, 35))]
    s.event("the next tick checks the new circuit")
    runs.append(s.run(TICK, t(10, 15)))
    return s, runs, s.finishes(ctx.committed()[0].commitment.circuit_id)


def capacity_shortfall():
    net = make_net()
    ctx = make_ctx(net)
    book(ctx, "q1", tr("T1", window=(t(9), t(12, 10))), 1)
    modify(ctx, "q1/T1/1", t(9), t(12, 5), 40)
    s = RuntimeSession("Capacity Shortfall: 20 Gbps more on L2 09:30–10:30, T1 due by 12:10", net, ctx)
    net.start_flow("si-1", t(9), 50 * TB)
    net.add_background(L2, t(9, 30), t(10, 30), 20)
    s.event("traffic telemetry cannot see takes 20 of our 40 on L2 until 10:30")
    out = s.run(TICK, t(10))
    s.event("the transfer controller confirmed the switch before the old circuit was released")
    follow_reroutes(net, out, t(10))
    s.print_commitments()
    return s, [out], s.finishes("si-2")


def unlocated():
    net = make_net()
    ctx = make_committed_ctx(net)
    s = RuntimeSession("Unlocated: the source of T1 slows to 60 %, then stalls", net, ctx)
    net.start_flow("si-1", t(9), 50 * TB)
    net.add_slowdown("si-1", t(9), t(11), 0.6)
    net.add_slowdown("si-1", t(11), t(23), 0.0)
    s.event("from 09:00 the source disk reads at 60 % of the circuit; every hop is fine")
    runs = [s.run(flow_alert(24), t(10))]
    s.event("from 11:00 the source stops sending")
    runs += [s.run(flow_alert(0, t(11, 30)), t(11, 30)), s.run(TICK, t(11, 45))]
    return s, runs, s.finishes("si-1")


def priority():
    net, ctx = setup_borrow([50], 70)
    s = RuntimeSession("Priority: the scheduler authorizes a loan on the congested path", net, ctx)
    out = s.run(TICK, t(10))
    s.print_commitments()
    return s, [out], {}


def decision():
    net = make_net()
    net.add_background(L4, t(9), t(12), 40)
    ctx = make_ctx(net)
    book(ctx, "q1", tr("T1", window=(t(9), t(11, 50))), 1)
    s = RuntimeSession("Decision: L2 down 09:30–10:30, T1 due by 11:50", net, ctx)
    net.start_flow("si-1", t(9), 50 * TB)
    net.add_outage("L2", t(9, 30), t(10, 30))
    s.event("L2 is down for an hour")
    runs = [s.run(TICK, t(10)), s.run(TICK, t(10, 5))]
    s.event("the scheduling agent decides through graph A: T1 may run until 14:00")
    modify(ctx, "q1/T1/1", t(9), t(14), 40, now=t(10, 6))
    runs.append(s.run(TICK, t(10, 30)))
    return s, runs, s.finishes("si-1")


def test_outage():
    _, runs, _ = outage()
    assert reports(runs[0]) == [("cmt-1", "link_down", "repaired", "reroute")]
    assert runs[1]["deviations"] == []


def test_capacity_shortfall():
    _, [out], done = capacity_shortfall()
    [report] = out["reports"]["Capacity_Shortfall"]
    assert (report.action, report.commitment.circuit_id) == ("reroute", "si-2")
    assert report.predicted_finish_p95 is None and done["si-2"] <= report.latest_finish


def test_unlocated():
    _, runs, done = unlocated()
    assert [item["reports"]["unlocated"][0].measured_gbps for item in runs[:2]] == [24, 0]
    assert not reports(runs[2]) and done["si-1"] is None


def test_priority():
    _, [out], _ = priority()
    assert reports(out) == [("cmt-1", "Capacity_Shortfall", "repaired", "lend"), ("cmt-2", "Capacity_Shortfall", "repaired", "restore")]


def test_decision():
    _, runs, done = decision()
    assert reports(runs[0]) == [("cmt-1", "link_down", "unresolved", None)] and not reports(runs[1])
    assert not runs[2]["deviations"] and done["si-1"] <= t(14)


if __name__ == "__main__":
    for scenario in (outage, capacity_shortfall, unlocated, priority, decision):
        scenario()
