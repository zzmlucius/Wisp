"""Short functional test, exclusively in a disposable Wisp initramfs.

Changes the test guest's scheduler. Requires its own boot flag, the expected
guest layout, a trusted exported forest.json and a fresh /tmp. No sudo.
"""
import csv
import json
import os
from pathlib import Path
import subprocess
import time

from Agent.Switcher.switcher import Switcher
from Agent.Model.features import Sample, read_json
from Agent.Model.pairwise.rules import recommendation
from Tests.Bench.Compile.compilebench_runner.control import BatchScheduler
from Tests.Bench.Compile.compilebench_runner.interrupts import Interrupts
from .portable import Portable


ROOT = Path("/opt/Wisp")
OUT = Path("/tmp/stream")
BUILD = ROOT / "Agent/Collector/bench/build"
SCRIPT = ("scx_bpfland", "scx_rusty", "default")


def check_guest():
    if not (os.geteuid() == 0 and "wisp.stream_test=1" in Path("/proc/cmdline").read_text().split()
            and "rdinit=/init" in Path("/proc/cmdline").read_text().split()
            and os.uname().release == "6.18.66-wisp618"
            and Path("/sys/devices/system/cpu/online").read_text().strip() == "0-3"
            and 'VERSION="24.03 (LTS-SP3)"' in Path("/etc/os-release").read_text().splitlines()
            and Path.cwd() == ROOT):
        raise SystemExit("Only for the disposable openEuler Wisp stream test guest")


def complete_lines(path):
    if not path.exists():
        return []
    # The collector flushes the CSV before its matching status record.
    text = path.read_text()
    return text[:text.rfind("\n") + 1].splitlines()


def observe(proc, sw, model, cycle, count):
    previous, smooth, streak, last_end = None, {}, 0, 0
    seen = scored = changed = 0
    while True:
        done = proc.poll() is not None
        status = complete_lines(OUT / "workload-status.jsonl")
        if len(status) <= seen:
            if done:
                break
            time.sleep(0.10)
            continue
        meta = read_json(OUT / "workload-meta.json")
        if meta["probes"]["scheduler"] != "attached":
            raise RuntimeError("Missing scheduler probe")
        names = [x["name"] for x in meta["columns"]]
        rows = list(csv.DictReader(complete_lines(OUT / "workload.csv")))[:len(status)]
        if len(rows) != len(status):
            raise RuntimeError("CSV and status out of sync")
        if len(rows) != seen + 1:
            print("WISP-BACKLOG", seen, len(rows), "reset votes")
            previous, smooth, streak = None, {}, 0
        for r, line in zip(rows[seen:], status[seen:], strict=True):
            s = json.loads(line)
            t = int(r["timestamp_monotonic_ns"])
            if t != s["timestamp_monotonic_ns"]:
                raise RuntimeError("Timestamp mismatch")
            if t > sw.confirmed_ns:
                sw.samples.append(Sample(t, float(r["dt_s"]),
                                         {k: float(r[k]) if r[k] else None for k in names},
                                         dict(zip(names, s["indicators"], strict=True))))
        seen = len(rows)
        if len(sw.samples) < 5:
            continue
        pred = model.predict_policy(sw.policy, list(sw.samples)[-5:], bounds=(sw.confirmed_ns, time.monotonic_ns()))
        end = pred.get("window_end_ns", 0)
        if end <= last_end or time.monotonic_ns() - end > 1_500_000_000:
            previous, smooth, streak = None, {}, 0
            continue
        scored += 1
        last_end = end
        smooth = {p: 0.4 * x + 0.6 * smooth.get(p, x)
                  for p, x in pred["scores"].items() if x is not None}
        pick = recommendation(sw.policy, smooth)[0]
        streak = streak + 1 if pick == previous else 1
        previous = pick
        hold = changed and end - sw.confirmed_ns < 30_000_000_000
        print("WISP-TICK", seen, sw.policy, pred["predicted_policy"], pick, streak, "dwell" if hold else "open")
        if cycle:
            # Test the data path across switches independently of model output.
            if changed == len(SCRIPT) or end - sw.confirmed_ns < 9_000_000_000:
                continue
            pick = SCRIPT[changed]
            print("WISP-SCRIPTED", pick)
        elif pick == sw.policy or streak < 2 or hold:
            continue
        result = sw.apply({**pred, "predicted_policy": pick})
        print("WISP-APPLIED", result, sw.state)
        if result != "switched":
            raise RuntimeError("Transition failed")
        changed += 1
        previous, smooth, streak = None, {}, 0
    times = [int(r["timestamp_monotonic_ns"]) for r in rows] if seen else []
    if proc.returncode or seen != count or not scored or any(b <= a for a, b in zip(times, times[1:])):
        raise RuntimeError("Failed collection or inference")
    if cycle and (changed != len(SCRIPT) or sw.policy != "default" or last_end <= sw.confirmed_ns):
        raise RuntimeError("Incomplete test cycle")
    print("WISP-STREAM", seen, "scores", scored, "changes", changed,
          "max_gap_s", round(max(b - a for a, b in zip(times, times[1:])) / 1e9, 3))


def main():
    check_guest()
    cycle = "wisp.stream_cycle=1" in Path("/proc/cmdline").read_text().split()
    count = 90 if cycle else 70
    OUT.mkdir()
    specs = read_json(ROOT / "docs/openeuler-sp3-wisp618/mixtest.vm.json")["schedulers"]
    model = Portable(read_json(ROOT / "forest.json"))
    c = BatchScheduler(specs, OUT, Interrupts(), prefix=[], inhibit=False, settle=5, timeout=120)
    children = []
    try:
        c.open()
        sw = Switcher(c, OUT / "scx.log")
        for cmd in (["sysbench", "cpu", "--threads=1", "--cpu-max-prime=20000", "--time=180", "run"],
                    ["schbench", "-m", "1", "-t", "2", "-r", "180", "-F", "256", "-n", "5",
                     "-s", "100", "-w", "0", "-z", "0", "-i", "181", "-R", "30"]):
            children.append(subprocess.Popen(cmd, stdout=subprocess.DEVNULL))
        proc = subprocess.Popen([BUILD / "libbpf/wisp-collector", "--output", OUT, "--cpus", "0,1,2,3",
                                 "--bpf-object", BUILD / "scheduler.bpf.o", "--samples", str(count), "--interval", "1"])
        children.append(proc)
        observe(proc, sw, model, cycle, count)
        if any(p.poll() is not None for p in children[:2]):
            raise RuntimeError("Workload exited early")
        c.verify(sw.state)
    finally:
        try:
            for p in children:
                if p.poll() is None:
                    p.terminate()
                p.wait(timeout=10)
        finally:
            c.close()
            print("WISP-FINAL", c.initial())
    print("WISP-STREAM-OK")


if __name__ == "__main__":
    main()
