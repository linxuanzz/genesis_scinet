"""Local repair, reservation integrity, and simulation primitives."""

from datetime import timedelta

import pytest

from ..src.adapters.sense import SenseError, added_spans
from ..src.models.schemas import RateSegment, ServiceIntent, Terminal
from ..src.shared.reclaim import sweep_expired
from ..src.state.ledger import InsufficientCapacity
from .helpers import (ALT, L2, L4, MAIN, TICK, book, follow_reroutes, make_ctx, make_net, modify, reports, runtime, t, tr)

TB = 10**12


@pytest.fixture
def net():
    return make_net()


def sec(s):
    return timedelta(seconds=s)


def own(ctx, link, hh, mm=0):
    return ctx.ledger.own(link, ctx.ledger.slots_covering(t(hh, mm), t(hh, mm) + sec(1))[0])


def one_report(out):
    [r] = [r for rs in out["reports"].values() for r in rs]
    return r


def finished(net, instance_id):
    return net.flow_trace(instance_id, t(23)).finished_at


@pytest.fixture
def tight():
    """MAIN can no longer deliver its 40 Gbps, and ALT can maintain the reservation."""
    net = make_net()
    ctx = make_ctx(net)
    book(ctx, "q1", tr("T1", window=(t(9), t(12, 10))), 1)
    modify(ctx, "q1/T1/1", t(9), t(12, 5), 40)
    net.start_flow("si-1", t(9), 50 * TB)
    net.add_background(L2, t(9, 30), t(10, 30), 20)
    return net, ctx


def test_reroute(tight):
    net, ctx = tight
    out = runtime(ctx, TICK, t(10))
    r = one_report(out)
    seg = r.commitment.rate_profile[0]
    assert (r.action, r.commitment_id) == ("reroute", "cmt-1")
    assert (r.commitment.circuit_id, r.commitment.binding.vlan) == ("si-2", 3002)                 # a new circuit
    assert (seg.start, seg.end, seg.gbps, r.predicted_finish_p95) == (t(10), t(12, 5), 40, None)
    reserved_offer = ctx.reservations["rsv-1"].reserved_offers[0]
    assert reserved_offer.placement.path == ALT
    assert (reserved_offer.request.bytes, reserved_offer.instance_id) == (50 * TB, "si-2")
    assert ctx.sense.state("si-1").state == "cancelled" and own(ctx, L2, 10) == 0      # the old one is given back
    assert own(ctx, L4, 10) == 40
    follow_reroutes(net, out, t(10))
    assert finished(net, "si-2") == t(12, 1) + sec(40)
    assert runtime(ctx, TICK, t(10, 30))["deviations"] == []


def test_reroute_keeps_the_old_circuit_as_an_orphan_if_its_cancel_fails(tight):
    net, ctx = tight
    ctx.sense.fail_next("cancel")
    assert one_report(runtime(ctx, TICK, t(10))).action == "reroute"
    assert ctx.orphans == {"si-1": "rsv-1/q1/T1/1"} and own(ctx, L2, 10) == 40         # still held ...
    assert sweep_expired(ctx, t(10, 1)).orphans == ["si-1"] and own(ctx, L2, 10) == 0  # ... until the sweep


@pytest.mark.parametrize("op", ["propagate", "commit"])
def test_a_failed_reroute_is_undone(tight, op):
    net, ctx = tight
    ctx.sense.fail_next(op)
    out = runtime(ctx, TICK, t(10))
    assert reports(out) == [("cmt-1", "Capacity_Shortfall", "unresolved", None)]
    assert [why.split(":")[0] for why in out["repair_results"][0].tried] == ["reroute"]
    assert own(ctx, L4, 10) == 0 and own(ctx, L2, 10) == 40 and ctx.orphans == {}
    assert [s.state for s in ctx.sense._states.values()] == ["committed"] + (["cancelled"] if op == "commit" else [])



def setup_borrow(lender_rates, available_gbps):
    net = make_net(0)
    net.add_background(L4, t(9), t(12), 40)
    ctx = make_ctx(net)
    for index, rate in enumerate(lender_rates, 1):
        query_id, transfer_id = f"qL{index}", f"TL{index}"
        book(ctx, query_id, tr(transfer_id, nbytes=18 * TB, priority=1), 1)
        assert modify(ctx, f"{query_id}/{transfer_id}/1", t(9), t(11), rate,
                      reserve_id=f"rsv-{index}")["response"].commitment is not None
    book(ctx, "qH", tr("TH", nbytes=18 * TB, priority=2), 1)
    assert modify(ctx, "qH/TH/1", t(9), t(11), 40, reserve_id=f"rsv-{len(lender_rates) + 1}")["response"].commitment
    net.add_background(L2, t(10), t(11), 100 - available_gbps)
    return net, ctx


@pytest.fixture
def two_priorities():
    return setup_borrow([50], 70)


def test_borrow_restores_target_rate_after_approval(two_priorities):
    _, ctx = two_priorities
    original = ctx.commitments["cmt-2"]
    out = runtime(ctx, TICK, t(10))
    by_id = {r.commitment_id: r for r in out["reports"]["Capacity_Shortfall"]}
    high, low = by_id["cmt-2"], by_id["cmt-1"]
    assert high.action == "restore" and high.commitment == original
    assert (low.action, low.lent_to, low.commitment.rate_profile[0].gbps) == ("lend", "cmt-2", 30)
    assert high.predicted_finish_p95 is None and low.predicted_finish_p95 is None
    assert runtime(ctx, TICK, t(10, 1))["deviations"] == []


def test_borrow_does_not_mutate_if_target_cannot_be_restored():
    _, ctx = setup_borrow([50], 30)
    original = ctx.commitments.copy()
    out = runtime(ctx, TICK, t(10))
    assert ctx.commitments == original
    assert all(report.outcome == "unresolved" for report in out["reports"]["Capacity_Shortfall"])


def test_first_reroute_goes_to_the_higher_priority():
    def run(prio_a, prio_b):
        net = make_net(0)
        net.add_background(L4, t(9), t(12), 20)
        ctx = make_ctx(net)
        for index, priority in enumerate((prio_a, prio_b), 1):
            book(ctx, f"q{index}", tr(f"T{index}", nbytes=9 * TB, priority=priority), 1)
            modify(ctx, f"q{index}/T{index}/1", t(9), t(11), 20, reserve_id=f"rsv-{index}")
        net.add_outage("L2", t(10), t(12), planned=False)
        return {r.commitment_id: r.action for r in runtime(ctx, TICK, t(10))["reports"]["link_down"]}
    assert run(1, 2) == {"cmt-2": "reroute", "cmt-1": None}
    assert run(2, 1) == {"cmt-1": "reroute", "cmt-2": None}


# ── what the repairs rest on ──────────────────────────────────────────────

def test_ledger_replace_checks_only_what_is_added(net):
    ctx = make_ctx(net)
    ctx.ledger.pending("b", MAIN, [RateSegment(start=t(9), end=t(10), gbps=40)])
    net.add_outage("L2", t(9, 15), t(9, 30))
    ctx.ledger.apply(ctx.telemetry.link_samples([L2], t(9), t(10), t(9)))
    ctx.ledger.replace("b", [RateSegment(start=t(9), end=t(10, 30), gbps=40)], now=t(9, 40))   # across the outage
    with pytest.raises(InsufficientCapacity):
        ctx.ledger.replace("b", [RateSegment(start=t(9), end=t(10, 30), gbps=50)], now=t(9, 10))
    ctx.ledger.replace("b", [RateSegment(start=t(9), end=t(10, 30), gbps=20)], now=t(9, 40))
    assert [own(ctx, L2, h, m) for h, m in ((9, 15), (9, 30), (10, 15))] == [40, 20, 20]  # the slots over keep 40


def intent(start, end, gbps):
    return ServiceIntent(alias="x", terminals=[Terminal(uri="anl-n02"), Terminal(uri="ornl-n01")],
                         capacity_mbps=gbps * 1000, qos_class="guaranteedCapped", start=start, end=end,
                         path_inclusion=list(MAIN))


def test_sense_admits_only_from_now_and_only_what_is_added(net):
    ctx = make_ctx(net)
    s = ctx.sense.propagate(intent(t(9), t(10), 40), now=t(9))
    net.add_background(L2, t(9, 30), t(10), 30)                       # L2 now leaves 10 there
    ctx.sense.modify(s.instance_id, intent(t(9), t(10, 30), 40), now=t(9, 40))         # kept, and extended
    with pytest.raises(SenseError):
        ctx.sense.modify(s.instance_id, intent(t(9), t(10, 30), 50), now=t(9, 40))     # more, where there is none
    ctx.sense.cancel(s.instance_id, now=t(9, 40))
    net.add_background(L2, t(9), t(9, 10), 40)                        # nothing left on L2 before 09:10
    assert ctx.sense.propagate(intent(t(9), t(9, 20), 10), now=t(9, 10)).state == "reserved"   # its past is not checked
    assert added_spans(t(9), t(10), 40, t(9), t(11), 40, t(9, 30)) == [(t(10), t(11))]
    assert added_spans(t(9), t(10), 40, t(9), t(10), 50, t(9, 30)) == [(t(9, 30), t(10))]


def test_sim_keeps_the_past_when_a_reservation_changes(net):
    """Before step 7C a modify recomputed the whole flow at the new rate; now it applies from its time on."""
    ctx = make_ctx(net)
    s = ctx.sense.propagate(intent(t(9), t(10), 40), now=t(9))
    net.start_flow(s.instance_id, t(9), 50 * TB)
    ctx.sense.modify(s.instance_id, intent(t(9), t(10), 20), now=t(9, 30))
    assert net.flow_trace(s.instance_id, t(10)).segments == [(t(9), t(9, 30), 40), (t(9, 30), t(10), 20)]
    ctx.sense.cancel(s.instance_id, now=t(9, 45))
    assert net.flow_trace(s.instance_id, t(10)).sent == pytest.approx(40e9 / 8 * 1800 + 20e9 / 8 * 900)


def test_switch_flow():
    net = make_net(0)
    ctx = make_ctx(net)
    a = ctx.sense.propagate(intent(t(9), t(10), 40), now=t(9))
    b = ctx.sense.propagate(intent(t(9), t(10), 20), now=t(9)).instance_id
    net.start_flow(a.instance_id, t(9), 9 * TB)
    net.switch_flow(a.instance_id, b, t(9, 15))                       # 4.5 TB sent, 4.5 TB left at 20
    assert net.flow_trace(a.instance_id, t(11)).sent == 4.5 * TB
    assert net.flow_trace(b, t(11)).finished_at == t(9, 15) + sec(4.5 * TB * 8 / 20e9)
