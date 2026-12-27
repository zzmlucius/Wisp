"""Read-only Fedora telemetry during training acquisition or final evaluation."""
# Host telemetry provides context for guest measurements and never changes the host power policy.
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from statistics import median
import subprocess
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
