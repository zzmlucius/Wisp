"""Re-use verified same-start pairs in a new calibration directory."""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from shutil import copytree

from Tests.competition.plan import directory, identity, read, save
from Tests.calibration.transition_probe import HEADER, SOURCE_HASH
from Tests.calibration.transition_report import audit, comparable
from Tests.calibration.transition_study import build


def artifacts(plan):
    # gcc -g includes the unique working directory. Compare the instrumented
    # input and build flags below, not the debug binary from the previous run.
    return {Path(k).name: v for k, v in plan["sha256"].items() if Path(k).name != "schbench-trace"}


def build_inputs(plan):
    probe = plan["probe"]
    flags = list(probe["command"])
    flags[flags.index("-o") + 1] = "<output>"
    return probe["sha256"], probe["instrumented_sha256"], flags, artifacts(plan)


@dataclass
class Resume:
    folder: Path
    plan: dict
    records: dict

    def install(self, root, plan, machine):
        previous = read(self.folder / "machine.json")
        if (any(previous[k] != machine[k] for k in ("uname", "os_release", "available_cpus", "power"))
                or any(self.plan.get(k) != v for k, v in plan.items()
                       if k not in ("started_utc", "probe", "sha256"))
                or build_inputs(self.plan) != build_inputs(plan)):
            raise ValueError("续测环境、实验程序或计划不同，请重新标定")
        # Preserve the old logs and IDs verbatim. Only new trials get the new plan ID.
        plan["resume"] = dict(archive=self.folder.parent.name, plan_id=identity(self.plan),
                              records=self.records)
        source = root / "previous"
        source.mkdir()
        save(source / "plan.json", self.plan)
        save(source / "machine.json", previous)
        for key in self.records:
            copytree(self.folder / key, root / key)


def load(archive, settings, config):
    state = read(archive / "status.json")
    root = archive / "transitions"
    plan = read(root / "plan.json")
    expected = build(other=settings["other"], points=settings["points"])
    hashes = artifacts(plan)
    if (state["status"] not in ("failed", "quality_stop", "interrupted")
            or any(state[k] != settings[k] for k in ("points", "other", "policy_id"))
            or any(plan[k] != v for k, v in expected.items())
            or plan["kernel"] != "6.18.66-wisp618" or plan["cpus"] != list(range(14))
            or read(root / "config.json") != read(config)
            or hashes["transition_trace.h"] != sha256(HEADER.read_bytes()).hexdigest()
            or hashes["schbench.c"] != SOURCE_HASH):
        raise ValueError("需要同一快照、负载、探针和 VM 配置的未完成标定归档")
    keep = {}
    for block in plan["blocks"]:
        # A hold and a switch with the same initial scheduler form one pair.
        # Never combine half a pair across two launches or select on performance.
        for pair in (("aa", "ab"), ("bb", "ba")):
            paths = [directory(root, block, arm) for arm in pair]
            if not all((p / "result.json").is_file() for p in paths):
                continue
            results = [read(p / "result.json") for p in paths]
            if not all(r["status"] == "completed" for r in results):
                continue
            rows = [audit(path, plan, block, arm, record)
                    for arm, path, record in zip(pair, paths, results, strict=True)]
            if not comparable(*rows):
                continue
            for path, record in zip(paths, results, strict=True):
                keep[str(path.relative_to(root))] = dict(plan_id=record["plan_id"], result_id=identity(record))
    if not keep:
        raise ValueError("归档中没有可复用的完整配对，请去掉 --resume 重新标定")
    return Resume(root, plan, keep)
