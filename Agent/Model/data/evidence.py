"""Shared readers for the audited run table and Collector windows."""
# Use the audited run identities to join measurements with their own collector traces.
from decimal import Decimal
import math

from .records import read_csv

DECIMALS = ("target_rps", "actual_rps", "request_p99_us", "back_events_s",
            "latency_limit_us", "rps_tolerance")


def parse_number(value):
    if value in ("", None):
        return None
    n = Decimal(str(value))
    if not n.is_finite() or n < 0:
        raise ValueError(f"Invalid measurement: {value}")
    return n


def boolean(value):
    if value not in ("True", "False"):
        raise ValueError(f"Invalid boolean: {value}")
    return value == "True"


def read_evidence(path):
    evidence = {}
    for row in read_csv(path / "run_evidence.csv"):
        run_id = row["run_id"]
        if not run_id or run_id in evidence:
            raise ValueError(f"Missing or duplicate run: {run_id}")
        row["round"] = int(row["round"])
        for name in DECIMALS:
            row[name] = parse_number(row[name])
        row["technical_valid"] = boolean(row["technical_valid"])
        row["strict_front_met"] = boolean(row["strict_front_met"]) if row["strict_front_met"] else None
        evidence[run_id] = row
    return evidence


def load_features(path, names):
    rows = read_csv(path)
    for row in rows:
        row["vector"] = [float(row[name]) for name in names]
        if not all(map(math.isfinite, row["vector"])):
            raise ValueError(f"{path}: nonfinite features")
    return rows
