"""Compare raw intervals on a continuous, read-only Wisp Agent trajectory."""
import argparse
from contextlib import ExitStack, closing
from dataclasses import asdict
from datetime import datetime, timezone
import os
from pathlib import Path
import random
import time
from types import SimpleNamespace

from Agent.Model.sampling import INTERVALS_MS
from Tests.calibration.calibration_window import WindowError, preserve
from Tests.competition.plan import PROFILES, directory, identity, phase_settings, read, save, scenario_track, trials


def build(profile, seed, points=None):
    rng = random.Random(seed)
    paths = ([scenario_track(points, key) for key in ("ABA", "BAB")] if points is not None
             else [dict(rates=list(rates)) for rates in PROFILES["full"]])
    rng.shuffle(paths)
    if profile == "smoke":
        paths = [scenario_track(points, "AB") if points else dict(rates=[300, 1400])]
    blocks = []
    order = list(INTERVALS_MS)
    rng.shuffle(order)
    for i, path in enumerate(paths):
        # Rotate the middle slot as well as reversing the order on repetition.
        blocks.append(dict(repeat=1, **path, order=order[i:] + order[:i]))
    if profile == "full":
        # Reverse both trajectory and interval order to balance early/late positions.
        blocks += [dict(b, repeat=2, order=b["order"][::-1]) for b in reversed(blocks)]
    for i, block in enumerate(blocks, 1):
        block["id"] = i
    result = dict(study="sampling-v1", mode="observe", profile=profile, seed=seed, blocks=blocks,
                  window_s=5, decision_ms=1000, runtime_s=60)
    if points is not None:
        result["points"] = list(points)
    return result


def child_cpu():
    import resource
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def observe(folder, configs, model, options, observer, interrupts, interval, phases):
    """Run one monitor across all phases. Do not send phase IDs or RPS to the Agent."""
    from Tests.competition.live import agent, collector

    orchestration = 0.
    before_reap = None

    def advance():
        nonlocal orchestration, before_reap
        begin = time.process_time()
        running = next(phases, False)
        if not running:
            # All worker processes have been waited for. Only the unprivileged
            # Collector is left to reap in monitor's finally block.
            before_reap = child_cpu()
        orchestration += time.process_time() - begin
        return running

    cfg = dict(cpus=configs[0]["cpus"], sample_interval_s=interval / 1000, collector=options)
    wall, cpu = time.monotonic(), time.process_time()
    agent.monitor(SimpleNamespace(seconds=0, mode="observe"), model, folder, observer,
                  collector, interrupts, cfg, keep_running=advance)
    if before_reap is None:
        raise RuntimeError("Agent 在负载结束前退出")
    return dict(wall_s=time.monotonic() - wall, agent_cpu_s=time.process_time() - cpu - orchestration,
                collector_cpu_s=child_cpu() - before_reap, coordinator_cpu_s=orchestration)


def trial(root, plan, block, interval, configs, model, options, mapping, interrupts):
    from Agent.Switcher.online import fixed_observer
    from Tests.competition.live import Scheduler, default_state, phases

    folder = directory(root, block, str(interval))
    folder.mkdir(parents=True)
    record = dict(plan_id=identity(plan), block=block["id"], interval_ms=interval, phases=[], status="failed")
    reader = Scheduler()
    try:
        record["initial"] = default_state(reader)
        observer = fixed_observer(reader, "default", record["initial"], mapping)
        try:
            with closing(phases(folder, configs, observer, interrupts, record["phases"])) as stream:
                record.update(observe(folder, configs, model, options, observer, interrupts, interval, stream))
        finally:
            record["final"] = reader.snapshot()
        reader.verify(record["initial"])
        if record["initial"] != record["final"] or len(record["phases"]) != len(configs):
            raise RuntimeError("观察期间内核状态变化或轨迹不完整")
        record["status"] = "completed"
    except BaseException as exc:
        record["error"] = str(exc) or type(exc).__name__
        raise
    finally:
        save(folder / "result.json", record)


def check_trajectory(folder, plan, block, ms):
    from Tests.calibration.sampling_report import analyze

    record = read(folder / "result.json")
    result = analyze(folder, record, block, ms, plan=plan)
    if not all(p["valid"] for p in result["phases"]):
        raise WindowError("某段没有完整的有效采样窗")


def run(plan, root, args):
    from Agent.Model.features import observation_contract
    from Agent.Model.policy import load_runtime
    from Tests.competition import live

    machine = live.machine_info()
    if (os.getuid() == 0 or machine["uname"][2] != "6.18.66-wisp618"
            or "openEuler 24.03 (LTS-SP3)" not in (machine["os_release"] or "")):
        raise RuntimeError("请在 openEuler 24.03 LTS-SP3 的 Wisp 内核中用已委派的普通用户运行")
    live.default_state(live.Scheduler())
    settings = {s for b in plan["blocks"] for s in phase_settings(b)}
    configs = {key: live.workload_config(args.config, root, key) for key in sorted(settings)}
    cfg = next(iter(configs.values()))
    if cfg["cpus"] != machine["available_cpus"] or cfg["runtime_s"] != plan["runtime_s"]:
        raise ValueError("VM 配置需使用全部可用 CPU，每段运行 60 秒")
    baseline = load_runtime(args.model, args.mapping)
    model = baseline.predictor
    # This experiment changes the collection clock, so its decisions must not
    # be attributed to an unchanged deployment snapshot.
    if baseline.policy_id:
        model.policy_id = None
    if (live.agent.observation_schema(model) != observation_contract(profile="pressure")
            or not getattr(model, "environment", None)):
        raise ValueError("需要带训练环境信息的全机压力模型")
    live.agent.check_environment(model, cfg["cpus"], automatic=True)
    for ms in INTERVALS_MS:
        live.agent.check_model(model, ms)
    options = live.agent.collector_options(live.collector.SOURCE / "bench/build", [model])
    mapping = baseline.mapping
    paths = baseline.files
    paths += [args.config, cfg["front"]["program"], cfg["front"]["provenance"],
              cfg["back"]["program"], options["binary"]]
    if args.mapping:
        paths.append(args.mapping)
    frozen = {str(Path(p).resolve()): live.digest(p) for p in paths}
    plan.update(started_utc=datetime.now(timezone.utc).isoformat(), kernel=machine["uname"][2],
                cpus=cfg["cpus"], model=model.model_name, mapping=asdict(mapping), source_policy_id=baseline.policy_id,
                cooldown_s=cfg["cooldown_s"], sha256=frozen)
    root.mkdir(parents=True)
    save(root / "plan.json", plan)
    save(root / "machine.json", machine)
    save(root / "config.json", read(args.config))
    interrupts = live.Interrupts()
    with ExitStack() as stack:
        stack.callback(os.close, live.acquire_lock())
        interrupts.install()
        stack.callback(interrupts.restore)
        guard = stack.enter_context(live.queue.DesktopGuard("Wisp sampling", headless=True))
        for block, ms in trials(plan):
            for attempt in range(2):
                print(f'第 {block["id"]}/{len(plan["blocks"])} 组，{ms} ms，RPS {block["rates"]}', flush=True)
                time.sleep(cfg["cooldown_s"])
                interrupts.check()
                guard.check()
                if any(live.digest(p) != value for p, value in frozen.items()):
                    raise RuntimeError("采集器、负载、参数或模型发生变化")
                issue = live.power_error(machine["power"], live.power_state(), "采集间隔实验")
                if issue:
                    raise RuntimeError(issue)
                trial(root, plan, block, ms, [configs[key] for key in phase_settings(block)],
                      model, options, mapping, interrupts)
                if not args.retry or attempt:
                    break
                folder = directory(root, block, str(ms))
                try:
                    check_trajectory(folder, plan, block, ms)
                    break
                except WindowError as exc:
                    preserve(root, folder, exc)


def main(argv=None, *, retry=False):
    from Tests.calibration.sampling_report import generate
    parser = argparse.ArgumentParser(description="Wisp 全机压力模型采样间隔对照，仅观察默认调度器")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("plan", "run"):
        cmd = commands.add_parser(action)
        cmd.add_argument("--profile", choices=["full", "smoke"], default="full")
        cmd.add_argument("--seed", type=int, default=618)
        cmd.add_argument("--points", nargs=2, metavar=("A", "B"), help="前台/后台/RPS 两个负载点")
        if action == "run":
            cmd.add_argument("--config", type=Path, default=Path("Tests/Bench/Mixbench/mixtest.vm.json"))
            cmd.add_argument("--model", type=Path, required=True, help="可信全机压力模型目录")
            cmd.add_argument("--mapping", type=Path)
            cmd.add_argument("--output", type=Path, required=True)
    commands.add_parser("report").add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    args.retry = retry
    if args.action == "report":
        return generate(args.directory)
    try:
        plan = build(args.profile, args.seed, args.points)
    except ValueError as exc:
        parser.error(str(exc))
    if args.action == "plan":
        seconds = 0
        if args.points:
            print("A、B 负载点", *args.points)
        for b in plan["blocks"]:
            print(f'第 {b["id"]} 组，{b.get("scenario", "")} RPS {b["rates"]}，采集顺序 {b["order"]} ms')
            seconds += len(b["order"]) * (30 + plan["runtime_s"] * len(b["rates"]))
        print(f"按每条轨迹冷却 30 秒估算共 {seconds / 60:g} 分钟，另计进程启停。")
        return 0
    root = args.output.resolve()
    if root.exists():
        parser.error(f"拒绝覆盖已有目录 {root}")
    try:
        run(plan, root, args)
    except (Exception, KeyboardInterrupt):
        if (root / "plan.json").is_file():
            generate(root)
        raise
    return generate(root)


if __name__ == "__main__":
    raise SystemExit(main())
