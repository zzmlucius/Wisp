"""Optional, advisory-only eBPF extension points for a Wisp decision tick."""
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from math import isfinite

from Agent.Model.features import Sample
from Agent.Model.scoring import Outcome, ScoredWindow


@dataclass(frozen=True)
class HookSkill:
    hook: str
    metric: str
    # Return an advisory action or None. Never attach a program or write policy here.
    decide: Callable[[float, ScoredWindow, Mapping], str | None]


def review_weight(forks, prediction, reply):
    # Require both the raw model and the filtered decision to favor foreground rescue.
    target = prediction.actions.get(reply.get("predicted_policy"))
    if (forks > 0 and reply.get("reason") == "foreground_rescue"
            and isinstance(target, Outcome) and target.front_gain > 0):
        return "review_bg_cpu_weight"
    return None


SKILLS = {
    "network": HookSkill("cgroup_skb/egress", "egress_excess_bytes",
                         lambda n, model, reply: "review_egress_limit" if n > 0 else None),
    "security": HookSkill("cgroup/sysctl", "sysctl_writes",
                          lambda n, model, reply: "audit_sysctl" if n > 0 else None),
    "resource": HookSkill("tp/sched/sched_process_fork", "bg_forks", review_weight),
}


def preview(sample: Sample, prediction: ScoredWindow | dict, action: str,
            reply: Mapping, *, skills: Mapping[str, HookSkill] = SKILLS) -> list[dict]:
    """Consume the existing score and Gate.evaluate result without advancing the gate."""
    if not isinstance(prediction, ScoredWindow) or action not in ("ready", "unchanged"):
        return []
    start, end = prediction.start_ns, prediction.end_ns
    if ((reply.get("window_start_ns"), reply.get("window_end_ns")) != (start, end)
            or not start < sample.timestamp_monotonic_ns <= end):
        return []

    suggestions = []
    for name, skill in skills.items():
        value = sample.values.get(skill.metric)
        status, left, right = sample.windows.get(skill.metric, ("unavailable", 0, 0))
        # A missing probe is not a zero count. Reject stale or cross-window data.
        if (status != "ok" or not 0 < left <= right <= end or left < start
                or type(value) not in (int, float) or not isfinite(value) or value < 0):
            continue
        advice = skill.decide(value, prediction, reply)
        if advice is not None:
            suggestions.append(dict(skill=name, hook=skill.hook, metric=skill.metric,
                                    value=value, advice=advice, sample_ns=sample.timestamp_monotonic_ns))
    return suggestions
