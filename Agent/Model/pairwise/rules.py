"""Preference rules and the shared candidate encoding for Wisp."""
from collections import Counter
from decimal import Decimal
from itertools import combinations

from ..features import POLICIES, feature_schema, validate_schema

D = Decimal
BACK_MARGIN = D("0.05")
RPS_EXCESS_GAP = D("0.02")
LATENCY_EXCESS_GAP = D("0.05")
SWITCH_THRESHOLD = 0.65
CGROUP_METRICS = {
    "fg_cpu_cores_used", "bg_cpu_cores_used", "fg_cpu_psi_some_pct", "bg_cpu_psi_some_pct",
}
PAIRS = tuple(combinations(POLICIES, 2))


def required_scores(case):
    return {"mixed": ("actual_rps", "request_p99_us", "back_events_s"),
            "front": ("actual_rps", "request_p99_us"), "back": ("back_events_s",)}[case]


def eligible(row):
    return row["technical_valid"] and all(row[name] is not None for name in required_scores(row["case"]))


def excess_amounts(row):
    target = row["target_rps"]
    limit = row["latency_limit_us"]
    return (max(D(0), abs(row["actual_rps"] - target) - target * row["rps_tolerance"]),
            max(D(0), row["request_p99_us"] - limit))


def excess(row):
    rps, latency = excess_amounts(row)
    return rps / row["target_rps"], latency / row["latency_limit_us"]


def front_met(row):
    return None if row["case"] == "back" or not eligible(row) else excess_amounts(row) == (0, 0)


def vote(a, b, margin=BACK_MARGIN):
    """Return original vote, auxiliary vote and the reason for this round."""
    if not a["technical_valid"] or not b["technical_valid"]:
        return None, None, "technical_failure"
    if not eligible(a) or not eligible(b):
        return None, None, "missing_scores"
    pa, pb = a["scheduler"], b["scheduler"]
    case = a["case"]
    if case != "back":
        passes_a, passes_b = front_met(a), front_met(b)
        if passes_a != passes_b:
            return pa if passes_a else pb, None, "one_front_pass"
        if not passes_a:
            if case == "front":
                return None, None, "both_front_fail"
            ea, eb = excess_amounts(a), excess_amounts(b)
            if (ea[0] < eb[0] and ea[1] > eb[1]) or (ea[0] > eb[0] and ea[1] < eb[1]):
                return None, None, "excess_tradeoff"
            # Compare unnormalized excess directly since both sides have the same denominators.
            dr, dl = RPS_EXCESS_GAP * a["target_rps"], LATENCY_EXCESS_GAP * a["latency_limit_us"]
            for better, worse, policy in ((ea, eb, pa), (eb, ea, pb)):
                if (all(x <= y for x, y in zip(better, worse, strict=True))
                        and (worse[0] - better[0] >= dr or worse[1] - better[1] >= dl)):
                    return None, policy, "auxiliary_excess"
            return None, None, "excess_gap_small"
    score = "request_p99_us" if case == "front" else "back_events_s"
    x, y = a[score], b[score]
    if max(x, y) <= min(x, y) * (1 + margin):
        return None, None, "score_gap_small"
    a_wins = x < y if case == "front" else x > y
    return pa if a_wins else pb, None, "lower_p99" if case == "front" else "higher_throughput"


def label(round_votes, pair, case):
    primary = Counter(p for p, _, _ in round_votes if p)
    auxiliary = Counter(p for _, p, _ in round_votes if p)
    for a, b in (pair, pair[::-1]):
        if primary[a] >= 2 and not primary[b]:
            return "S", a, ""
    if case == "mixed":
        for a, b in (pair, pair[::-1]):
            if primary[a] == 2 and primary[b] == 1:
                return "M", a, ""
        for a, b in (pair, pair[::-1]):
            if auxiliary[a] >= 2 and not auxiliary[b] and not primary[b]:
                return "R", a, ""
    reasons = Counter(reason for _, _, reason in round_votes)
    a, b = pair
    if (primary[a] and primary[b] or auxiliary[a] and auxiliary[b]
            or primary[a] and auxiliary[b] or primary[b] and auxiliary[a]):
        reason = "cross_round_conflict"
    elif set(reasons) <= {"technical_failure", "missing_scores"}:
        reason = "technical_failure_or_missing_scores"
    elif "excess_tradeoff" in reasons:
        reason = "excess_tradeoff"
    elif "score_gap_small" in reasons or "excess_gap_small" in reasons:
        reason = "small_gap_or_insufficient_votes"
    else:
        reason = "insufficient_consistent_votes"
    return "abstain", None, reason


def pair_schema(registry, *, include_cgroup=False):
    observation = feature_schema(registry)
    if not include_cgroup:
        observation["metrics"] = {k: v for k, v in observation["metrics"].items() if k not in CGROUP_METRICS}
        observation["feature_names"] = [k for k in observation["feature_names"] if k not in CGROUP_METRICS]
        observation["excluded_metrics"] = {**observation["excluded_metrics"],
                                           **dict.fromkeys(sorted(CGROUP_METRICS), "Requires matching workload cgroups")}
    return {"version": 1, "task": "pairwise", "observation": observation,
            "feature_names": [*observation["feature_names"], *(f"candidate_{p}" for p in POLICIES)],
            "switch_threshold": SWITCH_THRESHOLD}


def validate_pair_schema(schema):
    validate_schema(schema["observation"])
    expected = [*schema["observation"]["feature_names"], *(f"candidate_{p}" for p in POLICIES)]
    if (schema["version"] != 1 or schema["task"] != "pairwise"
            or schema["feature_names"] != expected or schema["switch_threshold"] != SWITCH_THRESHOLD):
        raise ValueError("Invalid pairwise feature schema")


def candidate_vector(observation, candidate):
    return [*observation, *(int(candidate == policy) for policy in POLICIES)]


def recommendation(current, scores, threshold=SWITCH_THRESHOLD):
    known = [(score, candidate) for candidate, score in scores.items() if score is not None]
    if not known:
        return current, "no_supported_candidates"
    highest = max(score for score, _ in known)
    tied = [candidate for score, candidate in known if score == highest]
    if len(tied) != 1:
        return current, "tied_best_score"
    if highest <= threshold:
        return current, "below_switch_threshold"
    return tied[0], "candidate_above_threshold"


def model_scores(model, supported, current, observation):
    candidates = [p for p in POLICIES if p != current]
    available = [p for p in candidates if (current, p) in supported]
    scores = dict.fromkeys(candidates)
    if available:
        positive = list(model.classes_).index(1)
        values = model.predict_proba([candidate_vector(observation, p) for p in available])
        scores.update(zip(available, map(float, values[:, positive]), strict=True))
    return scores
