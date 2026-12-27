"""One current observation with masked supervision from the same experimental round."""
# Alternate scheduler outcomes supply labels, never alternate scheduler observations as input.
from collections import defaultdict
from dataclasses import dataclass
import math

from ..data.evidence import load_features, read_evidence
from ..features import POLICIES, observation_contract, read_json
from ..pairwise.rules import front_met
from ..scoring import Outcome
from .partitions import block_number, require_development


@dataclass(frozen=True)
class Example:
    run_id: str
    config_id: str
    current: str
    vector: list[float]
    passed: bool
    targets: dict[str, Outcome]
    period: str = ""  # splitting only, never part of vector
    window_weight: float = 1.  # training only, sums to one per source run
    batch_id: str = ""  # identifies independent repeats, never a feature


# Mask missing outcomes and learn throughput ratios only when both foreground runs pass.
def targets(current, group):
    """Keep ties and failures. A technical failure supplies no label for its action."""
    result = {}
    for name, other in group.items():
        if name == current["scheduler"] or other["strict_front_met"] is None:
            continue
        a, b = current["strict_front_met"], other["strict_front_met"]
        x, y = current["back_events_s"], other["back_events_s"]
        gain = math.log(y / x) if a and b and x > 0 and y > 0 else None
        result[name] = Outcome(float(b and not a), float(a and not b), float(a and b),
                               1, gain, int(gain is not None))
    return result


def load_examples(dataset, view, *, pressure_only=None, features=None):
    source = read_json(dataset / view / "feature_schema.json")["observation"]
    if source != observation_contract(include_cgroup=view == "cgroup"):
        raise ValueError("Unexpected observation contract")
    if features is None:
        features = "full" if pressure_only is False else "pressure"
    elif pressure_only is not None:
        raise ValueError("Choose only one feature selector")
    obs = observation_contract(include_cgroup=view == "cgroup", profile=features)
    configs = read_json(dataset / "configurations.json")
    evidence = read_evidence(dataset)
    groups, queues = defaultdict(dict), {}
    environment = None
    for row in evidence.values():
        if row["case"] != "mixed":
            continue
        require_development(row.get("queue", ""))
        cid = row["config_id"]
        config = configs[cid]
        env = dict(kernel=config["kernel"][2], os_release=config["os_release"], cpus=config["cpus"])
        if environment is not None and env != environment:
            raise ValueError("Train separate models for different kernels, OS releases or CPU sets")
        environment = env
        key = cid, row["batch_id"], row["round"]
        queue = row.get("queue", "")
        if queues.setdefault(key, queue) != queue:
            raise ValueError(f"Cannot create pairs from a split round: {key}")
        group = groups[key]
        name = row["scheduler"]
        if name not in POLICIES or name in group or row["strict_front_met"] != front_met(row):
            raise ValueError(f"Invalid policy or foreground evidence: {row['run_id']}")
        group[name] = row

    examples, seen = [], set()
    for window in load_features(dataset / view / "windows.csv", obs["feature_names"]):
        if window["case"] != "mixed":
            continue
        uid = window["run_id"]
        row = evidence[uid]
        cid, current = row["config_id"], row["scheduler"]
        vector = window["vector"]
        if (uid in seen or row["case"] != "mixed" or window["config_id"] != cid
                or window["current_policy"] != current
                or vector[-len(POLICIES):] != [int(p == current) for p in POLICIES]
                or any(window[k] != row[f"{view}_{k}"] for k in ("window_start_ns", "window_end_ns"))):
            raise ValueError(f"Mismatched observation: {uid}")
        seen.add(uid)
        if row["strict_front_met"] is None:
            continue
        actions = targets(row, groups[cid, row["batch_id"], row["round"]])
        if actions:
            queue = row.get("queue", "")
            block = block_number(queue)
            period = f"block-{block:04}" if block else queue
            examples.append(Example(uid, cid, current, vector, row["strict_front_met"], actions, period,
                                    batch_id=row["batch_id"]))
    if not examples:
        raise ValueError("No comparable mixed workloads with observations")
    return obs, environment, examples
