"""Fetch one Wisp capacity validation and replay the development snapshots locally."""
import argparse
from pathlib import Path
import re
import subprocess

from Agent.Model.features import read_json
from Tests import after_night1, host_capacity, staged
from Tests.development import policy_report


ROOT = Path(__file__).resolve().parents[2]
RESULTS = ROOT / "TestData/models"
ARCHIVES = ROOT / "TestData/overnight"
SHADOWS = ("outcome-forest", "pass-set-forest", "joint-lightgbm-3")


def select_blocks(run, *, fetch=False):
    if not re.fullmatch(r"night1\.[a-zA-Z0-9_]{8}", run):
        raise ValueError("请指定 night1.XXXXXXXX 目录名")
    archive = ARCHIVES / run
    if not archive.exists() and fetch:
        if after_night1.main(["fetch", run]):
            raise ValueError("来宾结果取回失败，本次没有执行回放")
    if not (archive / "status.json").is_file():
        raise ValueError(f"{archive} 缺少来宾归档，未取回时可用 --fetch")
    state = read_json(archive / "status.json")
    stage = next((name for name in staged.INDEPENDENT
                  if state.get("plan") == [[name, 1], [name, 2]]), None)
    if stage is None:
        raise ValueError("只接受独立容量验证归档")
    blocks = [f"{stage}-block-{i:02}" for i in (1, 2)]
    finished = state.get("finished", [])
    if finished[:1] == ["check-block-01"]:
        finished = finished[1:]
    if not (state.get("status") == "completed" and finished == blocks or
            state.get("status") == "quality_stop" and finished in (blocks[:1], blocks)):
        raise ValueError("本次验证未完成，或没有完整时段")
    folders = [archive / "queues" / name for name in finished]
    for i, folder in enumerate(folders, 1):
        plan = read_json(folder / "group.json")
        if plan["stage"] != stage or plan["block"] != i:
            raise ValueError(f"时段与计划不符 {folder}")
    return folders


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("run", help="night1.XXXXXXXX")
    cli.add_argument("--fetch", action="store_true", help="仅在没有本地归档时从来宾取回")
    cli.add_argument("--snapshots", type=Path, required=True, help="本地可信的四个开发快照所在目录")
    cli.add_argument("--output", type=Path, help="默认写入 TestData/models/<run>/<stage>")
    args = cli.parse_args(argv)
    try:
        folders = select_blocks(args.run, fetch=args.fetch)
        output = args.output or RESULTS / args.run / read_json(folders[0] / "group.json")["stage"]
        host = ARCHIVES / (args.run + ".host.jsonl")
        if host.is_file():
            host_capacity.report(host)
        else:
            print("没有同步宿主记录，无法核对来宾的逐核占比")
        report = policy_report.evaluate(folders, args.snapshots / "forest-xgboost", output,
                                        shadows=[args.snapshots / name for name in SHADOWS],
                                        mapping_study=True)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        cli.error(str(exc))
    print("报告", output / "report.md")
    for message in report["diagnostics"]:
        print("仅作诊断", message)
    if not report["diagnostics"]:
        for item in report["comparison"]:
            r = item["matched"]["default"]
            print(f'{item["model"]} 从 default 起步达标 {r["passes"]}/{r["windows"]}，'
                  f'救回 {r["rescues"]}/{r["recoverable"]}，损害 {r["harms"]}，整轮越界 {r["fully_unsupported"]}')
    return int(bool(report["diagnostics"]))


if __name__ == "__main__":
    raise SystemExit(main())
