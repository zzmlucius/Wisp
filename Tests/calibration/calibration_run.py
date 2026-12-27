"""Run the two Wisp calibration experiments with one verified development policy."""
import argparse
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

from Agent.Model.features import observation_contract
from Agent.Model.policy import load_frozen
from Agent.Model.predictor import PRESSURE_FORMAT
from Tests.calibration import calibration, sampling_study, transition_resume, transition_study
from Tests.competition.plan import read, save
from Tests.competition.selection import prepare


def selected(study):
    metadata = read(study / "policy/model/model_metadata.json")
    if metadata.get("serialization") != PRESSURE_FORMAT:
        raise ValueError("一键标定需要 local-pressure 的 JSON 快照")
    runtime = load_frozen(study / "policy")
    report = read(study / "report.json")
    if (runtime.policy_id != report["policy_id"] or runtime.predictor.schema["observation"]
            != observation_contract(profile="pressure")):
        raise ValueError("快照与开发对照不匹配")
    if len(report["pairs"]) != 1:
        raise ValueError("没有唯一的双向候选，请按实验说明单独指定负载点和方向")
    pair = report["pairs"][0]
    points = [pair["a"], pair["b"]]
    transition_study.build(other=pair["other"], points=points)
    return dict(policy_id=runtime.policy_id, points=points, other=pair["other"])


def execute(study, output, settings, resume=None, *, authorization=None):
    from Tests.competition import live

    # Check the model, Collector and guest before measuring any transitions.
    runtime = load_frozen(study / "policy")
    if runtime.policy_id != settings["policy_id"]:
        raise ValueError("标定快照已经变化")
    live.agent.check_environment(runtime.predictor, live.machine_info()["available_cpus"], automatic=True)
    live.agent.collector_options(live.collector.SOURCE / "bench/build", [runtime.predictor])
    if authorization is None:
        output.mkdir(parents=True)
    cost, sampling = output / "transitions", output / "sampling"
    common = ["run", "--profile", "full", "--points", *settings["points"]]
    # The scheduler study obtains interactive sudo at launch. Sampling only
    # observes default and can finish without a late authentication prompt.
    tasks = [
        ("transitions", partial(transition_study.main, resume=resume, authorization=authorization),
         common + ["--other", settings["other"], "--allow-switch", "--output", str(cost)]),
        ("sampling", partial(sampling_study.main, retry=authorization is not None),
         common + ["--model", str(study / "policy"), "--output", str(sampling)]),
        ("calibration", calibration.main, ["--sampling", str(sampling), "--transitions", str(cost),
                                           "--expected-policy-id", settings["policy_id"],
                                           "--output", str(output / "calibration")]),
    ]
    state = dict(**settings, started_utc=datetime.now(timezone.utc).isoformat(), finished=[], status="running")
    if resume:
        state.update(resumed_from=resume.folder.parent.name, reused_trials=len(resume.records))
    try:
        for name, run, args in tasks:
            state["current"] = name
            save(output / "status.json", state)
            if authorization is not None:
                authorization.check()
            print("运行", name, flush=True)
            if run(args):
                state["status"] = "quality_stop"
                return 1
            state["finished"].append(name)
        state.update(prepare(runtime, output, settings["points"]))
        print("闭环候选快照", state["candidate_policy_id"], flush=True)
        state["status"] = "completed"
        return 0
    except BaseException as exc:
        state.update(status="interrupted" if isinstance(exc, KeyboardInterrupt) else "failed",
                     error=f"{type(exc).__name__} {exc}")
        raise
    finally:
        state["finished_utc"] = datetime.now(timezone.utc).isoformat()
        save(output / "status.json", state)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--study", type=Path, required=True)
    cli.add_argument("--output", type=Path)
    cli.add_argument("--preview", action="store_true")
    cli.add_argument("--deliver", action="store_true", help="标定通过后执行三轮闭环并保存交付证据")
    cli.add_argument("--resume", type=Path, help="复用未完成标定归档中的同起点切换对照")
    cli.add_argument("--allow-switch", action="store_true")
    args = cli.parse_args(argv)
    if not args.preview and not (args.output and args.allow_switch):
        cli.error("来宾实测需要新目录 --output 和 --allow-switch")
    try:
        settings = selected(args.study)
        print("开发快照", settings["policy_id"])
        resume = None
        if args.resume:
            config = Path("docs/openeuler-sp3-wisp618/mixtest.vm.json" if args.preview else
                          "Tests/Bench/Mixbench/mixtest.vm.json")
            resume = transition_resume.load(args.resume, settings, config)
            print(f"从 {args.resume.name} 复用 {len(resume.records)} 场，原归档保持不变。")
        if args.preview:
            points = ["--points", *settings["points"]]
            transition_study.main(["plan", "--other", settings["other"], *points], resume=resume)
            sampling_study.main(["plan", *points])
            minutes = 92 - (len(resume.records) if resume else 0) * (transition_study.RUNTIME_S + 30) / 60
            if args.deliver:
                from Tests.delivery import preview
                minutes += preview(settings["points"])
            print(f"预计 {minutes:g} 分钟，另计初始化、切换、恢复和补测。预览没有启动负载。")
            return 0
        if args.deliver:
            from Tests.delivery import run
            return run(args.output, partial(execute, args.study, args.output, settings, resume))
        return execute(args.study, args.output, settings, resume)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        cli.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
