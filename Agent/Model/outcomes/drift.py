"""Compare two audited development archives. Never emit features or training labels."""
# Differences between archives are diagnostic evidence, not permission to mix environments.
import argparse
from collections import defaultdict
from pathlib import Path
from statistics import mean, median

from ..data.evidence import read_evidence
from ..data.records import read_csv, write_csv
from ..features import read_json, write_json
from .dataset import load_examples
from .partitions import utc_cutoff, utc_stamp
from .pressure_tail import PRESSURE


# Offline matching tolerances in percentage points, tasks/CPU and percentage points.
TOLERANCE = dict(zip(PRESSURE, (5., .15, 5.), strict=True))


def describe(group, windows):
    observed = [r for r in group if r["strict_front_met"] is not None]
    vectors = [windows[r["run_id"]] for r in observed if r["run_id"] in windows]
    return dict(runs=len(group), measured=len(observed), windows=len(vectors),
                technical_failures=sum(not r["technical_valid"] for r in group),
                pass_rate=mean(r["strict_front_met"] for r in observed) if observed else None,
                back_eps=median(float(r["back_events_s"]) for r in observed) if observed else None,
                **{k: median(float(v[k]) for v in vectors) if vectors else None for k in PRESSURE})


def summarize(dataset, split=None):
    """Count all attempts, but compute performance only on technically usable runs."""
    schema, env, examples = load_examples(dataset, "main")
    windows = {r["run_id"]: r for r in read_csv(dataset / "main/windows.csv")}
    groups, periods = defaultdict(list), defaultdict(list)
    for r in read_evidence(dataset).values():
        if r["case"] != "mixed":
            continue
        era = "new"
        if split is not None:
            era = "early" if utc_stamp(r["queue"]) < split else "recent"
        threads = f'{r["front_workers"]}x{r["back_threads"]}'
        periods[era, r["queue"], threads, r["scheduler"]].append(r)
        groups[era, r["config_id"], threads, r["scheduler"]].append(r)
    profiles = [dict(era=era, config=cid, threads=threads, current=policy,
                     rps=float(rows[0]["target_rps"]), **describe(rows, windows))
                for (era, cid, threads, policy), rows in sorted(groups.items())]
    slices = [dict(era=era, queue=q, threads=threads, current=policy, **describe(rows, windows))
              for (era, q, threads, policy), rows in sorted(periods.items())]
    return schema, env, examples, profiles, slices


def matched(history, new):
    """Exact repeats first, then one-to-one neighbors without replacement within each era."""
    distances = []
    for a in history:
        for b in new:
            if (a["current"], a["threads"]) != (b["current"], b["threads"]):
                continue
            exact = a["config"] == b["config"]
            distance = None
            if a["windows"] and b["windows"]:
                distance = max(abs(a[k] - b[k]) / tol for k, tol in TOLERANCE.items())
            if exact or (distance is not None and distance <= 1):
                order = (not exact, distance if distance is not None else float("inf"),
                         a["config"], b["config"])
                distances.append((order, a, b))
    used = set()
    for (approximate, *_), a, b in sorted(distances, key=lambda x: x[0]):
        keys = {(a["era"], a["current"], side, p["config"]) for side, p in enumerate((a, b))}
        if keys & used:
            continue
        used.update(keys)
        ratio = b["back_eps"] / a["back_eps"] if a["back_eps"] and b["back_eps"] is not None else None
        delta = (b["pass_rate"] - a["pass_rate"]
                 if None not in (a["pass_rate"], b["pass_rate"]) else None)
        yield dict(era=a["era"], current=a["current"], threads=a["threads"],
                   match="near" if approximate else "exact", pass_delta=delta, back_ratio=ratio,
                   **{f"{side}_{k}": value for side, p in (("old", a), ("new", b))
                      for k, value in p.items() if k not in ("era", "current", "threads")})


def tail_breakdown(model_dir, schema, env, rows, new, split, threads):
    """Use a frozen model from the new archive to locate above-range cases in history."""
    from ..predictor import PolicyPredictor
    from Agent.Switcher.mapping import MappingConfig
    from .validation import absolute_scores, decision_sources, evaluate_partition

    meta = read_json(model_dir / "model_metadata.json")
    predictor = PolicyPredictor.load(model_dir)
    ids = {r.config_id for r in new}
    if (meta["task"] != "outcomes" or not meta.get("pressure_tail")
            or set(meta["training_config_ids"]) != ids
            or predictor.environment != env or predictor.schema["observation"] != schema):
        raise ValueError("Expected a pressure-tail model trained on the new development archive")
    mapping = MappingConfig(**read_json(model_dir / "validation.json")["mapping"])
    report = {}
    for era, early in (("early", True), ("recent", False)):
        held = [r for r in rows if r.config_id not in ids and (utc_stamp(r.period) < split) == early]
        if not held:
            continue
        decisions, audit, _ = evaluate_partition(predictor.model, held, era, mapping)
        tails = [p for p in decisions if p["estimate_source"] == "pressure_tail"]
        groups = defaultdict(list)
        for p in tails:
            groups[threads[p["config_id"]], p["current"]].append(p)
        report[era] = dict(windows=len(tails), configs=len({p["config_id"] for p in tails}),
                           groups=[dict(threads=t, current=c, **decision_sources(group)["pressure_tail"])
                                   for (t, c), group in sorted(groups.items())],
                           counts=decision_sources(tails).get("pressure_tail", {}),
                           scores=absolute_scores([p for p in audit if p["source"] == "pressure_tail"]))
    return report


def audit(history, dataset, output, period_split, tail_model=None):
    sources = [history, dataset] + ([tail_model] if tail_model else [])
    output = output.resolve()
    if any(output.is_relative_to(p.resolve()) or p.resolve().is_relative_to(output) for p in sources):
        raise ValueError("Use a separate diagnostic directory")
    split = utc_cutoff(period_split)
    schema, env, rows, old, slices = summarize(history, split)
    other_schema, other_env, new_rows, new, new_slices = summarize(dataset)
    if env != other_env or schema != other_schema:
        raise ValueError("Development archive environments or schemas differ")
    if {r["era"] for r in old} != {"early", "recent"}:
        raise ValueError("UTC split needs history on both sides")
    pairs = list(matched(old, new))
    report = dict(split=period_split, tolerances=TOLERANCE, comparisons=[])
    for era in ("early", "recent"):
        for match in ("exact", "near"):
            group = [p for p in pairs if p["era"] == era and p["match"] == match]
            ratios = [r["back_ratio"] for r in group if r["back_ratio"] is not None]
            deltas = [r["pass_delta"] for r in group if r["pass_delta"] is not None]
            report["comparisons"].append(dict(
                era=era, match=match, policy_pairs=len(group), old_configs=len({r["old_config"] for r in group}),
                new_configs=len({r["new_config"] for r in group}), measured=len(deltas),
                mean_pass_delta=mean(deltas) if deltas else None,
                back_pairs=len(ratios), median_back_ratio=median(ratios) if ratios else None))
    if tail_model:
        threads = {p["config"]: p["threads"] for p in old}
        report["tail"] = tail_breakdown(tail_model, schema, env, rows, new_rows, split, threads)
    output.mkdir(parents=True, exist_ok=True)
    for name, table in (("profiles", old + new), ("periods", slices + new_slices), ("matched", pairs)):
        if table:
            write_csv(output / f"{name}.csv", list(table[0]), table)
    write_json(output / "summary.json", report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", type=Path, required=True)
    parser.add_argument("--dataset-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--period-split", required=True, metavar="YYYYMMDDTHHMMSS")
    parser.add_argument("--tail-model", type=Path)
    args = parser.parse_args()
    audit(args.history, args.dataset_dir, args.output_dir, args.period_split, args.tail_model)
