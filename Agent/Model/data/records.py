"""Read and cross-check Finegraintest and Mixbench records."""
# Validate archived paths and measurements before treating any row as training evidence.
import csv
import hashlib
import json
import math
from dataclasses import dataclass
from itertools import zip_longest

from ..features import POLICIES, Sample, UnusableWindow, read_json
from ..sampling import check_interval, model_samples

SCORES = ("avg_rps", "request_p99_us", "back_events_s")


@dataclass(frozen=True)
class Run:
    run_id: str
    config_id: str
    batch_id: str
    run: int
    policy: str
    path: object
    technical_valid: bool
    valid: bool
    scores: dict

    def front_met(self, config, limit=None):
        target, tolerance = config["rps"], config["rps_tolerance"]
        limit = config["latency_limit_us"] if limit is None else limit
        return (self.comparable and abs(self.scores["avg_rps"] / target - 1) <= tolerance + 1e-12
                and self.scores["request_p99_us"] <= limit)

    @property
    def comparable(self):
        return self.technical_valid and all(value is not None for value in self.scores.values())


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.reader(stream)
        header = [name.strip() for name in next(reader, [])]
        if not header or not all(header) or len(set(header)) != len(header):
            raise ValueError(f"{path}: invalid CSV header")
        return [dict(zip(header, (value.strip() for value in row), strict=True)) for row in reader]


def write_csv(path, fields, records):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(records)


def number(value):
    if value in ("", None):
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return numeric if math.isfinite(numeric) and numeric >= 0 else None


def configuration(parameters, snapshot):
    machine = snapshot["machine"]
    hardware = sorted({line.strip() for line in machine["cpuinfo"].splitlines()
                       if line.startswith(("model name", "vendor_id", "microcode", "cpu cores"))})
    config = {name: parameters[name] for name in (
        "case", "front_mode", "runtime_s", "cpus", "rps", "rps_tolerance", "latency_limit_us",
        "synchronization", "schedulers")}
    for side in ("front", "back"):
        config[side] = {key: value for key, value in parameters[side].items()
                        if key not in {"program", "provenance"}}
    power = machine["power"]
    config.update(kernel=machine["uname"], os_release=machine["os_release"], hardware=hardware,
                  online_cpus=snapshot["online_cpus"], power=power,
                  program_sha256=snapshot["program_sha256"],
                  timing_validation=snapshot["timing_validation"])
    if config["rps"] <= 0 or config["latency_limit_us"] <= 0 or config["rps_tolerance"] < 0:
        raise ValueError("Invalid front workload constraints")
    if config["case"] != "mixed" or config["front_mode"] != "fixed_rps":
        raise ValueError("Expected fixed-RPS mixed workload")
    encoded = json.dumps(config, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest(), config


def summaries(root):
    if (root / "mixtest.json").is_file() and (root / "summary.csv").is_file():
        return [root], None
    batches_root = root / "results" if (root / "results").is_dir() else root
    batches = sorted(p for p in batches_root.iterdir() if (p / "mixtest.json").is_file()
                     and (p / "summary.csv").is_file())
    if not batches:
        raise ValueError(f"{root}: no batch directories with summary.csv and mixtest.json")
    aggregate = root / "summary.csv"
    return batches, read_csv(aggregate) if aggregate.is_file() else None


def read_runs(root):
    batches, aggregate = summaries(root)
    configs, runs = {}, []
    rows = {}
    for batch in batches:
        parameters = read_json(batch / "mixtest.json")
        config_id, config = configuration(parameters, read_json(batch / "snapshot.json"))
        configs[config_id] = config
        for row in read_csv(batch / "summary.csv"):
            run, policy = int(row["run"]), row["policy"]
            key = batch.name, run, policy
            if run <= 0 or policy not in POLICIES or key in rows:
                raise ValueError(f"Unknown or duplicate run: {key}")
            rows[key] = row
            path = batch / f"run-{run:03}" / policy
            attempt = read_json(path / "attempt.json")
            result = attempt["result"]
            if result["run"] != run or result["policy"] != policy:
                raise ValueError(f"{path}: attempt ID does not match summary")
            if attempt["parameters"] != parameters or attempt["cpu_affinity"] != config["cpus"]:
                raise ValueError(f"{path}: attempt configuration differs from effective batch configuration")
            scores = {name: number(row[name]) for name in SCORES}
            if (any(scores[name] != number(result[name]) for name in SCORES)
                    or row["valid"] not in {"True", "False"}
                    or (row["valid"] == "True") != result["valid"]
                    or row["exit_code"] != str(result["exit_code"] if result["exit_code"] is not None else "")):
                raise ValueError(f"{path}: summary metrics do not match attempt")
            if type(attempt["technical_valid"]) is not bool:
                raise ValueError(f"{path}: invalid technical_valid")
            runs.append(Run(f"{batch.name}/run-{run:03}/{policy}", config_id, *key, path,
                            attempt["technical_valid"], result["valid"], scores))
    if aggregate is not None:
        checked = set()
        for row in aggregate:
            key = row["batch_id"], int(row["run"]), row["policy"]
            if key not in rows or key in checked:
                raise ValueError(f"Unknown or duplicate aggregate row: {key}")
            checked.add(key)
            source = rows[key]
            if any(row[name] != source[name] for name in (*SCORES, "valid", "exit_code")):
                raise ValueError(f"Aggregate summary differs for {key}")
        if checked != rows.keys():
            raise ValueError("Aggregate summary is missing batch records")
    return configs, runs


def observation(path, schema, *, execution_bounds=None):
    prefixes = [prefix for prefix in ("finegrain-workload", "workload")
                if (path / f"{prefix}-meta.json").is_file()]
    if len(prefixes) != 1:
        raise UnusableWindow("missing or ambiguous collector metadata")
    prefix = prefixes[0]
    meta = read_json(path / f"{prefix}-meta.json")
    if meta["collection"]["status"] != "complete":
        raise UnusableWindow("collector incomplete")
    try:
        check_interval(schema, meta["interval_ns"])
    except ValueError as exc:
        raise UnusableWindow("sampling interval differs from schema") from exc
    bounds = meta["joint_process_window_ns"]
    reported_bounds = bounds["start"], bounds["end"]
    if execution_bounds is not None:
        if reported_bounds != (None, None) and reported_bounds != execution_bounds:
            raise ValueError(f"{path}: execution and Collector bounds differ")
        reported_bounds = execution_bounds
    if not all(type(v) is int for v in reported_bounds):
        raise UnusableWindow("missing joint process bounds")
    columns = meta["columns"]
    for column in columns:
        name = column["name"]
        if name in schema["metrics"]:
            if any(column[key] != schema["metrics"][name][key] for key in ("unit", "scope", "source")):
                raise ValueError(f"{path}: collector schema differs for {name}")
    names = [col["name"] for col in columns]
    rows = read_csv(path / f"{prefix}.csv")
    with (path / f"{prefix}-status.jsonl").open(encoding="utf-8") as status_file:
        samples = []
        for record, line in zip_longest(rows, status_file):
            status = json.loads(line) if line is not None else {}
            if (record is None or int(record["timestamp_monotonic_ns"]) != status.get("timestamp_monotonic_ns")
                    or len(status.get("indicators", [])) != len(names)
                    or set(record) != {"timestamp_monotonic_ns", "dt_s", *names}):
                raise ValueError(f"{path}: collector samples and status do not match")
            dt = number(record["dt_s"])
            samples.append(Sample(status["timestamp_monotonic_ns"], dt if dt is not None else math.nan,
                                  {name: number(record[name]) for name in names},
                                  dict(zip(names, status["indicators"], strict=True))))
    return list(model_samples(samples, meta["interval_ns"], schema["metrics"])), reported_bounds
