"""Partition raw runs before creating directional training pairs."""
# Derive partitions from source runs before expanding them into correlated training examples.
from collections import defaultdict
from datetime import datetime
import re

from ..data.records import read_csv


def utc_stamp(period):
    """Numbered blocks have no implicit UTC order."""
    if not re.match(r"^\d{8}T\d{6}(?:$|[.-])", period):
        raise ValueError(f"Expected UTC queue prefix in {period!r}")
    return datetime.strptime(period[:15], "%Y%m%dT%H%M%S")


def utc_cutoff(split):
    if len(split) != 15:
        raise ValueError("Expected YYYYMMDDTHHMMSS")
    return utc_stamp(split)


def utc_split(rows, split):
    cutoff = utc_cutoff(split)
    earlier, later = [], []
    for row in rows:
        (earlier if utc_stamp(row.period) < cutoff else later).append(row)
    if not earlier or not later:
        raise ValueError("UTC split needs observations on both sides")
    return earlier, later


def block_number(queue):
    """Queues with the same development block number belong to one period."""
    tag = re.search(r"(?:^|-)(?:pilot|coarse|refine)-block-(\d+)$", queue)
    return int(tag[1]) if tag else None


def require_development(queue):
    if re.search(r"(?:^|-)(holdout|transfer)-block-\d+$", queue):
        raise ValueError(f"Blind queues cannot be used for development: {queue}")


def group_folds(dataset, mode):
    """Return a fold per run, including failed/missing-window candidate runs."""
    if mode not in ("block", "threads"):
        raise ValueError(f"Unknown validation group: {mode}")
    folds, rounds, threads = {}, {}, {}
    configs = defaultdict(set)
    for row in read_csv(dataset / "run_evidence.csv"):
        if row["case"] != "mixed":
            continue
        uid, cid = row["run_id"], row["config_id"]
        queue = row["queue"]
        require_development(queue)
        pair = int(row["front_workers"]), int(row["back_threads"])
        if min(pair) < 1 or threads.setdefault(cid, pair) != pair:
            raise ValueError(f"Inconsistent worker counts for {cid}")
        if mode == "threads":
            fold = f"{pair[0]}x{pair[1]}"
        else:
            # pilot-block-01 and coarse-block-01 belong to the same period.
            fold = block_number(queue)
            if not fold:
                raise ValueError(f"Expected numbered development blocks, got {queue!r}")
        key = cid, row["batch_id"], int(row["round"])
        if uid in folds or rounds.setdefault(key, fold) != fold:
            raise ValueError(f"Duplicate run or split round: {uid}")
        folds[uid] = fold
        configs[fold].add(cid)
    if len(configs) < 2:
        raise ValueError(f"Need at least two {mode} groups")
    if mode == "block" and not set.intersection(*configs.values()):
        raise ValueError("No repeated configuration across blocks")
    return folds


def period_folds(dataset, split):
    """Diagnostic only. Never split observations from one configuration across periods."""
    groups = {}
    for row in read_csv(dataset / "run_evidence.csv"):
        if row["case"] == "mixed":
            late = row["queue"] >= split
            if groups.setdefault(row["config_id"], late) != late:
                raise ValueError("A configuration spans both periods")
    return groups
