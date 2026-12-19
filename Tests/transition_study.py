"""Randomized, continuous-load switch-cost measurements for the Wisp guest."""
import argparse
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import os
from pathlib import Path
import random
import time
from types import SimpleNamespace

from .competition.plan import FIXED, directory, identity, read, save
from . import transition_probe


PREFIX_S = 30
HORIZONS = (5, 15, 30, 60)
RUNTIME_S = PREFIX_S + max(HORIZONS) + 5
NS = 10**9
ARMS = ("aa", "ab", "bb", "ba")


def build(profile="full", seed=618, other="scx_lavd"):
    if profile not in ("smoke", "full") or other not in FIXED[1:]:
        raise ValueError("Invalid transition plan")
    rng = random.Random(seed)
    blocks = []
    for repeat in range(1, 2 if profile == "smoke" else 4):
        rates = [300] if profile == "smoke" else [300, 1400]
        rng.shuffle(rates)
        for rate in rates:
            order = list(ARMS)
            rng.shuffle(order)
            blocks.append(dict(id=len(blocks)+1, repeat=repeat, rate=rate, order=order))
    return dict(study="transition-v1", profile=profile, seed=seed, other=other,
                prefix_s=PREFIX_S, runtime_s=RUNTIME_S, horizons=list(HORIZONS), blocks=blocks)


def policies(plan, arm):
    names = {"a": "default", "b": plan["other"]}
    return names[arm[0]], names[arm[1]]


def transition(owner, source, target, folder):
    """Keep A→A and B→B continuously running. Never reload the held scheduler."""
    controller = owner.controller
    controller.verify(owner.state)
    begin = time.monotonic_ns()
    if source != target:
        if controller.active:
            error = controller.stop()
            if error:
                raise RuntimeError(error)
        owner.state = controller.select(target, folder / "switch.log")
    controller.verify(owner.state)
    return dict(begin_ns=begin, confirmed_ns=time.monotonic_ns(), after=owner.state)


def measure(folder, source, target, cfg, interrupts, record):
    from .competition import live

    with ExitStack() as stack:
        controller = live.BatchScheduler(live.scheduler_specs(cfg), folder, interrupts, inhibit=False,
                                         timeout=cfg["scheduler_timeout_s"], settle=cfg["scheduler_settle_s"])
        stack.callback(controller.close)
        controller.open()
        state = (controller.select(source, folder / "initial.log") if source != "default"
                 else live.default_state(controller))
        record["before"] = state
        owner = SimpleNamespace(controller=controller, state=state)
        sequence = live.phases(folder, [cfg], owner, interrupts, record["phases"],
                               front_environment={"WISP_REQUEST_TRACE": str(folder / "requests.csv")})
        deadline = None
        with closing(sequence):
            for _ in sequence:
                if deadline is None:
                    launch = read(folder / "phase-01/execution.json")
                    deadline = max(c["exec_monotonic_ns"] for c in launch["children"].values()) + PREFIX_S * NS
                if "action" not in record and time.monotonic_ns() >= deadline:
                    record["action"] = transition(owner, source, target, folder)
                    save(folder / "action.json", record["action"])
                else:
                    time.sleep(.01)
        if "action" not in record or len(record["phases"]) != 1 or record["phases"][0]["error"]:
            raise RuntimeError(f"负载或定时动作不完整，见 {folder}")
        controller.verify(owner.state)
        error = controller.stop()
        if error:
            raise RuntimeError(error)


def trial(plan, block, arm, root, cfg, interrupts):
    from .competition import live
    from .transition_report import audit, evidence_hashes

    folder = directory(root, block, arm)
    folder.mkdir(parents=True)
    source, target = policies(plan, arm)
    record = dict(plan_id=identity(plan), block=block["id"], arm=arm, status="failed", phases=[])
    try:
        record["initial"] = live.default_state(live.Scheduler())
        try:
            measure(folder, source, target, cfg, interrupts, record)
        finally:
            record["final"] = live.default_state(live.Scheduler())
        # Stop on the first invalid trace instead of repeating an unusable protocol.
        record["evidence_sha256"] = evidence_hashes(folder)
        audit(folder, plan, block, arm, record)
        record["status"] = "completed"
    except BaseException as exc:
        record["error"] = str(exc) or type(exc).__name__
        raise
    finally:
        save(folder / "result.json", record)


def run(plan, root, args):
    from .competition import live

    if os.getuid() == 0 or not args.allow_switch:
        raise ValueError("实测需要普通用户和显式 --allow-switch")
    machine = live.machine_info()
    if (machine["uname"][2] != "6.18.66-wisp618" or
            "openEuler 24.03 (LTS-SP3)" not in (machine["os_release"] or "")):
        raise RuntimeError("实测需要 openEuler 24.03 LTS-SP3 和 Wisp 内核")
    live.default_state(live.Scheduler())
    configs = {rate: live.configuration.load_config(args.config, rps=rate, output=root)
               for rate in sorted({b["rate"] for b in plan["blocks"]})}
    cfg = next(iter(configs.values()))
    if cfg["cpus"] != machine["available_cpus"] or cfg["timeout_s"] <= RUNTIME_S:
        raise ValueError("需要使用全部可用 CPU 且超时时间大于连续运行时间")
    specs = live.scheduler_specs(cfg)
    source = args.source.resolve()
    root.mkdir(parents=True)
    binary, probe = transition_probe.build(source, root)
    for config in configs.values():
        config["runtime_s"] = config["_front"]["workload"]["runtime_s"] = RUNTIME_S
        config["_front"]["program"] = str(binary)
    paths = [source, transition_probe.HEADER, binary, args.config, cfg["front"]["program"],
             cfg["front"]["provenance"], cfg["back"]["program"], *(v["command"][0] for v in specs.values())]
    frozen = {str(Path(p).resolve()): live.digest(p) for p in paths}
    plan.update(started_utc=datetime.now(timezone.utc).isoformat(), kernel=machine["uname"][2],
                cpus=cfg["cpus"], probe=probe, sha256=frozen, ops=specs[plan["other"]]["ops"],
                cooldown_s=cfg["cooldown_s"], rps_tolerance=cfg["rps_tolerance"],
                latency_limit_us=cfg["latency_limit_us"], back_threads=cfg["back"]["threads"])
    save(root / "plan.json", plan)
    save(root / "machine.json", machine)
    save(root / "config.json", read(args.config))
    interrupts = live.Interrupts()
    with ExitStack() as stack:
        stack.callback(os.close, live.acquire_lock())
        interrupts.install()
        stack.callback(interrupts.restore)
        guard = stack.enter_context(live.queue.DesktopGuard("Wisp transitions", headless=True))
        stack.callback(live.restore_noninteractive, os.environ.get("WISP_SUDO_NONINTERACTIVE"))
        os.environ["WISP_SUDO_NONINTERACTIVE"] = "1"
        log = stack.enter_context((root / "authorization.log").open("x"))
        auth = stack.enter_context(live.queue.Authorization(log))
        for block in plan["blocks"]:
            for arm in block["order"]:
                print(f'第 {block["id"]} 组，RPS {block["rate"]}，{" → ".join(policies(plan, arm))}', flush=True)
                time.sleep(cfg["cooldown_s"])
                interrupts.check()
                guard.check()
                auth.check()
                if any(live.digest(p) != value for p, value in frozen.items()):
                    raise RuntimeError("实验程序或配置在运行期间发生变化")
                issue = live.power_error(machine["power"], live.power_state(), "切换代价对照")
                if issue:
                    raise RuntimeError(issue)
                trial(plan, block, arm, root, configs[block["rate"]], interrupts)


def main(argv=None):
    from .transition_report import generate
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="action", required=True)
    for action in ("plan", "run"):
        cmd = cmds.add_parser(action)
        cmd.add_argument("--seed", type=int, default=618)
        cmd.add_argument("--profile", choices=["smoke", "full"], default="full")
        cmd.add_argument("--other", choices=FIXED[1:], default="scx_lavd")
        if action == "run":
            cmd.add_argument("--allow-switch", action="store_true", required=True)
            cmd.add_argument("--output", type=Path, required=True)
            cmd.add_argument("--config", type=Path, default=Path("Bench/Mixbench/mixtest.vm.json"))
            cmd.add_argument("--source", type=Path, default=Path(
                "Bench/Schbench/bench/src/schbench-24e32b8ef67cbafb0761aed68747d90a291767ae/schbench.c"))
    cmds.add_parser("report").add_argument("directory", type=Path)
    args = parser.parse_args(argv)
    if args.action == "report":
        return generate(args.directory)
    plan = build(args.profile, args.seed, args.other)
    if args.action == "plan":
        for b in plan["blocks"]:
            print(f'第 {b["id"]} 组，RPS {b["rate"]}，' + "，".join(
                " → ".join(policies(plan, arm)) for arm in b["order"]))
        count = len(plan["blocks"]) * len(ARMS)
        print(f"共 {count} 场，按每场冷却 30 秒估算 {count*(30+RUNTIME_S)/60:.1f} 分钟，另计加载和恢复")
        return 0
    root = args.output.resolve()
    if root.exists():
        parser.error(f"拒绝覆盖 {root}")
    try:
        run(plan, root, args)
    except (Exception, KeyboardInterrupt):
        if (root / "plan.json").is_file():
            generate(root)
        raise
    return generate(root)


if __name__ == "__main__":
    raise SystemExit(main())
