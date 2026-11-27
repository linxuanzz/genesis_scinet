"""Parameters, time helper, demo topology and agent setup shared by the tests."""

from datetime import datetime, timedelta, timezone

from ..src.adapters.forecast_inputs import MockForecastInputs
from ..src.adapters.sense import MockSense
from ..src.adapters.transfer_controller import MockTransferController
from ..src.adapters.telemetry import MockTelemetry
from ..src.context.context import AgentContext
from ..src.graphs.protocol.commit import build_commit_graph
from ..src.graphs.protocol.modify import build_modify_graph
from ..src.graphs.protocol.query import build_query_graph
from ..src.graphs.protocol.release import build_release_graph
from ..src.graphs.protocol.reserve import build_reserve_graph
from ..src.graphs.runtime.runtime import build_runtime_graph
from ..src.models.config import load_config
from ..src.models.schemas import (CommitRequest, ModifyRequest, QueryRequest, RateSegment, ReleaseRequest,
                                  RepairDecision, ReserveRequest, TelemetryAlert, TimeWindow, TransferRequest)
from ..src.models.topology import Topology
from ..src.planning.estimate import IdealRateModel
from ..src.sim.sim import MockNetwork
from ..src.state.ledger import CapacityLedger

UTC = timezone.utc

CFG = {"slot_seconds": 900, "horizon_seconds": 86400, "reserve_ttl_seconds": 60, "query_ttl_seconds": 900,
       "max_paths": 3, "rate_step_gbps": 10, "progress_lag_tolerance": 0.05, "repair_retry_seconds": 900,
       "event_dedup_seconds": 60, "reroute_cooldown_seconds": 300, "forecast_validity_seconds": 300,
       "forecast_decay_seconds": 1800, "outage_repair_p50_seconds": 3600, "outage_repair_p95_seconds": 10800}


def t(hh, mm=0, day=20):
    return datetime(2026, 10, day, hh, mm, tzinfo=UTC)


# The physical network of slide 3: aps-beamline-8id ─APS-LCRC─ anl-n01 ─L0─ anl-n02 ─L1─ esnet-atl ─L2─ esnet-chi ─L3─ ornl-n01
# Link names are from slide 3; the slide gives no capacities, so all are assumed to be 100 Gbps.
# esnet-nash and L4 / L5 (40 Gbps each) are a made-up second transit path for multi-path tests; not in the slide.
# Interface names are made up (Linux predictable-name style, numbered per node); real ones come from node telemetry.
TOPO = {
    "nodes": ["aps-beamline-8id", "anl-n01", "anl-n02", "esnet-atl", "esnet-chi", "esnet-nash", "ornl-n01"],
    "links": [
        {"id": "APS-LCRC", "a": "aps-beamline-8id", "a_interface": "enp1s0", "b": "anl-n01", "b_interface": "enp1s0",
         "capacity_gbps": 100},
        {"id": "L0", "a": "anl-n01", "a_interface": "enp2s0", "b": "anl-n02", "b_interface": "enp1s0",
         "capacity_gbps": 100},
        {"id": "L1", "a": "anl-n02", "a_interface": "enp2s0", "b": "esnet-atl", "b_interface": "enp1s0",
         "capacity_gbps": 100},
        {"id": "L2", "a": "esnet-atl", "a_interface": "enp2s0", "b": "esnet-chi", "b_interface": "enp1s0",
         "capacity_gbps": 100},
        {"id": "L3", "a": "esnet-chi", "a_interface": "enp2s0", "b": "ornl-n01", "b_interface": "enp1s0",
         "capacity_gbps": 100},
        {"id": "L4", "a": "esnet-atl", "a_interface": "enp3s0", "b": "esnet-nash", "b_interface": "enp1s0",
         "capacity_gbps": 40},
        {"id": "L5", "a": "esnet-nash", "a_interface": "enp2s0", "b": "esnet-chi", "b_interface": "enp3s0",
         "capacity_gbps": 40},
    ],
}

# Endpoints of the test transfers: anl-n02 (the ANL node next to ESnet) → ornl-n01 at ORNL
SRC, DST = "anl-n02", "ornl-n01"
L1 = "L1:anl-n02>esnet-atl"
L2 = "L2:esnet-atl>esnet-chi"                 # the hop used by background traffic in the slide-7 scenario
L2_BACK = "L2:esnet-chi>esnet-atl"
L3 = "L3:esnet-chi>ornl-n01"
L4 = "L4:esnet-atl>esnet-nash"
L5 = "L5:esnet-nash>esnet-chi"
MAIN = (L1, L2, L3)                           # main path, 3 hops
ALT = (L1, L4, L5, L3)                        # detour via esnet-nash, 4 hops; shares L1 and L3 with MAIN


# ── agent setup on the slide-7 network ─────────────────────────────────────

class CountingTelemetry(MockTelemetry):
    calls = 0

    def link_samples(self, *args, **kwargs):
        self.calls += 1
        return super().link_samples(*args, **kwargs)


def make_net(background_gbps=60):
    """The slide-7 network: before 12:00 others use background_gbps on L2 (default 60, leaving 40 Gbps)."""
    n = MockNetwork(Topology.from_dict(TOPO))
    n.add_background(L2, t(9), t(12), background_gbps)
    return n


class ApproveFirstForTests:
    """Explicit scheduler stand-in: production AgentContext has no default approval."""

    def choose(self, proposals, now):
        return RepairDecision(proposal_id=proposals[0].proposal_id)


def make_ctx(net):
    """Ledger, telemetry and SENSE all look at the same simulated network."""
    cfg = load_config(CFG)
    return AgentContext(cfg=cfg, topology=net.topology, ledger=CapacityLedger(net.topology, cfg, origin=t(9)),
                        telemetry=CountingTelemetry(net, validity_seconds=300),
                        sense=MockSense(net, vlan_range=(3001, 3010)), rate_model=IdealRateModel(),
                        forecast_inputs=MockForecastInputs(net),
                        repair_coordinator=ApproveFirstForTests(),
                        transfer_controller=MockTransferController(net))


# ── requests ───────────────────────────────────────────────────────────────

def tr(id="T1", src=SRC, dst=DST, nbytes=50 * 10**12, window=(t(9), t(15)), priority=1, workflow_id="WF-1", **over):
    """A transfer request; the defaults are T1 of slide 7 (50 TB, 09:00–15:00)."""
    return TransferRequest(id=id, workflow_id=workflow_id, priority=priority, src=src, dst=dst, bytes=nbytes,
                           is_estimate=False, divisible=False,
                           window=TimeWindow(earliest_start=window[0], latest_finish=window[1]), **over)


def query(graph, ctx, *transfers, mode="all_or_nothing", now=t(9)):
    """Run one query with query_id "q1"; returns the final graph state."""
    raw = QueryRequest(query_id="q1", bundle=list(transfers), mode=mode).model_dump()
    return graph.invoke({"raw": raw, "now": now}, context=ctx)


def query_t1_t2(query_id="q1"):
    """The demos' query request: T1 of slide 7 (50 TB) and T2 (1 TB), all or nothing."""
    return QueryRequest(query_id=query_id, bundle=[tr("T1"), tr("T2", nbytes=10**12)], mode="all_or_nothing")


# the demos' reserve and commit after query_t1_t2: T1 at 12:00 @ 100 Gbps, T2 at 09:00 @ 40 Gbps
R1 = ReserveRequest(request_id="r1", query_id="q1", offer_ids=["q1/T1/2", "q1/T2/1"])
C1 = CommitRequest(request_id="c1", reserve_id="rsv-1")


def modify_t1(request_id, end, gbps):
    """A ModifyRequest giving R1's T1 offer (starts 12:00) the single segment [12:00, end) @ gbps."""
    return ModifyRequest(request_id=request_id, reserve_id="rsv-1", offer_id="q1/T1/2",
                         rate_profile=[RateSegment(start=t(12), end=end, gbps=gbps)])


def reserve(ctx, *offer_ids, query_id="q1", now=t(9), **over):
    """Run the reserve branch for these offers, with request_id "r1"; returns the final graph state."""
    raw = ReserveRequest(request_id="r1", query_id=query_id, offer_ids=list(offer_ids), **over).model_dump()
    return build_reserve_graph().invoke({"raw": raw, "now": now}, context=ctx)


def commit(ctx, reserve_id="rsv-1", now=t(9), request_id="c1"):
    """Run the commit branch for this reservation; returns the final graph state."""
    raw = CommitRequest(request_id=request_id, reserve_id=reserve_id).model_dump()
    return build_commit_graph().invoke({"raw": raw, "now": now}, context=ctx)


def release(ctx, reserve_id="rsv-1", offer_ids=None, now=t(9), request_id="x1"):
    """Run the release branch (all offers still held unless offer_ids is given); returns the final graph state."""
    raw = ReleaseRequest(request_id=request_id, reserve_id=reserve_id, offer_ids=offer_ids).model_dump()
    return build_release_graph().invoke({"raw": raw, "now": now}, context=ctx)


def modify(ctx, offer_id, start, end, gbps, reserve_id="rsv-1", now=t(9), request_id="m1"):
    """Run the modify branch: give offer_id the single segment [start, end) @ gbps; returns the final graph state."""
    raw = ModifyRequest(request_id=request_id, reserve_id=reserve_id, offer_id=offer_id,
                        rate_profile=[RateSegment(start=start, end=end, gbps=gbps)]).model_dump()
    return build_modify_graph().invoke({"raw": raw, "now": now}, context=ctx)


def make_queried_ctx(net):
    """An agent that has just queried T1 (slide 7, 50 TB) and T2 (1 TB) together at 09:00:

        q1/T1/1  09:00 @  40 Gbps → 11:46:40      q1/T2/1  09:00 @  40 Gbps → 09:03:20
        q1/T1/2  12:00 @ 100 Gbps → 13:06:40      q1/T2/2  12:00 @ 100 Gbps → 12:01:20
        q1/T1/3  09:00 @  20 Gbps → 14:33:20      q1/T2/3  09:00 @  10 Gbps → 09:13:20
    """
    ctx = make_ctx(net)
    build_query_graph().invoke({"raw": query_t1_t2().model_dump(), "now": t(9)}, context=ctx)
    return ctx


def make_committed_ctx(net, *offer_ids):
    """make_queried_ctx, then reserve and commit these offers as rsv-1; by default only q1/T1/1, i.e.
    cmt-1 on si-1: 09:00–11:46:40 @ 40 Gbps along MAIN (L2 has 40 left before 12:00)."""
    ctx = make_queried_ctx(net)
    reserve(ctx, *(offer_ids or ("q1/T1/1",)))
    commit(ctx)
    return ctx


def runtime(ctx, event, now, policy=None):
    """Run graph B once on this event (a model or a dict); returns the final graph state."""
    return build_runtime_graph(policy).invoke({"event": event, "now": now}, context=ctx)


TICK = {"kind": "tick"}


def link_alert(kind, link_id, at, **changes):
    fields = dict(alert_id=kind, kind=kind, link_id=link_id, start=at, observed_at=at, source="mock")
    return TelemetryAlert(**(fields | changes))


def flow_alert(rate, at=t(10), flow_id="si-1"):
    return TelemetryAlert(alert_id="flow", kind="flow_below_rate", flow_id=flow_id,
                          start=at - timedelta(minutes=1), end=at, measured_gbps=rate,
                          observed_at=at, source="mock")


def visited(ctx, event, now, policy=None):
    """The nodes graph B runs on this event, in order."""
    updates = build_runtime_graph(policy).stream({"event": event, "now": now}, context=ctx, stream_mode="updates")
    return [node for update in updates for node in update]


def book(ctx, query_id, transfer, k, now=t(9)):
    """Query one transfer as query_id, then reserve and commit its k-th offer; returns the SENSE instance id."""
    raw = QueryRequest(query_id=query_id, bundle=[transfer], mode="all_or_nothing").model_dump()
    build_query_graph().invoke({"raw": raw, "now": now}, context=ctx)
    reserve_id = reserve(ctx, f"{query_id}/{transfer.id}/{k}", query_id=query_id, now=now)["response"].reserve_id
    commit(ctx, reserve_id, now=now)
    return ctx.reservations[reserve_id].reserved_offers[0].instance_id


def reports(out):
    """Graph B's reports, flattened: [(commitment_id, cause, outcome, action)]."""
    return [(r.commitment_id, r.cause, r.outcome, r.action) for rs in out.get("reports", {}).values() for r in rs]


def follow_reroutes(net, out, now):
    """Act as the WMS: move each rerouted transfer to its new circuit."""
    old = {d.commitment_id: d.committed.reserved_offer.instance_id for d in out["deviations"]}
    for r in (r for rs in out.get("reports", {}).values() for r in rs):
        if r.action == "reroute":
            if r.commitment.circuit_id not in net._flows:
                net.switch_flow(old[r.commitment_id], r.commitment.circuit_id, now)
