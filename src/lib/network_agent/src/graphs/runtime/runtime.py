"""Graph B: detect network reservation problems, attempt a local repair, and return scheduler reports.

Link alerts resolve directly against the reservation ledger. Ticks recheck network state.
A low flow rate can prompt a path check; an unlocated issue goes straight to reporting.
The caller delivers the reports to the scheduling agent.
"""

from datetime import datetime, timedelta
from functools import partial
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from pydantic import ValidationError

from ...context.context import AgentContext, AlertKey, RepairConditions
from ...models.schemas import RUNTIME_EVENT, Cause, DeviationReport, RepairProposal, TelemetryAlert, Tick
from ...runtime import detection
from ...runtime.detection import Deviation
from ...runtime.repair import (RepairPlan, RepairResult, RulePolicy, RuntimePolicy, execute,
                               forget_changed_commitments, plan_all, report, triage_all)


class RuntimeState(TypedDict, total=False):
    event: dict | Tick | TelemetryAlert           # input: what started this run
    now: datetime                                 # input: current time
    parsed: Tick | TelemetryAlert                 # written by deduplicate_event; malformed events become ticks
    invalid_event: str                            # written by deduplicate_event when the event was malformed
    event_key: AlertKey | None
    duplicate_event: bool
    checked: list[str]
    refreshed: list[str]
    deviations: list[Deviation]
    retry_deferred: list[str]
    repair_conditions: dict[str, RepairConditions]
    to_repair: list[Deviation]
    plans: list[RepairPlan]
    repair_results: list[RepairResult]
    repair_proposals: list[RepairProposal]        # complete allocations offered to the scheduler in this run
    reports: dict[Cause, list[DeviationReport]]   # output, written by report_deviation


# ── nodes ────────────────────────────────────────────────────────────────

def deduplicate_event(state: RuntimeState, runtime: Runtime[AgentContext]) -> dict:
    """Drop recent successful alert duplicates before telemetry is read; ticks always pass.

    A different delivery id or observation timestamp alone is not a new condition. The fixed cache
    lifetime allows reassessment even without ticks and is not extended by duplicate deliveries.
    """
    ctx, now = runtime.context, state["now"]
    for key, expires_at in list(ctx.processed_alerts.items()):
        if expires_at <= now:
            del ctx.processed_alerts[key]
    out: dict = {}
    try:
        event = RUNTIME_EVENT.validate_python(state["event"])
    except ValidationError as e:
        event = Tick()
        out["invalid_event"] = "; ".join(err["msg"] for err in e.errors())
    key = (AlertKey(event.source, event.kind, event.link_id, event.flow_id, event.start, event.end,
                    event.measured_gbps) if isinstance(event, TelemetryAlert) else None)
    return out | {"parsed": event, "event_key": key, "duplicate_event": key in ctx.processed_alerts}


def detect_deviations(state: RuntimeState, runtime: Runtime[AgentContext]) -> dict:
    ctx, now = runtime.context, state["now"]
    forget_changed_commitments(ctx, now)
    ctx.repair_proposals.clear()
    found = detection.detect_deviations(ctx, state["parsed"], now)
    return {"checked": found.checked, "deviations": found.deviations, "refreshed": found.refreshed}


def remember_event(state: RuntimeState, runtime: Runtime[AgentContext]) -> dict:
    """Only completed runs enter the cache. Graph invocations sharing a context run sequentially."""
    # The caller can replay the alert once an outstanding status check has an answer.
    if state["event_key"] is not None and not any(item.needs_transfer_status for item in state.get("deviations", [])):
        runtime.context.processed_alerts[state["event_key"]] = (
            state["now"] + timedelta(seconds=runtime.context.cfg.event_dedup_seconds))
    return {}


def triage(state: RuntimeState, runtime: Runtime[AgentContext], policy: RuntimePolicy) -> dict:
    triaged = triage_all(runtime.context, policy, state["deviations"], state["now"])
    return {"retry_deferred": triaged.retry_deferred, "to_repair": triaged.to_repair,
            "repair_conditions": triaged.conditions,
            "refreshed": sorted(set(state["refreshed"]) | triaged.refreshed)}


def plan_local_repair(state: RuntimeState, runtime: Runtime[AgentContext], policy: RuntimePolicy) -> dict:
    """(policy) Which repairs to try for each commitment, highest priority first; none worth trying → unresolved."""
    return {"plans": plan_all(runtime.context, policy, state["to_repair"], state["now"])}


def execute_repair(state: RuntimeState, runtime: Runtime[AgentContext]) -> dict:
    """Try the planned repairs; a commitment none of them repairs is unresolved."""
    results = execute(runtime.context, state["plans"], state["now"])
    return {"repair_results": results,
            "repair_proposals": list(runtime.context.repair_proposals)}


def report_deviation(state: RuntimeState, runtime: Runtime[AgentContext]) -> dict:
    """Report changed outcomes; remember failures separately for retry control."""
    return {"reports": report(runtime.context, state["repair_results"], state["repair_conditions"], state["now"])}


# ── edges ────────────────────────────────────────────────────────────────

def after_deduplicate(state: RuntimeState) -> str:
    return END if state["duplicate_event"] else "detect_deviations"


def after_detect(state: RuntimeState) -> str:
    return "triage" if state["deviations"] else "remember_event"


def after_triage(state: RuntimeState) -> str:
    return "plan_local_repair" if state["to_repair"] else "remember_event"


# ── graph ────────────────────────────────────────────────────────────────

def build_runtime_graph(policy: RuntimePolicy | None = None):
    """Graph B; the two policy nodes run ``policy`` (RulePolicy if None)."""
    policy = policy or RulePolicy()
    g = StateGraph(RuntimeState, context_schema=AgentContext)
    g.add_node("deduplicate_event", deduplicate_event)
    g.add_node("detect_deviations", detect_deviations)
    g.add_node("triage", partial(triage, policy=policy))
    g.add_node("plan_local_repair", partial(plan_local_repair, policy=policy))
    g.add_node("execute_repair", execute_repair)
    g.add_node("report_deviation", report_deviation)
    g.add_node("remember_event", remember_event)
    g.add_edge(START, "deduplicate_event")
    g.add_conditional_edges("deduplicate_event", after_deduplicate, ["detect_deviations", END])
    g.add_conditional_edges("detect_deviations", after_detect, ["triage", "remember_event"])
    g.add_conditional_edges("triage", after_triage, ["plan_local_repair", "remember_event"])
    g.add_edge("plan_local_repair", "execute_repair")
    g.add_edge("execute_repair", "report_deviation")
    g.add_edge("report_deviation", "remember_event")
    g.add_edge("remember_event", END)
    return g.compile()
