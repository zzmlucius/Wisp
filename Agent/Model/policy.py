"""Portable, versioned snapshots of a trained Wisp model and its runtime decisions."""
# A policy identity binds model artifacts, observation schema and mapping parameters together.
import argparse
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

from .features import CGROUP_METRICS, read_json, write_json
from .predictor import PolicyPredictor, model_filename
from .sampling import INTERVALS_MS, check_interval
from Agent.Switcher.mapping import MappingConfig


DESCRIPTORS = ("model_metadata.json", "feature_schema.json")
MANIFEST = "policy.json"


@dataclass(frozen=True)
class RuntimePolicy:
    predictor: PolicyPredictor
    mapping: MappingConfig
    interval_ms: int
    directory: Path
    policy_id: str | None = None

    @property
    def files(self):
        artifact = getattr(self.predictor, "artifact", "model.joblib")
        paths = [self.directory / name for name in (artifact, *DESCRIPTORS)]
        if self.policy_id:
            paths.append(self.directory.parent / MANIFEST)
        return paths


def check_model(predictor, sample_interval_ms=1000):
    obs = predictor.schema.get("observation", predictor.schema)
    missing = CGROUP_METRICS.intersection(obs["metrics"])
    if missing:
        raise ValueError(f"This agent has no foreground/background cgroups: {sorted(missing)}")
    if type(sample_interval_ms) is not int or sample_interval_ms not in INTERVALS_MS:
        raise ValueError("Invalid raw sample interval")
    check_interval(obs, sample_interval_ms * 10**6)
    window = obs["window"]
    if window["interval_ns"] != 10**9 or window["samples"] != 5:
        raise ValueError("Expected five 1-second samples")


def fingerprints(directory):
    artifact = model_filename(read_json(directory / "model_metadata.json"))
    return {name: sha256((directory / name).read_bytes()).hexdigest() for name in (artifact, *DESCRIPTORS)}


def identity(settings):
    encoded = json.dumps(settings, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return sha256(encoded).hexdigest()


def load_frozen(path):
    """Check for accidental changes before deserializing. The directory must still be trusted."""
    settings = read_json(path / MANIFEST)
    expected = settings.pop("policy_id")
    if (settings["version"] != 1 or identity(settings) != expected
            or settings["sha256"] != fingerprints(path / "model")):
        raise ValueError("Frozen policy or model files changed")
    mapping = MappingConfig(**settings["mapping"])
    if asdict(mapping) != settings["mapping"]:
        raise ValueError("Incomplete frozen mapping")
    model = PolicyPredictor.load(path / "model")
    interval = settings["sample_interval_ms"]
    check_model(model, interval)
    if (model.schema.get("task") != "outcomes" or model.model_name != settings["model"]
            or not model.environment or model.environment != settings["environment"]):
        raise ValueError("Snapshot requires a matching outcome model and training environment")
    model.policy_id = expected
    return RuntimePolicy(model, mapping, interval, path / "model", expected)


def load_runtime(path, mapping_path=None, interval_ms=None):
    """Keep the original unbundled model interface for development."""
    if (path / MANIFEST).is_file():
        if mapping_path is not None or interval_ms is not None:
            raise ValueError("Frozen policy already specifies mapping and sample interval")
        return load_frozen(path)
    mapping = MappingConfig(**read_json(mapping_path)) if mapping_path else MappingConfig()
    return RuntimePolicy(PolicyPredictor.load(path), mapping, 1000 if interval_ms is None else interval_ms, path)


def freeze(source, output, *, mapping_path=None, interval_ms=1000):
    """Copy the three inference inputs only. Never copy training data or overwrite a snapshot."""
    source, output = source.resolve(), output.resolve()
    if output.exists() or output.is_relative_to(source):
        raise ValueError("Choose a new directory outside the source model")
    params = read_json(mapping_path) if mapping_path else read_json(source / "validation.json")["mapping"]
    mapping = MappingConfig(**params)
    files = fingerprints(source)
    metadata = read_json(source / "model_metadata.json")
    if metadata["task"] != "outcomes" or not metadata.get("training_config_ids"):
        raise ValueError("Expected an audited outcome model with training configuration IDs")
    settings = dict(version=1, model=metadata["model_name"], environment=metadata["environment"],
                    sample_interval_ms=interval_ms, mapping=asdict(mapping), sha256=files)
    key = identity(settings)
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as tmp:
        folder = Path(tmp) / "policy"
        (folder / "model").mkdir(parents=True)
        for name in files:
            copyfile(source / name, folder / "model" / name)
        write_json(folder / MANIFEST, dict(policy_id=key, **settings))
        load_frozen(folder)
        folder.rename(output)
    return key


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    create = commands.add_parser("freeze")
    create.add_argument("--model", type=Path, required=True, help="Trusted trained outcome directory")
    create.add_argument("--output", type=Path, required=True)
    create.add_argument("--mapping", type=Path, help="Use this mapping instead of the training validation mapping")
    create.add_argument("--sample-interval-ms", type=int, choices=INTERVALS_MS, default=1000)
    commands.add_parser("verify").add_argument("folder", type=Path, help="Trusted policy snapshot")
    args = parser.parse_args(argv)
    try:
        if args.action == "freeze":
            key = freeze(args.model, args.output, mapping_path=args.mapping, interval_ms=args.sample_interval_ms)
        else:
            key = load_frozen(args.folder).policy_id
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    print("policy_id", key)


if __name__ == "__main__":
    main()
