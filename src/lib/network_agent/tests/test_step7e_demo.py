"""Reactive runtime demo. Run python -m <package path>.tests.test_step7e_demo [scene number]."""

import sys

from .helpers import L2, L3, L4, TICK, book, flow_alert, link_alert, make_committed_ctx, make_ctx, make_net, modify, reports, t, tr
from .printing import PipelineSession
from .test_step7_repair import setup_borrow

TB = 10**12


def maintenance():
    net = make_net()
    ctx = make_committed_ctx(net)
    session = PipelineSession("Scene 1 · Known maintenance", "A reserved link appears on the maintenance calendar.", net, ctx)
    net.add_outage("L3", t(11), t(11, 15))
    out = session.run(TICK, t(10), "periodic network check")
    return session, [out], {}


def capacity_shortfall():
    net = make_net()
    ctx = make_committed_ctx(net, "q1/T1/2")
    session = PipelineSession("Scene 2 · Capacity Shortfall now, a reservation later",
                              "A current capacity alert does not predict what will happen at noon.", net, ctx)
    net.add_background(L2, t(10), t(12, 20), 70, registered=False)
    ahead = session.run(link_alert("link_capacity_below", L2, t(10), measured_gbps=0), t(10), "capacity alert")
    later = session.run(TICK, t(12), "noon network check")
    return session, [ahead, later], {}


def fiber_cut():
    net = make_net()
    ctx = make_committed_ctx(net)
    session = PipelineSession("Scene 3 · Fiber cut under a running transfer",
                              "The agent preserves the rate and end time on a new circuit.", net, ctx)
    net.start_flow("si-1", t(9), 50 * TB)
    net.add_outage("L2", t(10), t(23), planned=False)
    out = session.run(link_alert("link_down", "L2", t(10)), t(10), "link down")
    return session, [out], session.finishes(ctx.committed()[0].commitment.circuit_id)


def slow_host():
    net = make_net()
    ctx = make_committed_ctx(net)
    session = PipelineSession("Scene 4 · Slow transfer, healthy links",
                              "The measured rate is reported upstream; the reservation stays in place.", net, ctx)
    net.start_flow("si-1", t(9), 50 * TB)
    net.add_slowdown("si-1", t(9), t(23), 0.6)
    out = session.run(flow_alert(24), t(10), "flow below its reserved rate")
    return session, [out], session.finishes("si-1")


def priority():
    net, ctx = setup_borrow([50], 70)
    session = PipelineSession("Scene 5 · Shared congested hop",
                              "The scheduler approves a reduction of the lower-priority reservation.", net, ctx)
    out = session.run(TICK, t(10), "periodic network check")
    session.print_commitments()
    return session, [out], {}


def no_way_out():
    net = make_net()
    net.add_background(L4, t(9), t(12), 40)
    ctx = make_ctx(net)
    book(ctx, "q1", tr("T1", window=(t(9), t(11, 50))), 1)
    session = PipelineSession("Scene 6 · Escalation to the scheduler",
                              "The agent reports once. The scheduler later extends the reservation through graph A.", net, ctx)
    net.start_flow("si-1", t(9), 50 * TB)
    net.add_outage("L2", t(9, 30), t(10, 30))
    runs = [session.run(TICK, t(10), "periodic check"), session.run(TICK, t(10, 5), "unchanged conditions")]
    modify(ctx, "q1/T1/1", t(9), t(14), 40, now=t(10, 6))
    runs.append(session.run(TICK, t(10, 30), "check after recovery"))
    return session, runs, session.finishes("si-1")


SCENES = [maintenance, capacity_shortfall, fiber_cut, slow_host, priority, no_way_out]


def test_maintenance():
    _, [out], _ = maintenance()
    assert reports(out) == [("cmt-1", "link_down", "unresolved", None)]


def test_capacity_shortfall():
    _, [ahead, later], _ = capacity_shortfall()
    assert ahead["checked"] == ["cmt-1"] and not ahead["deviations"]
    assert reports(later) == [("cmt-1", "Capacity_Shortfall", "unresolved", None)]


def test_fiber_cut():
    _, [out], _ = fiber_cut()
    assert reports(out) == [("cmt-1", "link_down", "repaired", "reroute")]


def test_slow_host():
    _, [out], _ = slow_host()
    assert reports(out) == [("cmt-1", "unlocated", "unresolved", None)]


def test_priority():
    _, [out], _ = priority()
    assert reports(out) == [("cmt-1", "Capacity_Shortfall", "repaired", "lend"), ("cmt-2", "Capacity_Shortfall", "repaired", "restore")]


def test_no_way_out():
    _, [first, repeat, recovered], done = no_way_out()
    assert reports(first) == [("cmt-1", "link_down", "unresolved", None)]
    assert not reports(repeat) and not recovered["deviations"]
    assert done["si-1"] <= t(14)


if __name__ == "__main__":
    indexes = [int(sys.argv[1]) - 1] if len(sys.argv) > 1 else range(len(SCENES))
    for index in indexes:
        SCENES[index]()
