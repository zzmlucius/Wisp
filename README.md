# Wisp

Workload-Informed Scheduling Policy

**降低前台请求的 P99 延迟，同时保持或提高后台吞吐。**

Wisp 是面向 openEuler 的用户态 CPU 调度 Agent。当前台服务与后台计算任务争抢 CPU 时，Wisp 每秒预测一次各策略下的前台达标概率和后台吞吐。它优先处理前台延迟风险，结合实测切换成本，决定保持当前策略，或通过 sched_ext 在 Linux default、LAVD、Bpfland、Rusty 之间切换。

[实测表现](#实测表现) · [快速使用](#快速使用) · [参数与模型](#参数与模型) · [扩展采集指标](#扩展采集指标) · [冻结配置](config.json) · [复现手册](docs/replay.md.in) · [测试索引](TestData/catalog.json)

## 实测表现

在 openEuler 24.03 LTS-SP3 上，Wisp 相对 Linux default 将前台分段 P99 均值从 **37.52 ms 降至 19.06 ms（降低 49.19%）**，后台平均吞吐提高 **1.46%**。三轮对照中，每一轮都同时实现了这两项改善。

前台运行 schbench（关闭锁竞争），后台运行 sysbench CPU。两张图都使用通过核验的迁移组数据。每种策略计入全部 36 个配对阶段，包括未达标的阶段。每段计分 60 秒，计入识别负载和切换调度器的耗时。

### 与 Linux default 对比

![Wisp 与 Linux default 对比。分段 P99 均值降低 49.19%，全量请求 P99 降低 46.87%，慢请求占比降低 79.52%，前台达标率提高 22.22 个百分点，负载变化后达标率提高 27.78 个百分点，后台平均吞吐提高 1.46%。](docs/performance/default.svg)

- **全量请求 P99 降低 46.87%**，从 38.85 ms 降至 20.64 ms。每万次请求中，延迟超过 30 ms 的请求从约 145 次降至 30 次。
- **后台竞争最强时**，5 个前台线程与 13 个后台线程共享 14 个 vCPU。Wisp 在全部 12 段中都降低了 P99，均值从 87.92 ms 降至 30.74 ms（降低 **65.03%**）。其中 11 段的后台吞吐也没有下降，12 段的后台平均吞吐提高 **1.17%**。
- **负载变化后的 18 段中**，Wisp 的 P99 均值降低 **51.73%**，后台平均吞吐提高 **2.38%**，达标段数从 12 段增至 17 段。

前台达标要求每段请求 P99 不超过 30 ms，且实际 RPS 与目标偏差不超过 2%。Linux default 已达标的 24 段，Wisp 全部保持达标，并新增 8 段。

### 与三种固定 SCX 对比

Wisp 的分段 P99 均值比固定 Rusty 低 **14.79%**，比固定 LAVD 低 **3.35%**。按相同轮次、负载轨迹和阶段逐一配对，Wisp 在 36 段中有 30 段的 P99 低于 Rusty，与 LAVD、Bpfland 对比时则各有 21 段更低。

![分段 P99 均值对比。Wisp 为 19.06 ms，相比 Rusty 低 14.79%，相比 LAVD 低 3.35%，相比 Bpfland 高 7.79%。](docs/performance/scx-p99.svg)

<details>
<summary>查看各轮结果、五种策略的完整数据、中位数与复核方法</summary>

**每轮与 Linux default 的对照**

| 轮次 | Linux default 分段 P99 均值 | Wisp 分段 P99 均值 | P99 均值变化 | 后台平均吞吐变化 |
|---|---:|---:|---:|---:|
| 第 1 轮 · 12 段 | 32.90 ms | 19.61 ms | −40.38% | +1.48% |
| 第 2 轮 · 12 段 | 38.04 ms | 20.15 ms | −47.02% | +1.86% |
| 第 3 轮 · 12 段 | 41.61 ms | 17.42 ms | −58.13% | +1.03% |

**三轮合计，每种策略 36 段**

| 策略 | 分段 P99 均值 | 全量请求 P99 | 前台达标 | 后台平均事件/秒 | 分段 P99 中位数（参考） |
|---|---:|---:|---:|---:|---:|
| Linux default | 37.52 ms | 38.85 ms | 24/36 | 13,030.6 | 12.06 ms |
| **Wisp 自动调优** | **19.06 ms** | **20.64 ms** | **32/36** | **13,220.4** | 13.20 ms |
| 固定 Rusty | 22.37 ms | 22.05 ms | 36/36 | 14,174.9 | 21.60 ms |
| 固定 LAVD | 19.73 ms | 19.87 ms | 36/36 | 13,592.1 | 19.87 ms |
| 固定 Bpfland | 17.69 ms | 19.81 ms | 36/36 | 13,463.7 | 19.81 ms |

逐段比较反映改善出现的频率，均值还反映差距的大小。Wisp 在 21 段中快于 Bpfland，但在后台竞争最强的 12 段中，两者的 P99 均值分别为 30.74 ms 和 13.43 ms。计入全部 36 段后，Wisp 的均值高出 7.79%。

**测试环境。** 2026-12-26，14 vCPU 的 openEuler 24.03 LTS-SP3 虚拟机，内核 `6.18.66-wisp618`。先在三种开发负载下完成 144 场标定，核验 12 个有向切换并冻结成本表。随后 Wisp 与四种不运行 Agent 的策略按轮次、轨迹和阶段配对，两组共 180 场、360 段。

**负载与窗口。** A、B、C 的前台线程数、后台线程数和目标 RPS 分别为 `11 / 5 / 540`、`5 / 13 / 320`、`7 / 9 / 360`。每轮执行 A、B、C、A→B→A、B→A→B、A→C→A 六条轨迹。变化后达标率只统计三条变化轨迹的第二、三段。每段运行 65 秒，自前后台共同启动计前 60 秒。后台吞吐按同一窗口内每秒完成的事件数计算。

**计算方法**

- **分段 P99 均值**先计算每个 60 秒窗口的请求 P99，再对各段 P99 取算术平均，每段权重相同。逐段对比只统计 Wisp 的 P99 严格低于对照的次数。
- **全量请求 P99**按策略合并所有计分窗口内已完成请求的延迟记录，再取第 99 百分位。Linux default 共 940,045 次请求，其中 13,634 次超过 30 ms。Wisp 共 943,200 次，其中 2,801 次超过 30 ms。
- **相对变化**按 `(Wisp 指标 / 对照指标 − 1) × 100%` 计算，使用舍入前的数值。达标率差以百分点表示。

**结果范围。** 图表使用关闭 schbench 锁竞争的 `transfer` 组，13 次自主切换均在计分窗口内确认。加锁的 `unseen` 组有两次确认跨界，该组及两组合计仅供诊断。本轮复用了早期版本的三组负载，结果适用于这些场景。可查看[两组逐段达标记录](docs/performance/four.svg)。

**复核。** 原始批次为 `showcase.HtuaMBi6`。参见[冻结配置](config.json)、[计分与回放程序](Tests/four/four_report.py)和[图表生成程序](Tests/four/readme_charts.py)。本地保留完整批次时，可在仓库根目录执行以下命令。

```bash
python3 -B -S -m Tests.four.verify --archive TestData/overnight/showcase.HtuaMBi6
python3 -B -S -m Tests.four.readme_charts
```

</details>

## 快速使用

### 先在本地检查

在 Linux 的仓库根目录执行以下命令。Python 3.11 及以上即可核对冻结策略和试验计划，无需原始测试数据、训练依赖、root 权限或虚拟机。

```bash
python3 -B -S -m Tests.four.verify
python3 -B -S -m Agent --inspect
bash Tests/four.sh --plan
cp docs/replay.md.in replay.md
```

仓库只跟踪根目录的 Markdown 首页。最后一条命令生成本地 `replay.md`，其中包含从零安装 openEuler、移植内核、构建 SCX、运行标定和复核结果的步骤。**首次部署请先完成[复现手册](docs/replay.md.in)**。仓库带有训练好的权重和成本表，所有可执行程序都从源码构建。

### 在 openEuler 上启动和停止

在专用来宾中，以普通用户 `wisp` 从仓库根目录运行。要求 `6.18.66-wisp618`、CPU 0–13、sudo 权限和空闲的 sched_ext。独立运行只接管调度，不会启动基准负载。请保留 `Tests/Bench` 下复用的采集及调度控制代码。按复现手册第 4 节部署预加载程序，或按第 6 节直接使用已标定的来宾批次。

```bash
make -C Agent/Collector
python3 -B -m Agent --check
python3 -B -m Agent --allow-switch --seconds 120
```

`--check` 检查策略与三种预加载程序的摘要，不执行切换。默认读取 `Agent/Model/frozen/four.json` 和 `bench/preload/four/`。重编译后的摘要可能变化，出现不一致时，用下方完整标定生成的 `four.json` 配合同批次的程序，详见[复现手册](docs/replay.md.in)。

省略 `--seconds` 可持续运行。按 **Ctrl+C** 让 Agent 回收预加载进程并检查内核恢复情况。终端会打印记录目录，其中 `run.json` 保存运行参数，`decisions.jsonl` 记录建议和实际动作，`final-kernel.json` 保存退出状态。正常退出后以下两项应依次为 `disabled` 和 `0`。

```bash
cat /sys/kernel/sched_ext/state
cat /sys/kernel/sched_ext/switch_all
```

### 在 Fedora 上发起比赛对照

宿主和来宾都准备好后，保持供电、终端和网络连接。请将来宾地址改为自己的地址。第二条核验待上传文件，第三条在专用来宾上实际切换全机调度器。

```bash
export WISP_GUEST=root@192.168.122.220
bash Tests/four.sh --preview
bash Tests/four.sh --allow-switch
```

整批包括交接检查、144 场标定和 180 场对照，限时 11 小时 50 分。结果自动取回至 `TestData/overnight/showcase.XXXXXXXX/`。先看 `status.json` 确认运行结束，再看 `summary.json` 的 `complete` 和 `coverage` 核对证据完整性。`transfer/report.html` 和 `unseen/report.html` 分别展示两组动态轨迹。

## 项目结构

| 目录 | 职责 |
|---|---|
| [Agent/Collector](Agent/Collector) | C 采集器。注册 19 个指标，按来源记录读数、时间窗和有效状态，支持可选 eBPF 探针。 |
| [Agent/Model](Agent/Model) | 特征、成对监督和联合预测。`development/four.json` 用于标定，`frozen/four.json` 与 `frozen/costs.json` 保存实测策略和成本。 |
| [Agent/Switcher](Agent/Switcher) | 选择压力对应的成本表，执行收益筛选、指数平滑、确认、驻留和前台救援投票。 |
| [Agent/Preload](Agent/Preload) | 管理 SCX 的准备、挂载、回执和回收。[scx.rev](Agent/Preload/four/scx.rev) 分别锁定 LAVD、Rusty 和 Bpfland。 |
| [Tests](Tests) | 各类测试、四个基准工具、离线回放及单元测试。各类目录的 `SOURCE.txt` 写明用途、入口和数据位置。 |
| [TestData](TestData/catalog.json) | 本机原始记录及历史实验结果。Git 仅跟踪分类索引。新取回批次的 `SOURCE.txt` 标明来源。 |

## 参数与模型

### 采集周期和切换间隔

默认每秒决策一次。模型以当前策略和三个压力指标为输入，分别使用 2 秒窗口判断是否需要救援、5 秒窗口估算相对保持的收益。常规动作需要连续两窗确认，紧急救援还可由两个单秒样本投票确认。首次从 default 起步可提前救援，后续切换要满足最短驻留时间。

| 独立运行参数 | 冻结值 | 作用 |
|---|---:|---|
| `--sample-interval-ms` | 1000 | 允许 250、500、1000。默认每秒对四次可运行任务数取下中位数。选 250 或 500 时，按秒聚合原始读数，可运行任务数取秒内末值，决策频率不变。 |
| `--residence-s` | 30 | 上次切换稳定确认后至少保持多久。时间到后仍可继续保持。 |
| `--alpha` | 0.4 | 指数移动平均系数，范围为 (0, 1]。越大越重视最新窗口。 |
| `--min-gain` | 0.05 | 后台净收益门槛，0.05 表示 5%。前台风险和切换成本仍参与决策。 |

例如，先检查实验配置，再把同一组参数用于授权运行。参数只影响本次进程，`run.json` 用 `customized` 和 `runtime_id` 区分实验配置。正式对照脚本始终使用冻结协议。

```bash
opts=(--sample-interval-ms 500 --residence-s 45 --alpha 0.5 --min-gain 0.08)
python3 -B -m Agent --inspect "${opts[@]}"
python3 -B -m Agent --allow-switch --seconds 120 "${opts[@]}"
```

### 换用自己的模型

**四调度器策略。** 用 `--policy` 指向独立冻结的 `four-pressure-v1` JSON。文件须包含三组模型权重、匹配的特征定义、全部 12 个方向的实测成本、三组压力中心和调度器摘要。`--bin-dir` 指向与该策略一同标定的程序目录。模型读取和校验入口见 [four.py](Agent/Model/four.py)。

```bash
policy=/path/to/output/four.json
bins=/path/to/bench/preload/four
python3 -B -m Agent --policy "$policy" --bin-dir "$bins" --check
python3 -B -m Agent --policy "$policy" --bin-dir "$bins" --allow-switch
```

**自训练模型的只读验证。** 使用可信的 Wisp 模型目录，包含 `feature_schema.json`、`model_metadata.json` 及对应的 `model.json` 或 `model.joblib`。按模型需要安装[训练依赖](Agent/Model/requirements-boost.txt)。以下命令只记录预测。接入新的算法时，在[预测接口](Agent/Model/predictor.py)实现 `score_actions`，输出[候选动作收益](Agent/Model/scoring.py)，再完成开发集验证与独立标定。普通模型目录无法直接代替四调度器冻结文件。

```bash
python3 -B -m Agent.main observe --model /path/to/trusted-model --seconds 60
```

## 扩展采集指标

只看原始向量可单独运行 Collector。下例每 0.5 秒采集一次，采集 10 条后退出。输出目录保留原始 CSV、字段元数据和逐项状态。

```bash
make -C Agent/Collector
mkdir -p TestData/collector
out=$(mktemp -d TestData/collector/sample.XXXXXXXX)
Agent/Collector/bench/build/core/wisp-collector --output "$out" --interval 0.5 --samples 10
head -2 "$out/workload.csv"
```

以 Linux `sysinfo(2)` 返回的系统运行秒数为例。该示例展示如何扩展采集器，冻结策略仍使用 CPU 利用率、每 CPU 可运行任务数和 CPU PSI。

1. 在 [Indicator.def](Agent/Collector/Indicator.def) **末尾追加**一行，保留已有字段顺序。五列依次为 ID、列名、单位、作用范围和来源。

   ```c
   IND(UPTIME, host_uptime_s, "s", "host", SYS_INFO)
   ```

2. 在 [internal.h](Agent/Collector/internal.h) 的 `enum Source` 中，紧靠 `SOURCE_COUNT` 之前加入 `SYS_INFO`。在 [Monitor.c](Agent/Collector/Monitor.c) 引入 `<sys/sysinfo.h>`，在 `MonitorSources` 表之前实现读取函数。

   ```c
   #include <sys/sysinfo.h>

   static void read_sys_info(MonitorContext *ctx, Metric *m)
   {
       struct sysinfo info = {0};
       MonitorWindow window = {0};
       stamp(ctx, &window.start_ns);
       int rc = sysinfo(&info);
       stamp(ctx, &window.end_ns);
       metric(&m[IND_UPTIME], rc == 0 ? MON_OK : MON_READ_ERROR,
              info.uptime, window);
   }
   ```

3. 在 `MonitorSources` 初始化列表注册 `[SYS_INFO] = read_sys_info`，注意给前一项补逗号。[snap.c](Agent/Collector/snap.c) 会调用它，错误状态不会被当成真实的零值。若复用已有的 `/proc` 数据源，直接在相应读取函数追加 `metric()` 即可。
4. 将 [采集器测试](Tests/collector/test_monitor.c) 中的 `IND_COUNT == 19` 更新为 `20`，为新列增加状态和数值断言。执行 `make -C Agent/Collector test all`，重跑上面的采集命令检查 `host_uptime_s` 列。
5. [features.py](Agent/Model/features.py) 的 `feature_schema` 会读取新列。若需要用于新模型，在 `FEATURE_PROFILES` 为实验单独注册特征集，如 `"pressure_uptime": PRESSURE_METRICS | {"host_uptime_s"}`，然后通过 `observation_contract(profile="pressure_uptime")` 获取输入定义。已有模型不能直接增加输入维度，需重新采集、训练和标定。修改采集器后，原发布配置的源码校验会报告差异。

## 开发测试

```bash
bash Tests/check.sh
python3 -B -m Tests.competition demo --profile showcase --rounds 1 --output TestData/experiments/demo-01
```

第一条运行本地回归，部分模型测试需要机器学习依赖。第二条在新目录生成**模拟报告**，用于检查展示流程。两者都不执行真实调度切换。各类实验入口和归档路径见[测试索引](TestData/catalog.json)。
