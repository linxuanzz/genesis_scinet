"""Runtime reporting and policy hooks."""

import pytest
from pydantic import ValidationError

from ..src.models.schemas import DeviationReport
from ..src.planning.estimate import IdealRateModel
from ..src.runtime.repair import RulePolicy
from .helpers import L2, L4, TICK, flow_alert, make_committed_ctx, make_net, modify, reports, runtime, t

TB = 10**12


def test_reports_are_grouped_by_cause():
    net = make_net()
    ctx = make_committed_ctx(net, "q1/T1/1", "q1/T2/2")
    ctx.transfer_controller = None
    net.add_outage("L2", t(10), t(10, 30))
    net.add_background(L2, t(12), t(12, 30), 30)
    out = runtime(ctx, TICK, t(10))
    assert {cause: [report.commitment_id for report in values] for cause, values in out["reports"].items()} == {
        "link_down": ["cmt-1"], "Capacity_Shortfall": ["cmt-2"]}


def test_a_replaced_policy_can_choose_to_report_a_network_failure():
    class ReportOnly(RulePolicy):
        def plan_local_repair(self, ctx, deviation, now):
            return []

    net = make_net()
    ctx = make_committed_ctx(net)
    net.add_outage("L2", t(10), t(10, 30))
    assert reports(runtime(ctx, TICK, t(10), policy=ReportOnly())) == [("cmt-1", "link_down", "unresolved", None)]


def test_unlocated_alert_is_reported_even_with_an_adventurous_policy():
    class MovesEverything(RulePolicy):
        def plan_local_repair(self, ctx, deviation, now):
            pytest.fail("unlocated flow alerts must never reach the network repair policy")

    ctx = make_committed_ctx(make_net())
    assert reports(runtime(ctx, flow_alert(10), t(10), policy=MovesEverything())) == [
        ("cmt-1", "unlocated", "unresolved", None)]


def test_scheduler_can_explicitly_extend_after_an_unlocated_alert():
    net = make_net()
    ctx = make_committed_ctx(net)
    assert reports(runtime(ctx, flow_alert(10), t(10))) == [("cmt-1", "unlocated", "unresolved", None)]
    response = modify(ctx, "q1/T1/1", t(9), t(14), 40, now=t(10, 1))["response"]
    assert response.commitment.rate_profile[0].end == t(14)
    assert not reports(runtime(ctx, TICK, t(10, 2)))
    assert not ctx.reported_unresolved


def report(**over):
    ctx = make_committed_ctx(make_net())
    base = dict(commitment_id="cmt-1", transfer_id="T1", workflow_id="WF-1", cause="Capacity_Shortfall", links=[L2],
                outcome="repaired", action="extend", predicted_finish_p50=t(12), predicted_finish_p95=t(12),
                latest_finish=t(15), commitment=ctx.commitments["cmt-1"])
    return DeviationReport(**(base | over))


def test_a_good_report():
    assert report(predicted_finish_p50=None, predicted_finish_p95=None).outcome == "repaired"
    unresolved = report(outcome="unresolved", action=None, predicted_finish_p50=None, predicted_finish_p95=None)
    assert unresolved.action is None


@pytest.mark.parametrize("over", [
    {"action": None},                                             # repaired without its action
    {"outcome": "unresolved"},                                    # unresolved with one
    {"action": "lend"},                                           # lend without lent_to
    {"lent_to": "cmt-2"},                                         # lent_to without lend
    {"predicted_finish_p95": None},                               # only one of the two
    {"predicted_finish_p50": t(13)},                              # p50 after p95
    {"commitment_id": "cmt-9"},                                   # not the attached commitment
    {"cause": "slow"},
])
def test_bad_reports(over):
    with pytest.raises(ValidationError):
        report(**over)


def test_finish_along():
    m = IdealRateModel()
    spans = [(t(9), t(10), 40), (t(10), t(10, 30), 0), (t(10, 30), t(11), 40)]
    assert m.finish_at_expected_rates(spans, 18 * TB) == (t(10), t(10))
    assert m.finish_at_expected_rates(spans, 22.5 * TB) == (t(10, 45), t(10, 45))           # the outage is skipped over
    assert m.finish_at_expected_rates(spans, 30 * TB) is None
    assert m.finish_at_expected_rates([], TB) is None
