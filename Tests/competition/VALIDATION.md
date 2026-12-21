# Wisp 五方对照实验与联调记录

**五场执行、退出清理和手动中断恢复均通过。** 虚拟机短测中，五种方式的请求 p99 都在 30 ms 内，但实际 RPS 均低于达标下限。没有双方共同达标的阶段，因此本次不能给出后台吞吐增益，也不能据此评价训练模型。

## 验证范围

| 环境 | 输入与版本 | 验证内容 |
|---|---|---|
| openEuler 24.03 LTS-SP3，Python 3.11.6 | `b8ec977` 归档，`smoke --mock`（`rehearsal`） | 真实负载、内核切换和清理；推荐由脚本给出 |
| Ubuntu，Python 3.12.3 | 基于 `b8ec977` 的报告与测试改动，`demo`（`synthetic`） | 编排、统计、异常处理和报告重建；不切换调度器 |

虚拟机联调发生在报告改动之前。新报告的验收使用离线数据，未在比赛机器上运行冻结模型。下文的目录名用于查找原始记录，不代表已把实验产物提交到仓库。

## openEuler 联调记录

内核 `6.18.66-wisp618`，可用 CPU 为 0–3，SCX 1.1.4。前台 schbench 使用 1 个消息线程、4 个工作线程，后台 sysbench 1.0.20 使用 4 个 CPU 工作线程。每段 60 秒，冷却 30 秒，采集间隔 1 秒。`Finegraintest.py --check-ready` 退出码为 0，验证了 4 项调度事件及本次 5 个 BPF 程序 ID 已卸载。

### 正常短测

原始目录：`results/competition-smoke-20261221-024411`。1 组、1 轮、种子 618。下表按执行顺序摘自 `phases.csv`，请求 p99 从微秒换算为毫秒。

| 方式 | 实际 RPS | 请求 p99（ms） | 后台 events/s | 前台达标 |
|---|---:|---:|---:|---|
| `scx_bpfland` | 399.88 | 26.592 | 2874.37 | 否 |
| `default` | 277.20 | 21.536 | 3944.74 | 否 |
| `auto` | 534.28 | 22.496 | 2759.47 | 否 |
| `scx_lavd` | 643.65 | 13.232 | 2457.78 | 否 |
| `scx_rusty` | 526.52 | 18.720 | 2010.92 | 否 |

- 前台须同时满足 800 RPS ±2%（784–816，含边界）和请求 p99 ≤ 30 ms。五方数据均有效，可比 1/1 段；未达标不等于缺测。
- 退出码 0。五场均为 `status=completed`、`restored=true`。四种固定方式均无 Agent 决策。`auto` 有 32 次有效决策、2 次切换：`default → scx_lavd → scx_bpfland`。
- 结束时 `state=disabled`、`enable_seq=42`、`switch_all=0`。未发现下文列出的调度器、负载、采集或监督进程残留。

### 手动中断与恢复

原始目录：`results/competition-interrupt-20261221-030431`。相同短测参数，在 `auto` 首次显示 `default -> scx_lavd switched` 后按一次 Ctrl+C，运行命令返回 130。

1. `scx_bpfland` 和 `default` 两场均已完成并恢复，结果仍保留。`auto` 的 `result.json` 为 `status=failed`、`error=KeyboardInterrupt`、`restored=true`，无完成阶段。
2. `block-01/auto/decisions.jsonl` 保留 12 条日志，其中 1 条为 `switched`；现场还保留了 `workload.csv` 和控制器日志。报告只汇总已完成且已恢复的场次，所以此处有效决策和切换均为 0。
3. `scx_lavd`、`scx_rusty` 两场尚未执行。`report.json` 的 `failed_trials` 共 3 条（1 场中断、2 场缺失），五方可比 0/1 段，不评选最佳固定策略。
4. 结束时 `state=disabled`、`enable_seq=44`、`switch_all=0`，未发现检查范围内的残留进程。`enable_seq` 是本机累计计数，不要求其他机器复现 42 或 44。

## 离线复现（不需要模型或 sudo）

在仓库根目录用 Bash 执行。每次使用新目录，保留 `plan.json`、各场 `result.json`、`phases.csv`、`report.json` 和 `report.md`。

```bash
(
set -e
python3 -B -m unittest Tests.competition.test_portable -v
python3 -B -m Tests.competition plan --profile full --rounds 3 --seed 618
out=$(mktemp -d -t wisp-offline.XXXXXXXX)
echo "结果目录：$out"
for name in full missing; do
    extra=()
    expected=0
    if [ "$name" = missing ]; then
        extra=(--missing)
        expected=1
    fi
    dest="$out/$name"
    python3 -B -m Tests.competition demo --profile full --rounds 3 --seed 618 \
        --output "$dest" "${extra[@]}"
    before=$(sha256sum "$dest"/{phases.csv,report.json,report.md})
    rc=0
    python3 -B -m Tests.competition report "$dest" || rc=$?
    echo "$name: report 返回 $rc，预期 $expected"
    test "$rc" -eq "$expected"
    after=$(sha256sum "$dest"/{phases.csv,report.json,report.md})
    test "$before" = "$after"
    echo "$name: 三份输出重建一致"
done
)
```

本次 Ubuntu 验收 18 项单测全部通过，覆盖中断、缺测、重复 RPS、并列最佳及零分母等情况。两套模拟重建前后原始记录和三份输出均逐字节一致。

| 模拟 | 场次 | CSV 数据行 | 五方可比 | `auto` 对 `default` 可比 | `report` 返回码 |
|---|---:|---:|---:|---:|---:|
| 完整 | 30 | 90 | 18/18 | 18/18 | 0 |
| `--missing` | 30 | 90 | 17/18 | 18/18 | 1 |

`--missing` 仅使 `scx_rusty` 缺测 1 段，不是整场失败。重建命令的 1 在此表示存在缺测，须结合 `report.json` 核对原因。五方最佳固定策略使用 17 段，`default` 的独立对照仍用 18 段。

### 读报告时的口径

- `full` 每轮包含 `300 → 1400 → 300` 和 `1400 → 300 → 1400` 两组轨迹。3 轮共 6 组，每组五种方式各运行一次。按组号和阶段序号配对，相同 RPS 的不同阶段不合并。
- 起始、升压、降压各计划 6 段。`full` 按目标 RPS 的变化方向分类，`return` 按后台线程数变化分类。门槛取自该次 `plan.json`。
- 默认策略对照只要求双方有效。最佳固定策略按五方均有效阶段内的累计达标数选出，保留全部并列项，不逐段选赢家。因此 `default` 可能在两个小节中出现。
- 达标率差为 Agent 减固定方式，单位为百分点。后台增幅与 p99 降幅只取双方共同达标阶段的相对变化中位数；正值为改善，分母为零时只跳过对应比率。无可用比率时显示“—”。
- `worst_vs_default` 分别定位仅默认方式达标时的 RPS 偏差扩大和 p99 超限，以及共同达标时的后台下降和 p99 上升。并列取最早的组和段，可从 Markdown 链接核对双方的 `result.json`。

## 在专用虚拟机复现短测

**仅在获准切换整台来宾调度器的专用虚拟机执行。** `--mock` 只替代模型推荐，仍运行真实负载和 SCX。不要在日常开发机或共享主机运行。以下命令由有 sudo 授权的普通用户在仓库根目录执行。

按 `docs/openeuler-sp3-wisp618/README.md` 准备三个 SCX、schbench 及其来源记录、sysbench、BPF Collector、Python `gi` 和 cgroup v2 委派。以同目录 `mixtest.vm.json` 为模板准备 `Bench/Mixbench/mixtest.vm.json`，核对全部可用 CPU、线程数、程序路径和 1 秒采样周期。本机配置不提交。

先确认无其他 SCX 或负载运行。以下 Bash 函数为每次短测使用独立的输出目录；首次调用等待正常结束，再核对恢复状态。

```bash
run_smoke() {
    test "$(cat /sys/kernel/sched_ext/state)" = disabled || return 1
    test "$(cat /sys/kernel/sched_ext/switch_all)" = 0 || return 1
    test -r Bench/Mixbench/mixtest.vm.json || return 1
    mkdir -p results || return 1
    local parent
    parent=$(mktemp -d "$PWD/results/rehearsal.XXXXXXXX") || return 1
    echo "实验目录：$parent/smoke"
    sudo systemd-run --quiet --wait --pty --collect \
        -p User="$(id -un)" -p Delegate=yes -p DelegateSubgroup=manager \
        --working-directory="$PWD" --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin \
        /usr/bin/python3 -u -m Tests.competition run --profile smoke --rounds 1 \
        --seed 618 --config Bench/Mixbench/mixtest.vm.json --mock \
        --output "$parent/smoke" --allow-switch
}
run_smoke
```

每次返回后立即检查如下内容。预期 `state` 为 `disabled`、`switch_all` 为 `0`，两个 `pgrep` 均无输出（无匹配返回 1）。若不符合，先保留日志并排查，不要继续下一场。

```bash
echo "运行退出码：$?"
cat /sys/kernel/sched_ext/{state,enable_seq,switch_all}
pgrep -a -x 'scx_lavd|scx_bpfland|scx_rusty|wisp-collector|schbench|sysbench'
pgrep -af '[/]scheduler_worker\.py'
```

正常运行后检查五份 `result.json` 的 `status`、`restored` 和 `auto` 切换数。确认清理完成后，在同一 Bash 会话再次调用 `run_smoke`，待 `auto` 首次切换成功后按一次 Ctrl+C。重复上述退出检查，用新目录中的 `block-01/auto/decisions.jsonl`、`result.json` 和顶层 `report.json` 核对中断与未执行场次。场次顺序以该次 `plan.json` 为准。

## 正式评测交接

合并前补充了[典型场景与冻结策略评测](README.md)。保留原有 `full` 作为 RPS 变化对照。新增的 `showcase` 在 14 vCPU 来宾上比较稳态和双向变化，按转入的目标负载分组。上文四核联调没有验证这部分行为。

补充离线复核使用完整和单段缺测两种输入，四种配置共八组。重建后原始记录和输出逐字节一致。典型场景完整输入五方可比 24/24 段，单段缺测后为 23/24 段。后者对 default 的独立比较仍有 24 段，与最佳固定策略同口径的比较只有 23 段。这些数字验证报告逻辑。比赛成绩须使用受信冻结策略的 `live` 记录，按机器和数据来源分别报告。
