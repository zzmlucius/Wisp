"""Validate the pinned schbench binary and construct native workload commands."""
# Verify native capabilities and CPU affinity before assembling the schbench command line.
import hashlib
import json
import math
import os
from pathlib import Path
import re

from compilebench_runner.cli import ConfigError
from compilebench_runner.system import command_output, digest


PROJECT = Path(__file__).resolve().parents[1]


def cpuset(text):
    if isinstance(text, list):
        if not text or any(type(cpu) is not int or not 0 <= cpu < 1024 for cpu in text):
            raise ConfigError("CPU 数组须包含 0–1023 范围内的整数")
        return sorted(set(text))
    if not isinstance(text, str) or not re.fullmatch(r"\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*", text):
        raise ConfigError("cpus 使用明确的 CPU 范围，例如 0-13 或 0-3,6；不使用 auto")
    cpus = set()
    for group in text.split(","):
        start, _, end = group.partition("-")
        start, end = int(start), int(end or start)
        if end < start or end >= 1024:
            raise ConfigError("CPU 范围倒置或超过 schbench CPU_SETSIZE=1024")
        cpus.update(range(start, end + 1))
    return sorted(cpus)


def finite(value, name, minimum=0, positive=False):
    if type(value) not in (int, float) or not math.isfinite(value) or value < minimum or (positive and value == 0):
        raise ConfigError(f"{name} 必须为有限{'正' if positive else '非负'}数")
    return value


def effective(cfg):
    return {key: value for key, value in cfg.items() if not key.startswith("_")}


def load_config(path, fixed=False, rps=None, output=None):
    path = Path(path).resolve()
    raw = path.read_bytes()
    cfg = json.loads(raw)
    if not isinstance(cfg, dict):
        raise ConfigError("schtest.json 顶层必须为对象")
    cfg["program"] = str((path.parent / Path(cfg["program"]).expanduser()).resolve())
    program = Path(cfg["program"])
    if not program.is_file() or not os.access(program, os.X_OK):
        raise ConfigError(f"schbench 程序不存在或不可执行: {program}；请先执行 ./build-schbench")
    cfg["cpus"] = cpuset(cfg["cpus"])
    available = set(os.sched_getaffinity(0))
    if not set(cfg["cpus"]) <= available:
        raise ConfigError(f"配置 CPU 不在当前可用 CPU 中: {sorted(set(cfg['cpus']) - available)}")
    cfg["mode"] = "fixed_rps" if fixed else "best_effort"
    workload = cfg["workload"]
    if not isinstance(workload, dict):
        raise ConfigError("workload 必须为对象")
    defaults = {"message_threads": 1, "worker_threads": len(cfg["cpus"]), "runtime_s": 60,
                "cache_footprint_kb": 256, "operations": 5, "sleep_us": 100,
                "locking": True, "warmup_s": 0, "zero_interval_s": 0}
    if set(workload) - set(defaults):
        raise ConfigError(f"不支持的 workload 参数: {sorted(set(workload) - set(defaults))}")
    workload = {**defaults, **workload}
    for key in ("message_threads", "worker_threads", "runtime_s", "cache_footprint_kb", "operations", "sleep_us"):
        value = workload[key]
        if type(value) is not int or value < (0 if key == "sleep_us" else 1) or value > 2**31 - 2:
            raise ConfigError(f"workload.{key} 必须为有效整数")
    if type(workload["locking"]) is not bool:
        raise ConfigError("workload.locking 必须为布尔值")
    if any(type(workload[key]) is not int or workload[key] != 0 for key in ("warmup_s", "zero_interval_s")):
        raise ConfigError("当前场景固定 warmup_s=0、zero_interval_s=0，保留整次累计统计")
    cfg["workload"] = workload
    if rps is not None:
        if not fixed:
            raise ConfigError("--rps 只用于 -R 固定请求率模式")
        cfg["rps"] = rps
    cfg.setdefault("rps", None)
    if cfg["rps"] is not None and (type(cfg["rps"]) is not int or not 1 <= cfg["rps"] <= 2**31 - 1):
        raise ConfigError("rps 必须为正整数或 null")
    if fixed and (cfg["rps"] is None or cfg["rps"] < workload["message_threads"]):
        raise ConfigError("固定请求率模式须先配置有效 rps 或传入 --rps；目标至少为 message_threads")
    if fixed and cfg["rps"] % workload["message_threads"]:
        raise ConfigError("原生 schbench 按消息线程整除 RPS；目标须能被 message_threads 整除")
    finite(cfg.setdefault("rps_tolerance", 0.05), "rps_tolerance")
    if cfg["rps_tolerance"] >= 1:
        raise ConfigError("rps_tolerance 须小于 1，例如 0.05 表示 ±5%")
    for key in ("request_p99_limit_us", "wakeup_p99_limit_us"):
        if cfg.setdefault(key, None) is not None:
            finite(cfg[key], key, positive=True)
    for key, default in (("cooldown_s", 30), ("sample_interval_s", 1)):
        finite(cfg.setdefault(key, default), key, positive=(key == "sample_interval_s"))
    cfg["results_dir"] = str((Path(output).expanduser().resolve() if output is not None
                               else (path.parent / Path(cfg.get("results_dir", "bench/results")).expanduser()).resolve()))
    result = Path(cfg["results_dir"])
    # Output roots must never contain code, the executable, or the live config.
    for protected in (PROJECT, PROJECT.parent / "Compile", program, path, PROJECT / "bench/src", PROJECT / "bench/build"):
        if protected.is_relative_to(result):
            raise ConfigError(f"results_dir 不得包含代码、源码、程序或配置: {result}")
    for protected in (PROJECT / "schbench_runner", PROJECT / "tests", PROJECT / "upstream", PROJECT / "bench/src",
                      PROJECT / "bench/build", PROJECT.parent / "Compile"):
        if result.is_relative_to(protected):
            raise ConfigError(f"results_dir 不得写入代码、源码、构建或 Compile 目录: {result}")
    cfg.setdefault("temperature_sensor", None)
    cfg.setdefault("cgroup_parent", None)
    if cfg["temperature_sensor"]:
        cfg["temperature_sensor"] = str((path.parent / Path(cfg["temperature_sensor"]).expanduser()).resolve())
    if cfg["cgroup_parent"]:
        cfg["cgroup_parent"] = str(Path(cfg["cgroup_parent"]).expanduser().resolve())
    cfg["_config_path"] = str(path)
    cfg["_config_sha256"] = hashlib.sha256(raw).hexdigest()
    cfg["_program_sha256"] = digest(program)
    if cfg.get("provenance"):
        provenance = (path.parent / Path(cfg["provenance"]).expanduser()).resolve()
        cfg["provenance"] = str(provenance)
        data = json.loads(provenance.read_text())
        if data.get("binary_sha256") != cfg["_program_sha256"]:
            raise ConfigError("程序摘要与来源记录不一致；请重新 ./build-schbench 或更新程序来源")
        cfg["_provenance"] = data
        cfg["_provenance_sha256"] = digest(provenance)
    info = command_output([cfg["program"], "--help"])
    text = info.get("output", "")
    if "schbench" not in text.lower() or any(flag not in text for flag in ("-m", "-t", "-r", "-F", "-n", "-s", "-w", "-z", "-i")):
        raise ConfigError("程序 --help 未确认所需 schbench 参数（包括 -w 0、-z 0）；不猜测版本兼容性")
    if fixed and "-R" not in text:
        raise ConfigError("当前 schbench 未声明支持 -R")
    if not workload["locking"] and "-L" not in text:
        raise ConfigError("当前 schbench 未声明支持 -L")
    cfg["_native_help"] = info
    cfg["_native_json"] = "-j" in text and "--json" in text
    return cfg


def native_command(cfg, attempt):
    w = cfg["workload"]
    command = [cfg["program"], "-m", str(w["message_threads"]), "-t", str(w["worker_threads"]),
               "-r", str(w["runtime_s"]), "-F", str(w["cache_footprint_kb"]),
               "-n", str(w["operations"]), "-s", str(w["sleep_us"]), "-w", "0", "-z", "0",
               "-i", str(w["runtime_s"] + 1)]
    if not w["locking"]:
        command.append("-L")
    if cfg["mode"] == "fixed_rps":
        command.extend(["-R", str(cfg["rps"])])
    if cfg["_native_json"]:
        command.extend(["-j", str(attempt / "native.json")])
    return command


def append_error(row, message):
    row["valid"] = False
    row["error"] = "; ".join(dict.fromkeys(filter(None, [row["error"], message])))
