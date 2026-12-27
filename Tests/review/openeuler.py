"""Audit offline openEuler logs without root, a scheduler, or ML dependencies."""
import argparse
import csv
import json
from collections import Counter, defaultdict
from decimal import Decimal
from itertools import chain
from pathlib import Path
from statistics import median, quantiles


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def starts(meta):
    """Split consecutive selections of the same scheduler at a round boundary.

    The archive has 30 s trials with cooldowns. Validate all 12 groups against
    the recorded randomized order, including repeated policies across rounds.
    """
    groups = []
    for event in meta["scheduler_controller"]["startup_transitions"]:
        if (not groups or groups[-1][-1]["policy"] != event["policy"]
                or event["monotonic_s"] - groups[-1][-1]["monotonic_s"] > 15):
            groups.append([])
        groups[-1].append(event)
    if [g[0]["policy"] for g in groups] != list(chain.from_iterable(meta["orders"])):
        raise ValueError("unmatched transitions and randomized schedule")
    for idx, group in enumerate(groups):
        policy = group[0]["policy"]
        if group[0]["state"]["state"] != "disabled":
            raise ValueError("unexpected first observed state")
        if policy == "default":
            continue
        ops = meta["scheduler_commands"][policy]["ops"]
        for event in group:
            state = event["state"]
            if state["state"] == "enabled" and state["ops"] == ops and state["switch_all"] == "1":
                yield idx // 4 + 1, policy, event["monotonic_s"] - group[0]["monotonic_s"]
                break
        else:
            yield idx // 4 + 1, policy, None


def phase_examples(rows):
    """Recheck candidate demonstration phases using the original strict bounds."""
    for front, back, rate in [(8, 14, 250), (14, 4, 500), (14, 8, 250), (14, 8, 125)]:
        selected = [r for r in rows if r["case"] == "mixed" and
                    (int(r["front_workers"]), int(r["back_threads"]), int(r["target_rps"])) == (front, back, rate)]
        print("phase", front, back, rate, sorted({Path(r["summary_path"]).parents[2].name for r in selected}))
        for policy in ("default", "scx_lavd", "scx_bpfland", "scx_rusty"):
            subset = [r for r in selected if r["scheduler"] == policy and r["technical_valid"] == "True"]
            if not subset:
                continue
            passes = sum(Decimal(r["request_p99_us"]) <= Decimal(r["latency_limit_us"])
                         and abs(Decimal(r["actual_rps"]) - rate) <= rate * Decimal(r["rps_tolerance"])
                         for r in subset)
            p99_ms = median(float(r["request_p99_us"]) / 1000 for r in subset)
            print(policy, "met/technical", passes, len(subset), "median p99 (ms)", p99_ms)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("TestData/historical"))
    root = parser.parse_args().data
    with (root / "round-results.csv").open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    batches = sorted({Path(r["summary_path"]).parent for r in rows})
    queues = sorted({b.parents[1] for b in batches})
    frozen = defaultdict(set)
    for queue in queues:
        info = read(root / queue / "preflight.json")
        if info["collector"]["authorized_probes"]["scheduler"] != "attached":
            raise ValueError(f"{queue}: no attached scheduler probe at authorized preflight")
        for path, digest in info["frozen_files"].items():
            if Path(path).name in {"scx_lavd", "scx_bpfland", "scx_rusty", "scheduler.bpf.o",
                                   "wisp-collector", "sysbench", "schbench", "control.py"}:
                frozen[path].add(digest)
    for name in sorted(frozen):
        print(name, *sorted(frozen[name]))
    inventory, phases, elapsed = Counter(), Counter(), defaultdict(list)
    for batch in batches:
        snap = read(root / batch / "snapshot.json")
        meta = read(root / batch / "metadata.json")
        machine = snap["machine"]
        inventory[machine["os_release"].splitlines()[0], machine["os_release"].splitlines()[1],
                  machine["uname"][2], snap["online_cpus"], meta["config"]["scheduler_settle_s"],
                  meta["scheduler_controller"]["status"], meta["final_scheduler"]["state"]] += 1
        for num, policy, delay in starts(meta):
            case = meta["config"]["case"]
            phases[case, policy, delay is not None] += 1
            if delay is None:
                print("Unconfirmed:", batch / f"run-{num:03d}" / policy)
            elif case == "mixed":
                era = "late" if batch.parents[1].name >= "20261208T081038" else "early"
                elapsed[policy, era].append(delay)
                elapsed[policy, "all"].append(delay)
    print("queues, batches, attempts", len(queues), len(batches), len(rows))
    print("OS, version, kernel, online CPUs, settle, controller, final state", inventory)
    print("case, target, enabled observed", sorted(phases.items()))
    print("mixed target, era, n, p50, p95, max (seconds from observed disabled to enabled)")
    for k, values in sorted(elapsed.items()):
        p95 = quantiles(values, n=100, method="inclusive")[94]
        print(*k, len(values), *[round(t, 3) for t in (median(values), p95, max(values))])
    phase_examples(rows)


if __name__ == "__main__":
    main()
