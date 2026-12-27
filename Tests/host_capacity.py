"""Read-only Fedora telemetry for a guest capacity check or a staged run."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from statistics import median
import subprocess
import tempfile
import threading
import time


def read(path, convert=str):
    try:
        return convert(path.read_text().strip())
    except (OSError, ValueError):
        return None


def sample(sysfs=Path("/sys"), proc=Path("/proc")):
    """Keep counters and frequency snapshots. Missing sensors stay unknown."""
    data = dict(monotonic_ns=time.monotonic_ns(), utc=datetime.now(timezone.utc).isoformat(),
                tuned_profile=read(Path("/etc/tuned/active_profile")),
                cpus={}, power={}, package_temp_mc=None)
    for line in (read(proc / "stat") or "").splitlines():
        if not re.match(r"cpu\d+\s", line):
            continue
        cpu, *fields = line.split()
        if len(fields) < 5 or not all(v.isdigit() for v in fields[:8]):
            continue
        ticks = list(map(int, fields[:8]))
        freq = sysfs / "devices/system/cpu" / cpu / "cpufreq"
        # guest and guest_nice are already included in user and nice.
        guest = fields[8:10]
        data["cpus"][cpu] = dict(total=sum(ticks), busy=sum(ticks) - ticks[3] - ticks[4],
                                 guest=sum(map(int, guest)) if len(guest) == 2 and all(
                                     v.isdigit() for v in guest) else None,
                                 khz=read(freq / "scaling_cur_freq", int),
                                 max_khz=read(freq / "scaling_max_freq", int),
                                 epp=read(freq / "energy_performance_preference"))
    for supply in (sysfs / "class/power_supply").glob("*"):
        if read(supply / "scope") == "Device":
            continue
        data["power"][supply.name] = {k: read(supply / k) for k in
                                      ("type", "online", "status", "capacity", "current_now", "voltage_now")}
    for zone in (sysfs / "class/thermal").glob("thermal_zone*"):
        if read(zone / "type") == "x86_pkg_temp":
            data["package_temp_mc"] = read(zone / "temp", int)
    return data


def host_identity():
    """Keep package and core layout separate from the fluctuating frequency."""
    devices = Path("/sys/bus/event_source/devices")
    try:
        version = subprocess.run(["rpm", "-q", "intel-lpmd"], capture_output=True,
                                 timeout=3, text=True, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        version = None
    return dict(kernel=read(Path("/proc/sys/kernel/osrelease")), intel_lpmd=version,
                cpu_groups={p.name: read(p / "cpus") for p in devices.glob("cpu_*")
                            if (p / "cpus").is_file()})


def per_cpu(samples):
    """Time-weight guest ticks across intervals. Never infer guest activity from busy time."""
    totals = {}
    for before, after in zip(samples, samples[1:]):
        for name, end in after["cpus"].items():
            start = before["cpus"].get(name)
            if not start:
                continue
            ticks = end["total"] - start["total"]
            busy = end["busy"] - start["busy"]
            if not 0 <= busy <= ticks or not ticks:
                continue
            row = totals.setdefault(name, dict(ticks=0, guest=0, observed=0, busy=0, mhz=[]))
            row["ticks"] += ticks
            row["busy"] += busy
            # One inconsistent /proc/stat interval must not erase the entire
            # run. Exclude its denominator too and expose the lost coverage.
            if start.get("guest") is not None and end.get("guest") is not None:
                if 0 <= end["guest"] - start["guest"] <= ticks:
                    row["guest"] += end["guest"] - start["guest"]
                    row["observed"] += ticks
            if busy >= .6 * ticks and end.get("khz"):
                row["mhz"].append(end["khz"] / 1000)
    return {cpu: dict(busy_pct=100 * r["busy"] / r["ticks"],
                      guest_pct=100 * r["guest"] / r["observed"] if r["observed"] else None,
                      guest_coverage=100 * r["observed"] / r["ticks"],
                      busy_mhz=median(r["mhz"]) if r["mhz"] else None)
            for cpu, r in totals.items()}


def summarize(samples, log=""):
    """Median snapshots of busy CPUs. Idle cores must not mask a frequency drop."""
    early, steady = [], []
    temps = [s["package_temp_mc"] for s in samples if s.get("package_temp_mc") is not None]
    for prev, now in zip(samples, samples[1:]):
        busy = []
        for cpu, end in now["cpus"].items():
            start = prev["cpus"].get(cpu)
            if not start or not end["khz"]:
                continue
            ticks = end["total"] - start["total"]
            if ticks > 0 and end["busy"] - start["busy"] >= .60 * ticks:
                busy.append(end["khz"] / 1000)
        if busy:
            elapsed = (now["monotonic_ns"] - samples[0]["monotonic_ns"]) / 1e9
            if elapsed <= 1:
                early.append(median(busy))
            elif elapsed >= 3:
                steady.append(median(busy))
    # These intervals are diagnostics only. Capacity is based on the native final totals.
    eps = {int(t): float(rate) for t, rate in re.findall(
        r"^\[\s*(\d+)s\s*\]\s+thds:\s*\d+\s+eps:\s*([0-9]+(?:\.[0-9]+)?)\b", log, re.M)}
    tail = [v for sec, v in eps.items() if sec > 3]
    return dict(sample_count=len(samples), early_busy_mhz=median(early) if early else None,
                steady_busy_mhz=median(steady) if steady else None,
                peak_temp_c=max(temps) / 1000 if temps else None,
                guest_first_eps=eps.get(1), guest_steady_eps=median(tail) if tail else None)


def save(parent, name, source, result, samples, started):
    if not re.fullmatch(r"capacity\.[a-zA-Z0-9_]{8}", name) or result["report"]["source"] != source:
        raise ValueError("容量记录名或首晚来源不符")
    dest = parent / name
    parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise FileExistsError(f"拒绝覆盖 {dest}")
    with tempfile.TemporaryDirectory(dir=parent) as tmp:
        stage = Path(tmp) / name
        stage.mkdir()
        (stage / "capacity.json").write_text(json.dumps(result["report"], indent=2))
        (stage / "back.log").write_text(result["log"])
        host = dict(started_utc=started, tuned_profile=read(Path("/etc/tuned/active_profile")),
                    machine=host_identity(), per_cpu=per_cpu(samples),
                    summary=summarize(samples, result["log"]), samples=samples)
        (stage / "host.json").write_text(json.dumps(host, indent=2))
        stage.rename(dest)
    print("容量记录和宿主采样", dest)
    stats = host["summary"]
    if stats["early_busy_mhz"] and stats["steady_busy_mhz"]:
        print(f'宿主忙核频率中位数  首秒 {stats["early_busy_mhz"]:.0f} MHz  '
              f'第 3 秒后 {stats["steady_busy_mhz"]:.0f} MHz')
    if stats["guest_first_eps"] is not None and stats["guest_steady_eps"] is not None:
        print(f'来宾每秒事件数  首秒 {stats["guest_first_eps"]:.1f}  '
              f'第 3 秒后中位数 {stats["guest_steady_eps"]:.1f}')


def run(command, parent, source):
    """SSH owns its password prompt. Save only the explicit measurement payload."""
    stop, samples = threading.Event(), []

    def collect():
        while not stop.is_set():
            samples.append(sample())
            stop.wait(0.5)

    thread = threading.Thread(target=collect, daemon=True)
    started = result = name = None
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True, errors="replace") as process:
        try:
            for line in process.stdout:
                if line.startswith("WISP_CAPACITY_BEGIN "):
                    name = line.split()[-1]
                    started = datetime.now(timezone.utc).isoformat()
                    thread.start()
                elif line.startswith("WISP_CAPACITY_RESULT "):
                    stop.set()
                    result = json.loads(line.split(" ", 1)[1])
                else:
                    print(line, end="", flush=True)
        finally:
            stop.set()
            if started:
                thread.join()
        code = process.wait()
    if name and result:
        save(parent, name, source, result, samples, started)
    elif name or not code:
        print("缺少完整容量记录，请核对来宾目录", name or source)
        return code or 1
    return code


def monitor(command, output, guest_time=None):
    """Leave the terminal with SSH, saving host measurements even if it is interrupted."""
    stop = threading.Event()
    with output.open("x", encoding="utf-8", buffering=1) as stream:
        paired = dict(host_utc=datetime.now(timezone.utc).isoformat(), guest_utc=guest_time)
        print(json.dumps(dict(machine=host_identity(), clock=paired)), file=stream)
        print(json.dumps(sample()), file=stream)

        def collect():
            while not stop.wait(5):
                print(json.dumps(sample()), file=stream)

        thread = threading.Thread(target=collect, daemon=True)
        thread.start()
        try:
            return subprocess.call(command)
        finally:
            stop.set()
            thread.join()
            print(json.dumps(sample()), file=stream)


def report(path):
    """Recompute a summary from either a short check or a full host log."""
    with path.open() as stream:
        if path.suffix == ".jsonl":
            host = json.loads(stream.readline())
            samples = [json.loads(line) for line in stream]
        else:
            host = json.load(stream)
            samples = host["samples"]
    profiles = {s.get("tuned_profile", host.get("tuned_profile")) for s in samples}
    print("宿主", host.get("machine") or "未知", "两端时钟", host.get("clock") or "未知")
    print("TuneD", sorted(p or "未知" for p in profiles), "样本数", len(samples))
    for name in sorted({k for s in samples for k, v in s.get("power", {}).items() if v["type"] == "Mains"}):
        states = {s.get("power", {}).get(name, {}).get("online") for s in samples}
        print(name, "online", sorted(v or "未知" for v in states))
    print("CPU     来宾占比   来宾计数覆盖率    忙时占比    忙时频率中位数")
    for name, row in per_cpu(samples).items():
        guest = "未知" if row["guest_pct"] is None else f'{row["guest_pct"]:.1f}%'
        mhz = "未知" if row["busy_mhz"] is None else f'{row["busy_mhz"]:.0f} MHz'
        print(f'{name:6}  {guest:>7}      {row["guest_coverage"]:6.2f}%       {row["busy_pct"]:6.1f}%      {mhz}')


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--guest-time")
    cli.add_argument("path", type=Path)
    cli.add_argument("command", nargs=argparse.REMAINDER)
    args = cli.parse_args()
    if args.command:
        raise SystemExit(monitor(args.command, args.path, args.guest_time))
    report(args.path)
