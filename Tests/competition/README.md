# Wisp 五方闭环对照

实验把 Agent 与四个固定策略放到相同的负载轨迹上。固定策略包括 `default`、`scx_lavd`、`scx_bpfland` 和 `scx_rusty`，都关闭 Agent 的采集和推理。只在 `auto` 场启动 Agent，跨段保留决策状态。前台用 schbench，后台用 sysbench CPU。详见[协作者的联调记录和中断测试](VALIDATION.md)。

已运行一键标定时，直接按 [Fedora 闭环入口](../CLOSED_LOOP.md#从-fedora-接着运行闭环)启动。默认先运行 1 轮，约 50 分钟。启动器使用标定得到的采集间隔、冻结模型和相同的负载点，核验快照并自动取回报告。下文保留独立模拟与来宾手动运行方式。

## 先看模拟报告

从仓库根目录执行。以下命令使用 Python 标准库，既不加载模型，也不切换调度器。输出目录须为新目录。

```bash
python3 -m Tests.competition plan --profile showcase
python3 -m Tests.competition demo --profile showcase --output results/showcase-demo
python3 -m Tests.competition report results/showcase-demo
python3 -m unittest Tests.competition.test_portable
```

用浏览器打开 `results/showcase-demo/report.html`。可按场景筛选每一段，在同一行查看五方 RPS、请求 p99 和后台吞吐，沿时间条查看 Agent 的起点和切换确认时刻。模拟中包含一次迟到的切换，用于演示“抵达达标候选”和“整段实际达标”的差别。模拟值不能用于模型排名。

| 配置 | 负载与默认轮数 | 场次 | 五方可比段上限 | 预计时间 |
|---|---|---:|---:|---:|
| `smoke` | 800 RPS，1 轮联调 | 5 | 1 | 7.5 分钟 |
| `return` | 固定 1050 RPS，后台 14 → 4 → 14 及反向，1 轮开发验证 | 10 | 6 | 35 分钟 |
| `full` | 300 → 1400 → 300 RPS 及反向，3 轮 | 30 | 18 | 105 分钟 |
| `showcase` | 稳定 A、稳定 B、A → B → A、B → A → B，3 轮 | 60 | 24 | 150 分钟 |

按每段 60 秒和每场开始前 30 秒冷却估算，另计初始化、切换和清理。默认种子 618 在每轮打乱轨迹和每组五种方式的顺序，实际顺序以 `plan.json` 为准。`showcase --rounds 1` 约 50 分钟，可先验证一轮。稳态场连续运行一段，变化场每段重启负载，Agent 连续运行。模型看不到场景名称和段边界。

## 选择负载点

`showcase --points 14/4/650 4/14/300` 依次指定 A、B，格式为前台工作线程数/后台线程数/目标 RPS。这两个点来自[双时段开发对照](../CLOSED_LOOP.md)，可用于验证同一来宾上的保持和切换。比赛实测先用相同硬件上的独立开发时段确认两个点，建议 A 为 default 稳定达标且有保持价值的点，B 为 default 未达标且同一 SCX 在重复时段都能达标的点。最好在 A 上还能观察返回 default 的机会。未找到分歧时如实报告缺少切换机会。事先选定配置、轮次、种子和模型。挑选过的场景仅验证闭环行为，另留独立盲测检验泛化。

## 在专用 openEuler 来宾运行

按[环境手册](../../docs/openeuler-sp3-wisp618/README.md)准备 openEuler 24.03 LTS-SP3、`6.18.66-wisp618`、SCX、schbench、sysbench、Collector 和委派权限。在 `Bench/Mixbench/mixtest.vm.json` 配置全部可用 CPU、程序路径及 1 秒采集周期。`showcase` 要求 14 个 vCPU，编号 0 至 13。至少先完成一次[短测和恢复检查](VALIDATION.md#在专用虚拟机复现短测)。**联调的 `--mock` 也会切换全机调度器。**

在训练环境用受信的全机联合预测模型准备快照。将完整目录复制到来宾后再次运行 `verify`，核对两端的 `policy_id`。此处 1000 ms 是基线。冻结前按采样实验选择间隔，映射默认读取模型的 `validation.json`，也可在冻结时指定 `--mapping`。快照包含模型输入、环境、映射和采集间隔，加载快照时禁止额外覆盖映射或间隔。仅加载可信来源的模型文件。

```bash
python3 -m Agent.Model.policy freeze --model path/to/trained-model \
  --sample-interval-ms 1000 --output results/final-policy
python3 -m Agent.Model.policy verify results/final-policy
```

下面在来宾 root 终端运行，委派给 `wisp` 普通用户。示例假定快照放在 `/opt/Wisp/results/final-policy`，Python 环境已安装匹配依赖。请把示例点换成预先确定的负载点。

```bash
cd /opt/Wisp
systemd-run --quiet --wait --pty --collect \
  -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager \
  --working-directory=/opt/Wisp --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin \
  /opt/Wisp/.venv/bin/python -m Tests.competition run --profile showcase \
  --rounds 3 --seed 618 --points 14/4/650 4/14/300 \
  --model results/final-policy --output results/final --allow-switch
```

## 验收口径

- 保留整个目录、代码版本和实验环境。只有真实模型运行的 `live` 可评价 Agent。模拟和虚拟机脚本联调分别标为 `synthetic` 和 `rehearsal`。不同机器的成绩分开报告。
- 按组号和段序号配对。整段实际 RPS 落在目标 ±2% 内且请求 p99 ≤ 30 ms 才达标，包含首窗和切换损失。技术缺测与性能未达标分列。报告可用 `python3 -m Tests.competition report 结果目录` 重建。
- `report.md` 先给出与 default 双方有效的对照。存在其他策略缺测时，另给同一批五方有效的 default 对照。全程最佳固定策略按五方均有效阶段累计达标数选出，保留并列。后台吞吐和 p99 比率取共同达标段的中位数，跳过零分母并注明有效段数。最大退化链接指向双方原始记录。
- `showcase` 的 `report.html` 总分只用五方共同有效的阶段。按转入 A 或 B 分组，避免用 RPS 推断多维压力。起点未达标且其他策略有达标者，才计救回机会。起点达标且其他合格候选的后台增幅均未超过映射门槛，才考察保持。整段无训练支持不计主动保持。
- 从新负载共同运行开始，测到首次确认切入达标候选。冷启动不计入变化响应。15 秒是预设展示线，分母包含未抵达机会。成功抵达延迟只统计命中。另看整段达标、30 秒后切换和段内往返。跨段动作不参与行为判断。
- `phases.csv` 保留每段成绩，`report.json` 保留分母、失败、决策与时钟诊断。存在缺测、响应日志解析失败或典型场景段内无有效决策时，`run` 和 `report` 返回非零，先检查日志。用 `demo --missing` 注入一段缺测时，生成成功后重建会返回 1。三个基础配置生成 CSV、JSON、Markdown，典型场景另生成 HTML。
