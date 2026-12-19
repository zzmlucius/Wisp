"""Read-only Fedora telemetry while the guest runs its 30-second CPU check."""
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
    data = dict(monotonic_ns=time.monotonic_ns(), cpus={}, power={}, package_temp_mc=None)
    for line in (read(proc / "stat") or "").splitlines():
        if not re.match(r"cpu\d+\s", line):
            continue
        cpu, *fields = line.split()
        if len(fields) < 5 or not all(v.isdigit() for v in fields[:8]):
            continue
        ticks = list(map(int, fields[:8]))
        freq = sysfs / "devices/system/cpu" / cpu / "cpufreq"
        data["cpus"][cpu] = dict(total=sum(ticks), busy=sum(ticks) - ticks[3] - ticks[4],
                                 khz=read(freq / "scaling_cur_freq", int),
                                 max_khz=read(freq / "scaling_max_freq", int),
                                 epp=read(freq / "energy_performance_preference"))
    for supply in (sysfs / "class/power_supply").glob("*"):
        data["power"][supply.name] = {k: read(supply / k) for k in
                                      ("type", "online", "status", "capacity", "current_now", "voltage_now")}
    for zone in (sysfs / "class/thermal").glob("thermal_zone*"):
        if read(zone / "type") == "x86_pkg_temp":
            data["package_temp_mc"] = read(zone / "temp", int)
    return data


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
