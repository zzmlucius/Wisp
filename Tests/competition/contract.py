"""Lock runtime sources, workload order, VM settings and scoring before a live run."""
# Stage source files and workload settings together so the guest executes a traceable protocol.
from hashlib import sha256
from pathlib import Path


CONFIG = Path('docs/openeuler-sp3-wisp618/mixtest.vm.json')
FILES = """
Agent/Collector/Indicator.def Agent/main.py Agent/Model/features.py Agent/Model/predictor.py Agent/Model/policy.py
Agent/Model/sampling.py Agent/Model/scoring.py Agent/Model/data/records.py Agent/Model/data/evidence.py
Agent/Model/pairwise/prepare_pairwise.py Agent/Model/pairwise/rules.py
Agent/Model/outcomes/dual_pressure.py Agent/Model/outcomes/base.py Agent/Model/outcomes/models.py
Agent/Model/outcomes/pressure_tail.py Agent/Model/outcomes/joint.py Agent/Model/outcomes/pass_set.py
Agent/Model/outcomes/dataset.py Agent/Model/outcomes/partitions.py
Agent/Switcher/mapping.py Agent/Switcher/online.py Agent/Switcher/online_demo.py
Agent/Switcher/switcher.py Agent/Switcher/shadow.py Agent/Switcher/observe_replay.py
Tests/staged.py Tests/Finegraintest.py Tests/finegrain_queue.py Tests/calibration/transition_probe.py Tests/calibration/transition_trace.h
Tests/calibration/calibration_window.py Tests/competition/__init__.py
Tests/competition/contract.py Tests/competition/plan.py Tests/competition/live.py
Tests/competition/report.py Tests/competition/response.py Tests/competition/recovery.py
Tests/competition/showcase.py Tests/competition/dashboard.py
Tests/Bench/Mixbench/mixbench_runner/*.py Tests/Bench/Compile/compilebench_runner/*.py
Tests/Bench/Schbench/schbench_runner/*.py
Agent/Collector/Makefile Agent/Collector/Monitor.c Agent/Collector/MonitorLoop.c Agent/Collector/Probe.c
Agent/Collector/snap.c Agent/Collector/collector.c Agent/Collector/monitor.h Agent/Collector/internal.h
Agent/Collector/probe_data.h Tests/competition/fixed_window.py Tests/competition/sysbench_events.c
Agent/Switcher/voting.py Agent/Preload/worker.py Agent/Preload/controller.py Agent/Preload/runtime.py
""".split()
SCORING = dict(runtime_s=60, cooldown_s=30, latency_limit_us=30000, rps_tolerance=.02)


def sources():
    paths = {}
    for pattern in FILES:
        files = sorted(Path('.').glob(pattern))
        if not files:
            raise ValueError(f'缺少运行文件 {pattern}')
        for path in files:
            paths[str(path)] = sha256(path.read_bytes()).hexdigest()
    return paths
