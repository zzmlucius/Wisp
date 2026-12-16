# Wisp 分阶段实验

目标环境为 **openEuler 24.03 LTS-SP3，6.18.66-wisp618，CPU 0–13**。本轮优先回答三个问题。同一工作量换个时间还会得到同样的排序吗？模型在没见过的并发组合下能否超过固定 LAVD？计入切换期间的损失后，Agent 能否提高前台达标率并保住后台进度？

**先跑 pilot 1，检查结果，再跑 coarse 1。** 约 3 小时 49 分钟就能判断数据质量和粗略的策略分歧。能给一天时建议安排双时段、盲测和动态验证。只有粗测表明局部加密有价值时再细测。

## 首晚一键运行

在 **Fedora 宿主的 GNOME 终端**进入本仓库。先启动已按[复现手册](../docs/openeuler-sp3-wisp618/README.md)准备好的 openEuler 虚拟机。默认 SSH 地址是 `root@192.168.122.220`。地址有变化时先执行 `export WISP_GUEST=root@实际地址`。只想看计划时加 `--preview`，不会连接来宾。

| 任选一条命令 | 顺序 | 正式尝试 | 来宾服务时限 |
| --- | --- | ---: | ---: |
| `bash Tests/night1.sh --pilot-only` | 初测 1 | 24 | 75 分钟 |
| `bash Tests/night1.sh` | 初测 1 → 粗测 1 | 140 | 4 小时 30 分钟 |
| `bash Tests/night1.sh --two-blocks` | 初测 1 → 粗测 1 → 初测 2 → 粗测 2 | 280 | 8 小时 |

[宿主脚本](night1.sh)将本地测试代码和 VM 配置传入来宾新建的 `/opt/Wisp/bench/overnight/night1.XXXXXXXX/`，复用来宾 `/opt/Wisp` 下的 schbench 构建和原生 Collector。无需提交代码或手动复制脚本。服务以 `wisp` 用户运行，首次启动按提示完成 SSH 和该用户的 sudo 认证。通过短测后，[首晚队列](night1.py)会真实加载、切换和卸载三种 SCX，和默认调度器对照。保持 SSH 及终端打开，宿主接电，不要合盖或手动挂起。

每段结束检查所有已完成时段的对照和缺测。单次 p99 超限会记入成绩，质量检查未通过则停止追加时段。脚本启动和结束时均打印取回结果的 `scp` 命令，同时保存在宿主仓库的 `bench/overnight/night1.*.txt`。来宾的 `output/status.json` 记录总体进度，`output/summary.txt` 记录各段报告，`output/queues/` 保存正式数据，`output/check/` 单独保存预检。完成计划中的最后一段后生成 `output/queues/round-results.csv`。若提前停止，保留已运行的队列和日志。两轮粗测都通过后会给出细测建议，不会自动加测。

## 1. 预算和取舍

| 阶段 | 每个时段的混合点 | 两个时段合计尝试 | 两个时段合计预算 | 用途 |
| --- | ---: | ---: | ---: | --- |
| `pilot` | 4 | 48 | 1 小时 25 分 | 复核旧档位反常结果，检查机器漂移 |
| `coarse` | 27 | 232 | 6 小时 13 分 | 覆盖 9 组线程和 3 档压力，筛选模型和细测点 |
| `refine` 可选 | 每个中心 3 点，最多 18 | 40–160 | 1 小时 13 分至 4 小时 20 分 | 同点复测，加测中心上下各 10% |
| `holdout` | 9 | 88 | 2 小时 28 分 | 冻结后验证未见过的线程组合 |
| `transfer` 可选 | 9 | 88 | 2 小时 28 分 | 在同一组盲测点上关闭 schbench locking |

时间来自 [旧归档](../TestData/README.md)。按混合队列内连续两批 `results` 目录的 UTC 启动时间相减，8 个队列共 136 个间隔。原来每批 12 次加批间休息，中位数 866.6 秒，p95 为 877.8 秒。扣除 45 秒批间休息，按 p95 推算单次约 69.4 秒。新队列每批只跑四种策略各一次，暂按 **375 秒/批，再加每队列 5 分钟** 预算，包含批间休息及额外余量。表格逐项向上取整，合计按秒计算。首次单轮实测后用 `status.json` 的起止时间更新估算。预览显示的是预算，预检显示的是配置等待时间下限。

- **只做诊断**可在 42 分 30 秒停下。加第一轮粗测共 3 小时 48 分 45 秒。只有一次观测时只报告现象。
- **推荐**按 `pilot 1 → coarse 1 → pilot 2 → coarse 2` 跑完开发段，耗时约 7 小时 38 分。中间隔着别的负载就能拉开重复时段，无需空等一夜。冻结模型和阈值后跑两轮 `holdout`，静态共 368 次、10 小时 05 分。加 3 小时动态验证、15 分钟首次联调和 1 小时离线分析，约 **14 小时 20 分**。
- **有余量**时，先从粗测报告选 1–2 个中心，最多 6 个。全部细测须在冻结前完成。若计划跑 `transfer`，冻结后按 `holdout 1 → transfer 1 → transfer 2 → holdout 2` 平衡顺序。五个静态阶段全部跑满共 616 次、16 小时 52 分 30 秒。加上动态、采样、额外的转换与跨应用实验、首次联调和分析，约 27 小时机时。转换与跨应用需要先补工具，预算不含开发和部署。
- **72 小时是从首次预检起算的墙钟预算**，含等待、补测和分析。建议 36 小时内结束常规实验，最多另留 12 小时处理故障和复核，余下 24 小时留给环境延误和整理。每个新时段开始前按实测速率核算剩余时间，先保留盲测、动态验证和整理时间。放不下完整时段就跳过可选项。脚本逐段启动，未设置全局自动倒计时。

## 2. 为什么这样取点

[历史分析](../docs/wisp_review/workload.md)中，原来 250 的倍数和补测档位几乎没有同时段对照。14 前台、4 后台在 500 RPS 时仅 3/12 严格达标，625 RPS 却有 12/12。旧混合试验共 432 轮，只有 247 轮四方都技术有效，其中 76 轮全部不达标。继续均匀填满更细的网格很难查明这些现象。

1. **区分时段和压力。** `pilot` 固定 14/4，重跑 500、625、1500、1625。每个时段都覆盖这四档。比较同档跨时段和同时段相邻档位。若两个时段结论相反，可在开发段加 `pilot 3`，再用 42.5 分钟。记录宿主其他任务、电源、频率限制、来宾 steal 和 CPU 拓扑，条件不一致时分开报告。
2. **按并发度选粗测范围。** 旧纯前台 default 下，4 worker 在 1000 RPS 有 2/3 满足吞吐要求，1125 已为 0/3。8 worker 在 1375 为 3/3，1500 为 1/3。14 worker 在 2000 仍为 3/3，容量上界未知。混合时争用更早出现，因此以下三档向中低压倾斜。它们是试探值，不能解释成已经测准的容量百分位。
3. **留出新的组合。** `holdout` 的线程组合和 RPS 均不参与开发。`transfer` 只改变前台锁行为，检查同一工具内部的迁移。要支持跨应用结论，还需第 5 节的独立应用实验。

| 阶段 | 前台 worker | 后台线程 | 目标 RPS |
| --- | ---: | --- | --- |
| coarse | 4 | 4、8、14 各跑一遍 | 220、450、800 |
| coarse | 8 | 4、8、14 各跑一遍 | 350、800、1250 |
| coarse | 14 | 4、8、14 各跑一遍 | 450、1050、1800 |
| holdout / transfer | 6 | 10 | 280、620、960 |
| holdout / transfer | 10 | 6 | 410、910、1410 |
| holdout / transfer | 12 | 12 | 430、980、1530 |

[阶段定义](staged.py)将奇数时段的配置按固定种子打乱，下一偶数时段反序，平衡每个点在队列中的早晚位置。每个时段首尾各插一批相同的纯后台 8 线程 sysbench。每批由 Mixbench 独立随机排列 default、LAVD、Bpfland、Rusty，种子和顺序见 `metadata.json`。每次负载 30 秒、冷却 30 秒、调度器稳定等待沿用 VM 的 5 秒，批间 45 秒。采样固定 1 秒，避免把采样频率也变成实验变量。

## 3. 运行和阶段检查

仓库根目录可直接预览，不启动负载、构建或切换调度器。

```sh
python3 Tests/Finegraintest.py --stage pilot --block 1 --preview
python3 Tests/Finegraintest.py --stage coarse --block 2 --preview
python3 Tests/Finegraintest.py --stage refine --focus 8/14/800 14/8/1050 --preview
python3 Tests/Finegraintest.py --stage holdout --preview
```

实跑前按 [来宾复现手册](../docs/openeuler-sp3-wisp618/README.md) 准备工具、用户和 BPF，并确保宿主保持唤醒。VM 模板的相对路径从 Mixbench 目录解析。下面在来宾 root 终端执行，测试进程以 `wisp` 身份运行。每条 `run_wisp_stage` 独立执行，先检查上一步结果。

```sh
cd /opt/Wisp
test -f Bench/Mixbench/mixtest.vm.json || cp docs/openeuler-sp3-wisp618/mixtest.vm.json Bench/Mixbench/mixtest.vm.json
uname -r

run_wisp_stage() {
  systemd-run --quiet --wait --pty --collect \
    -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager \
    -p RuntimeMaxSec=4h -p TimeoutStopSec=90s -p KillMode=mixed \
    --working-directory=/opt/Wisp --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin \
    /opt/Wisp/Tests/Finegraintest.py --headless \
    --config /opt/Wisp/Bench/Mixbench/mixtest.vm.json "$@"
}

run_wisp_stage --stage pilot --block 1 --check-ready
run_wisp_stage --stage pilot --block 1
```

`--check-ready` 会在最低 RPS 混合点实跑一次并核验调度器加载卸载，不计为正式样本。实际队列位于 `Bench/Mixbench/bench/results/finegraintest/<时间戳>-<PID>-pilot-block-01/`。`group.json` 记录顺序和预算，`status.json` 记录进度。检查阶段和正式队列可能同后缀，按正式输出的完整路径选择。退出码 1 可能表示有超限成绩，先看 `status.json`。只接受 `completed` 或 `completed_with_invalid_results`。中断和控制器故障先核验恢复默认调度器，再重跑该时段，避免按分数挑结果。

在仓库根目录运行[阶段报告](stage_report.py)，参数用实际队列路径替换。只分析成绩时无需模型依赖。多个时段应位于同一父目录。

```sh
python3 -m Tests.stage_report "$pilot1"
# 每段都检查。两轮粗测完成后一起运行，得到细测建议
python3 -m Tests.stage_report "$coarse1" "$coarse2"
```

- 报告的 `+` 表示技术有效、实际 RPS 落在目标 ±2% 内且请求 p99 ≤ 30 ms，`-` 表示技术有效但未达标，`?` 表示缺测。保留全失败和全通过的轮次。分别列出各策略的缺测数，缺测不能当作性能失败。比较模型和固定策略时共用四方可比轮次。
- 纯后台每批取四策略的 `总事件数 / 该后台进程的 CPU 秒` 的中位数。若对照缺失、所选时段对照的最大值与最小值之比超过 1.10，或任一时段混合点的四方可比率低于 70%，报告返回 1 并暂停推荐细测。显式指定 `--write-index` 时仍完整导出所选开发数据，保留低质量时段供排查。两个阈值为初始排查线。优先核对宿主争用、steal、前台计时超限与采集缺口。旧数据有 297 次混合技术失败，default 占 146 次、LAVD 只有 6 次，需把这种不均衡单独披露。保留原始失败记录，不能放宽门槛刷通过率。
- 同一组 `coarse` 的两个以上时段通过检查后，取每段都可比的点。优先选四策略达标情况有分歧的点，再看跨时段达标集合是否改变，以及共同达标者之间的后台吞吐差距。始终全失败、或全通过且后台差距中位数不到 5% 的点不加测。每组线程最多一个中心，总数不超过 6。若同组全部档位都失败，先复核单侧容量和技术错误，避免在不可行区加密。
- 例如报告推荐 `8/14/800`，用 `run_wisp_stage --stage refine --block 1 --focus 8/14/800`，下一时段仅改为 `--block 2`。测 720、800、880，每个时段约 36 分钟。优先检查新增点是否重现原先的分歧。没有推荐就结束开发段。

## 4. 训练和盲测

先用已有的 Pairwise S、联合森林、LightGBM 和 XGBoost 在粗测上回放，观察哪些模型值得训练。比较时使用相同特征视图和可比轮次。若用新开发数据训练，把选中的完整开发队列复制到**独立的空归档目录**。下方 `dev1`、`dev2` 指向该目录下的两轮粗测，也可再传入试测或细测队列。`--write-index` 仅新建共同父目录的 `round-results.csv`，拒绝覆盖和纳入盲测。旧 `TestData` 单独保留。

```sh
python3 -m Tests.stage_report --write-index "$dev1" "$dev2"
python3 -m Agent.Model.pairwise.prepare_pairwise --results-dir "$(dirname "$dev1")" \
  --output-dir Agent/Model/results/staged/dataset
python3 -m Agent.Model.outcomes.train --dataset-dir Agent/Model/results/staged/dataset \
  --model joint-lightgbm --output-dir Agent/Model/results/staged/joint-lightgbm
```

使用已安装[模型依赖](../Agent/Model/docs/JOINT.md)的 Python。生成数据集至少要 5 个不同的混合配置，单独 `pilot` 仅适合诊断。以 `config_id + batch_id + round` 组织同轮监督，先按配置分组再展开有向 Pair。保留不同时间的重复和策略缺测掩码。每段只有一轮，不能仅按 `round=1` 跨批配对。首轮粗测可为联合模型提供动作监督，若尚未产生稳定的成对赢家，`pairs.csv` 只有表头。要重训旧 Pairwise 仍需同点重复获得一致票。旧 `--period-split` 要求配置不跨时段，本设计刻意重复配置，勿套用旧切分。若同一中心附近做了细测，内部评估应整组留出这些近邻。以最终整组盲测为准。

冻结模型文件、配置、阈值、工作量和最终报告指标后才运行 `holdout` 和 `transfer`。两者各自单独报告，不用盲测结果调参。示例用一次冻结的主模型和旧模型作对照，只加载可信的本地目录。

```sh
python3 -m Tests.stage_report "$holdout1" "$holdout2" \
  --model Agent/Model/results/staged/joint-lightgbm \
  --model Agent/Model/results/pairwise/evaluation/models/random-forest
```

报告列出固定四策略成绩。分别从 default 和 LAVD 起步，仅根据当前策略的首个可用 5 秒窗决定去向，用同轮对应策略的整次成绩估计结果。无预测按保持处理。救回分母是起点失败但有人达标的轮次，损害分母是起点本来达标的轮次。后台变化只在起点和所选策略均达标时计算，含保持。每个时段分别列出分子分母，汇总时先对同配置重复取均值，再配置等权。盲测只有 9 个配置，不能把重叠窗口或有向 Pair 当成独立样本。若两个时段方向相反或配对区间跨零，结论记为不确定，保留固定基线。静态回放无法证明切换后的真实收益。

## 5. 动态验证和可选扩展

**优先用 3 小时验证闭环。** 在同一来宾、带 cgroup 委派的普通用户环境中使用 [online_demo](../Agent/Model/Switcher/online_demo.py)。固定 VM 模板的前后台 14/14 和每段 60 秒，跑 `300 → 1400 → 300` 和 `1400 → 300 → 1400` 两条轨迹。每条轨迹按随机顺序跑四个固定策略、`observe` 和 `auto`，重复三个时段。总计 36 场，每场预算 5 分钟，含 180 秒负载、启动、收尾和至少 30 秒冷却。若先做筛查，只跑两个轨迹各一轮，共约 1 小时。静态开发段可用于检查这类负载是否有切换机会，不能看完盲测再改轨迹。

```sh
cfg=Bench/Mixbench/mixtest.vm.json
model=Agent/Model/results/staged/joint-lightgbm
python3 -m Agent.Model.Switcher.online_demo observe --model "$model" --config "$cfg" --rps 300 1400 300
# 核对采样和恢复状态后，在隔离的比赛来宾独立运行各对照
python3 -m Agent.Model.Switcher.online_demo default --config "$cfg" --rps 300 1400 300
python3 -m Agent.Model.Switcher.online_demo scx_lavd --allow-switch --config "$cfg" --rps 300 1400 300
python3 -m Agent.Model.Switcher.online_demo auto --allow-switch --model "$model" --config "$cfg" --rps 300 1400 300
```

将 `scx_lavd` 换为 `scx_bpfland`、`scx_rusty` 补齐固定对照。`--allow-switch` 会真实改变内核调度器，先确认无外部 SCX，检查每场 `final-kernel.json` 恢复成功。主模型固定 1 秒采集、5 秒窗口、EMA 0.4、连续两个新窗确认、换策后至少驻留 30 秒。未标定切换成本时明确记录为空。比较每条轨迹前台达标段数、每段 p99 和实际 RPS、共同达标时的后台进度、切换次数、恢复耗时、失败和回退。若某段没有切换机会，记录保持，不能算成功返回。整场计入首窗和换策期间的影响。优先报告相对 default 和最佳固定策略的配对差异，若只超过 default 要写明。

现有演示会在每段重启负载和采集器并重置平滑窗口，连续保留调度器控制状态。需要从 `front.log`、`back.log`、`completed.json` 和决策日志汇总每段原生成绩。它能检验分段闭环，无法直接提供连续服务的逐秒违约率或指定时点 A→B 的代价。

| 可选项 | 实验设计 | 预算 |
| --- | --- | ---: |
| 采样频率 | 只用压力模型，`observe` 下针对两条相同轨迹各跑 2 轮，随机比较 `--sample-interval-ms 1000/500/250`。比较 Agent CPU、缺窗、决策变化和首次反应时间。仍按 1 秒决策，没有稳定改善就保留 1000 ms | 12 场，约 1 小时 |
| 真实转换成本，需连续发压与定时动作工具 | 先做 default↔LAVD 两个方向。低、高两档各 3 组成对试验，每组随机排列 A→A 和 A→B。连续运行相同负载，前 30 秒保持 A，动作后比较 5、15、30、60 秒累计达标时间与后台事件数。另用同场景稳定 B 估算过渡额外损失，避免把 B 的长期优势重复计入代价。加载时间单列 | 24 场 × 3 分，约 72 分钟 |
| 跨应用，需独立 HTTP 发压端 | 保留 sysbench，前台换成固定开环 HTTP 服务。先用 default 校准可持续容量 C，固定服务自己的 SLO。按 0.4、0.75、0.95 C 和后台 4/14 线程，四个固定策略及冻结 Agent 各跑 3 轮。记录计划到达、实际发出、完成、超时和端到端 p99。整类服务留出 | 校准 30 分钟，90 场 × 2 分，约 3.5 小时 |

如果盲测和动态结果仍无法超过固定 LAVD，下一笔预算优先用于查明哪些负载需要离开 LAVD，以及错误切换的真实损失。继续增加相同稳态网格的密度放在最后。
