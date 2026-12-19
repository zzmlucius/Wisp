# Wisp 协作任务｜自动对照测试与结果分析

**请负责从自动运行到生成报告的完整流程。** 负载变化时，Agent 相比固定调度器能让前台达标率改变多少？双方都达标时，后台吞吐量有何变化？

你可以用自己的 openEuler 24.03 LTS-SP3 虚拟机和 `6.18.66-wisp618` 内核联调。把 Agent 当作黑盒，无需修改模型或训练。项目负责人用同一脚本和冻结模型在比赛环境复测。不同机器的成绩分开报告。

## 开发框架

从 `Tests/competition/` 开始，已有基础代码。请按下表补齐并验收。

| 模块 | 需要交付 |
|---|---|
| `plan.py` 编排 | 预览每轮负载、随机顺序、场数和预计时长。固定种子可复现，每组五种策略各跑一次。 |
| `live.py` 执行 | 在虚拟机跑通五组对照，检查本机配置、切换记录和退出清理。验证中断能定位失败场次、保留日志、恢复默认调度器。 |
| `report.py` 分析 | 在总体表上增加起始、升压、降压三类对照。首先展示与默认策略的差异，再对比最佳固定策略。列出退化最明显的阶段，链接原始记录。 |
| `test_portable.py` 回归 | 覆盖缺测、中断、重复 RPS、并列第一和零分母。报告可从原始结果重复生成。 |

## 怎么运行

以下命令在 Wisp 仓库根目录执行。若基线 `eae753b` 尚无框架，先运行 `git apply /路径/Wisp-competition.patch`。也可在协作包解压目录仅做离线测试，把以下三条命令的 `Tests.competition` 改为 `competition`。

```sh
python3 -m Tests.competition demo --output results/demo
python3 -m Tests.competition report results/demo
python3 -m unittest Tests.competition.test_portable
```

虚拟机按仓库 `docs/openeuler-sp3-wisp618/README.md` 准备 SCX、schbench、sysbench、BPF Collector 和委派权限，保留当前代码。将同目录的 `mixtest.vm.json` 复制到 `Bench/Mixbench/`，把 `cpus` 改为来宾全部可用 CPU，按机器调整前后台线程和程序路径。本机配置不提交。

在来宾 root 终端运行下例，按需替换用户名和项目路径。**`--mock` 只模拟决策，仍会真实切换整台虚拟机的调度器。** 请使用专用虚拟机，确认没有其他 SCX 在运行。

```sh
systemd-run --quiet --wait --pty --collect \
  -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager \
  --working-directory=/opt/Wisp --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin \
  /usr/bin/python3 -m Tests.competition run --profile smoke --mock \
  --output results/vm-smoke --allow-switch
```

先确认五场完成、`auto` 有实际切换，每场 `restored=true`。正式评测将 `--mock` 换为 `--model <受信模型目录>`，使用匹配的 Python 环境、`--profile full` 和新输出目录。模拟和联调数据仅验证流程。

## 对照与验收

- 前台 schbench，后台 sysbench CPU。短测 800 RPS。完整测试默认 3 轮，每轮跑 `300 → 1400 → 300` 和 `1400 → 300 → 1400`，每段 60 秒，每场冷却 30 秒。只有 `auto` 跨段持续运行 Agent。`default`、`scx_lavd`、`scx_bpfland`、`scx_rusty` 各自固定，全程关闭 Agent 采集和推理。
- 读取 `plan.json` 和 `block-XX/<mode>/result.json`，按组号和阶段序号配对。实际 RPS 在目标 ±2% 内且请求 p99 ≤ 30 ms 才达标，阈值取自计划。技术缺测单列。最佳固定策略按五方均有效的阶段累计达标数选出，禁止逐段挑赢家。
- 提交代码、复现命令和一份联调报告。保留 `phases.csv`、`report.json`、`report.md`。完整模拟应有 **30 场、90 条阶段记录、18 个五方可比阶段**。加 `--missing` 模拟一条缺测时应剩 17 个。
