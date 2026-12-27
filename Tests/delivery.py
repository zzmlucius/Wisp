"""One guest session for calibration and three live rounds, then a verified Fedora export."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import tarfile
import tempfile

from .competition import plan, report, selection
from .competition.__main__ import main as compete, report_status
from .competition.plan import identity, read, save


ROUNDS = 3


def preview(points):
    schedule = plan.build("showcase", ROUNDS, 618, points)
    runs = list(plan.trials(schedule))
    minutes = sum(len(block["rates"]) + .5 for block, _ in runs)
    print(f"标定通过后冻结间隔和源策略，自动运行 {ROUNDS} 轮五方闭环，{len(runs)} 场，约 {minutes:g} 分钟。")
    print("完成后取回并复核，生成 HTML、CSV、策略快照和交付摘要。")
    return minutes


def run(root, calibrate):
    from .competition import live

    if os.getuid() == 0:
        raise ValueError("实测需要来宾普通用户")
    root.mkdir(parents=True)
    state = dict(status="running", current="calibration", rounds=ROUNDS,
                 started_utc=datetime.now(timezone.utc).isoformat())
    save(root / "delivery.json", state)
    try:
        # Keep a single refresh thread alive through the observation-only interval study.
        with (root / "authorization.log").open("x") as log, live.queue.Authorization(log) as auth:
            print("启动认证完成，可以离开。请保持终端、虚拟机和网络连接，后续不会再提示输入密码。", flush=True)
            if calibrate(authorization=auth):
                state["status"] = "quality_stop"
                return 1
            binding = selection.selected(root)
            state.update(current="showcase", calibration=binding)
            save(root / "delivery.json", state)
            auth.check()
            print("标定通过，自动进入三轮实测，采集间隔", binding["sample_interval_ms"], "ms", flush=True)
            rc = compete(["run", "--profile", "showcase", "--rounds", str(ROUNDS),
                          "--calibrated", str(root), "--output", str(root / "showcase"),
                          "--allow-switch"], authorization=auth)
            live.default_state(live.Scheduler())
            state.update(status="quality_stop" if rc else "completed", restored=True)
            return rc
    except BaseException as exc:
        state.update(status="interrupted" if isinstance(exc, KeyboardInterrupt) else "failed",
                     error=f"{type(exc).__name__} {exc}")
        raise
    finally:
        state["finished_utc"] = datetime.now(timezone.utc).isoformat()
        save(root / "delivery.json", state)


def verified(root):
    """Rebuild the scores from the fetched trials. Never promote partial or demo results."""
    from Tests.calibration import calibration, sampling_report, transition_report

    state = read(root / "delivery.json")
    if state["current"] != "showcase":
        raise ValueError("标定未通过，保留分项报告，未启动闭环")
    folder = root / "showcase"
    binding = selection.selected(root)
    schedule = read(folder / "plan.json")
    if (schedule["source"] != "live" or schedule["profile"] != "showcase"
            or schedule["rounds"] != ROUNDS or schedule["kernel"] != "6.18.66-wisp618"
            or schedule["cpus"] != list(range(14)) or schedule["calibration"] != binding
            or schedule["mapping"] != read(root / "policy/policy.json")["mapping"]
            or state["calibration"] != binding):
        raise ValueError("实测环境、轮数或策略与标定快照不符")
    result = report.generate(folder)
    status = read(folder / "status.json")
    if (state["status"] != "completed" or not state.get("restored")
            or status["status"] != "completed" or status["plan_id"] != result["plan_id"]
            or status["policy_id"] != binding["policy_id"] or report_status(result)):
        raise ValueError(f'实测未完整通过，五方可比 {result["common"]}/{result["planned"]}，'
                         '保留诊断报告，不发布完整成绩')
    sampling, transitions = root / "sampling", root / "transitions"
    if transition_report.generate(transitions) or sampling_report.generate(sampling):
        raise ValueError("标定原始记录未通过复核")
    combined = calibration.combine(sampling, [transitions], expected_policy_id=binding["source_policy_id"])
    if identity(combined) != binding["id"] or read(folder / "config.json") != read(sampling / "config.json"):
        raise ValueError("复核的标定结果或负载配置与实测不符")
    return result


def export(root):
    result = verified(root)
    data = result["common_default"]
    n = result["common"]
    excluded = {str(f.parent.relative_to(root)): read(f)["reason"]
                for stage in ("transitions", "sampling")
                for f in sorted((root / stage / "excluded").glob("block-*/*/reason.json"))}
    save(root / "excluded.json", excluded)
    resumed = read(root / "status.json").get("reused_trials", 0)
    lines = ["# Wisp 闭环实测", "", "openEuler 24.03 LTS-SP3，6.18.66-wisp618，14 vCPU。",
             f'冻结策略 `{result["policy_id"]}`，采集间隔 {result["sample_interval_ms"]} ms。',
             "标定仅更新采集间隔。双向切换成本见 transitions/report.md，未自动改写映射。",
             f'三轮共 {n} 个可比阶段。Agent 达标 {data["auto_pass"]}/{n}，'
             f'default 达标 {data["fixed_pass"]}/{n}，差值 {data["delta_pp"]:+.2f} 个百分点。',
             "五方共同有效阶段中达标数最高的固定策略为 " + "、".join(result["best_fixed"]) + "。",
             f'共 {result["decisions"]} 次有效决策，{result["switches"]} 次切换。',
             f'复用 {resumed} 场切换对照，补测 {len(excluded)} 场标定。'
             '补测原因见 excluded.json，跨时段的目标稳态损失估计可能受环境差异影响。',
             "负载点来自开发集，结果用于验证稳态保持和负载变化时的实际表现，不能当作盲测成绩。", "",
             "打开 [场景对照](showcase/report.html) 查看四个场景，"
             "在 [详细报告](showcase/report.md) 和 [逐段数据](showcase/phases.csv) 核对表现。",
             "解压到 Wisp 仓库根目录后，运行以下命令复核闭环报告与策略。", "",
             "```bash", "python3 -S -m Tests.competition report Wisp/showcase",
             "python3 -S -m Agent.Model.policy verify Wisp/policy", "```", "",
             f"完整标定原始证据保存在实验主机的 `TestData/overnight/{root.name}`。", ""]
    (root / "README.md").write_text("\n".join(lines), encoding="utf-8")
    files = ["README.md", "delivery.json", "status.json", "excluded.json", "calibration/mapping.json",
             "policy/policy.json", "policy/model/model_metadata.json", "policy/model/feature_schema.json",
             "policy/model/model.json", "showcase/report.html", "showcase/phases.csv", "showcase/status.json"]
    for stage in ("sampling", "transitions", "calibration", "showcase"):
        files.extend(f"{stage}/{name}" for name in ("report.json", "report.md"))
        if stage != "calibration":
            files.extend(f"{stage}/{name}" for name in ("plan.json", "config.json"))
    for block, mode in plan.trials(read(root / "showcase/plan.json")):
        folder = plan.directory(Path("showcase"), block, mode)
        files.append(folder / "result.json")
        if mode == "auto":
            files.extend(folder / name for name in ("decisions.jsonl", "trajectory.json", "workload-meta.json"))
            files.extend(folder / f"phase-{i:02}/execution.json" for i in range(1, len(block["rates"]) + 1))
    archive = root / "Wisp-results.tar.gz"
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        target = Path(tmp) / archive.name
        with tarfile.open(target, "w:gz") as bundle:
            for name in files:
                path = root / name
                if not path.is_file() or path.resolve() != root.resolve() / name:
                    raise ValueError(f"交付文件缺失或含符号链接，{name}")
                bundle.add(path, arcname=f"Wisp/{name}", recursive=False)
        target.replace(archive)
    (root / "SHA256SUMS").write_text(f"{sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n")
    print("\n".join(lines[:10]))
    print("结果包", archive)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    try:
        export(parser.parse_args().archive)
        return 0
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print("交付复核未通过，", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
