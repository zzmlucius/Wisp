# Wisp 跨时段验证

## 开发结论

在 openEuler 24.03 LTS-SP3、`6.18.66-wisp618`、CPU 0–13 的 schbench + sysbench 归档上，先保留全机压力三指标。对照历史全量训练和按既有 UTC 分界截取后段训练。两种模型使用相同的状态向量、Pair 监督、映射门槛和回放方法，不启用高压越界或校准。

较早的 TestData 用来训练，首晚 `night1.Lz0E9F7Q` 用来检查。全量有 143 个可训练配置，后段有 40 个。两组评估都剔除与历史训练归档重复的 7 个配置，剩下同样的 24 个配置，每个配置重复两轮。表中是[首次允许切换](OUTCOMES.md#逐秒回放到首次允许切换)后按同轮固定策略成绩估计的达标轮数，每列分母均为 48。

| 模型 | 历史训练范围 | default 起步 | LAVD 起步 | Bpfland 起步 | Rusty 起步 |
|---|---|---:|---:|---:|---:|
| Outcome Forest | 全量 | 40 | 25 | 34 | 37 |
| Outcome Forest | 后段 | 40 | 38 | 40 | 40 |
| 联合 XGBoost | 全量 | 37 | 25 | 34 | 38 |
| 联合 XGBoost | 后段 | 40 | 36 | 40 | 40 |

固定 default 达标 17 轮，固定 Rusty 达标 40 轮，逐轮事后最优 42 轮。后段训练从 LAVD 起步改善较明显。Outcome Forest 救回 15 轮、损害 2 轮，联合 XGBoost 救回 13 轮、损害 2 轮。后段训练也缩小了特征覆盖范围，两款模型从 default 起步时整轮没有受支持预测的次数从 2 变成 8，未触发的轮次按保持计分。

分界前后负载组合与测量条件都可能变化。相同配置、相同策略下，首晚相对前段的后台吞吐倍率中位数为 3.05，来自 5 个配置、18 个有成绩的比较。首晚相对后段为 1.00，仅来自 2 个配置、8 个比较。高压越界的 37 个历史首窗全部集中在 14/14 线程，前段 30 个只有 5 个四方完整，后段 7 个只涉及 1 个配置。暂时不能推断造成差异的具体硬件或系统因素。时段分界是本次开发的对照条件，不应照搬为线上过滤规则。

## 单窗与多窗口训练

保持历史后段 40 个配置、480 次运行、1,440 个有向 Pair 和同一映射设置。将每次运行的首窗训练与[三个不重叠窗口](OUTCOMES.md#同一次运行的多窗口训练)对照。三窗组共 1,440 个状态向量，后两次观测结束时间相对首窗的中位数约为 6 和 12 秒。两组都用首晚未见的 24 个配置、两个时段对照，每种起点分母为 48。单窗森林和 XGBoost 重训后的首窗有向预测、首次允许动作文件与原报告逐字节相同。

| 模型 | default 起步 | LAVD 起步 | Bpfland 起步 | Rusty 起步 | 同轮互相推荐的策略对 |
|---|---:|---:|---:|---:|---:|
| Outcome Forest | 40 → 40 | 38 → 38 | 40 → 40 | 40 → 40 | 1 → 0 |
| 联合 XGBoost | 40 → 40 | 36 → 36 | 40 → 40 | 40 → 40 | 0 → 0 |
| 联合 LightGBM | 40 → 40 | 35 → 36 | 40 → 40 | 39 → 41 | 0 → 0 |

箭头左侧为首窗训练，右侧为三窗训练。三种模型从 Rusty 起步时整轮越界保持均从 12 降至 5，新增支持在两个时段分别为 4、3 轮。其他起点整轮越界保持未变。新增支持的 7 轮里没有 Rusty 失败且可由其他策略救回的轮次。LightGBM 的两次 Rusty 改善分别来自两个时段，LAVD 则在第二时段增加 2 轮、丢失 1 轮。14/14 只有 3 个配置共 6 轮，三窗模型各起点均达标 6 轮，样本不足以证明高压泛化。

### 同方向的动作收益误差

只比较同一次运行、同一候选、两组都有预测和实测的方向。各配置等权，前台有 399 个方向，后台有 142 个。前台目标为候选达标指示值减当前达标指示值，后台目标为双方均达标时的吞吐比对数。下表均为 RMSE，越低越好。

| 模型 | 前台单窗 → 三窗 | 后台单窗 → 三窗 |
|---|---:|---:|
| Outcome Forest | 0.4769 → 0.4792 | 0.1159 → 0.0960 |
| 联合 XGBoost | 0.4866 → 0.4910 | 0.0650 → 0.0660 |
| 联合 LightGBM | 0.4872 → 0.4907 | 0.0821 → 0.0717 |

**先保留首窗森林作为开发基线。** 三窗训练扩大了部分观测范围，但三个模型的前台净收益误差均略增。首窗 XGBoost 的后台收益误差最小，三窗 LightGBM 值得用于 Rusty 起步的影子对照。没有一种设置在所有目标上领先。从 default 起步均未超过固定 Rusty 的 40 轮。以上为开发集固定策略回放，仍需独立动态轨迹确认。

### 复现单窗和三窗对照

在仓库根目录使用 Bash，读已有的 TestData 和首晚开发数据集，不需要虚拟机。产物保存到单独的 `windows/` 目录。

```bash
set -e
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
p=Agent/Model/results/.venv/bin/python
run=night1.Lz0E9F7Q
out="Agent/Model/results/$run"
dst="$out/windows"
mkdir -p "$dst"
for model in outcome-forest joint-xgboost joint-lightgbm; do
  for width in 1 3; do
    target="$dst/$model-$width"
    "$p" -m Agent.Model.outcomes.train --model "$model" --features pressure \
      --train-since 20261208T081038 --train-windows "$width" --replay-archive TestData \
      --dataset-dir Agent/Model/results/pairwise/dataset --output-dir "$target" > "$target.log"
    ref=()
    if [[ $width == 3 ]]; then ref=(--reference-dir "$dst/$model-1-forward"); fi
    "$p" -m Agent.Model.outcomes.crosscheck --model-dir "$target" --dataset-dir "$out/dataset" \
      --replay-archive "bench/overnight/$run/queues" "${ref[@]}" --output-dir "$target-forward"
  done
done
```

三窗组 `*-3-forward/validation.json` 中，`paired_scores.gains` 对比同方向的收益误差，`paired_gate` 分起点和时段对照首次允许动作。新增支持与达标改善分开计数。延迟差只比较两个模型选择相同非保持目标的轨迹，后台吞吐差只比较两个选择均达标、吞吐均为正的轨迹。缺测不计成失败。

## 前台达标与后台收益的分开验证

历史后段 40 个配置各有 3 次重复。在 160 个配置与策略组合中，28 个组合的前台达标结果在重复间变化。从 default 起步，首晚原森林可达标 40/48，逐轮事后最优 42/48。错过的两轮所选策略均满足请求 p99 门槛。

| 首晚配置 | 时段 | 选中策略 | 请求 p99 | 实际 RPS | 达标上限 | 同轮达标策略 |
|---|---:|---|---:|---:|---:|---|
| 8/14/350 | 1 | Rusty | 13.776 ms | 357.30 | 357 | LAVD |
| 8/8/800 | 2 | Bpfland | 14.384 ms | 821.07 | 816 | LAVD、Rusty |

两种选择在同配置的另一个时段均能达标。保留 ±2% 的吞吐门槛，比较[训练标签组织和共享后台回归](OUTCOMES.md#联合达标集合与后台收益)。各模型均用首窗、三个全机压力指标和默认映射。历史配置留出、历史整组线程数留出、首晚未见配置分别有 1,311、1,038、399 个前台可评分方向和 513、255、142 个后台可评分方向。每格为前台净收益 RMSE / 后台对数收益 RMSE，越小越好。最后一列依次为 default、LAVD、Bpfland、Rusty 起步的达标轮数。

| 模型 | 配置留出 | 线程组合留出 | 首晚跨时段 | 首晚各起点达标数，分母 48 |
|---|---:|---:|---:|---:|
| outcome-forest | 0.4534 / 0.0996 | 0.5073 / 0.1243 | 0.4769 / 0.1159 | 40 / 38 / 40 / 40 |
| repeat-forest | 0.4516 / 0.0996 | 0.5057 / 0.1243 | 0.4771 / 0.1159 | 40 / 38 / 40 / 40 |
| joint-xgboost | 0.4760 / 0.0918 | 0.5244 / 0.1202 | 0.4866 / 0.0650 | 40 / 36 / 40 / 40 |
| pass-set-forest | 0.4484 / 0.0918 | 0.4992 / 0.1202 | 0.4843 / 0.0650 | 40 / 38 / 40 / 40 |
| forest-xgboost | 0.4534 / 0.0918 | 0.5073 / 0.1202 | 0.4769 / 0.0650 | 40 / 38 / 40 / 40 |

**开发基线保留 outcome-forest，优先对照 forest-xgboost。** 三套评估中逐方向核对，混合模型的前台预测与原森林一致，后台与联合 XGBoost 一致。首晚后台预测误差约下降 44%。默认映射的 90 次首次触发都出于前台救回，三套评估的首次动作文件与原森林逐字节相同。后台预测更准尚未转化成实际吞吐提升。

联合达标集合在首晚的保持与候选 Brier 分数从原森林的 0.1089、0.1382 改善到 0.0953、0.1341，首次触发从 90 次降至 87 次。但其跨时段前台收益误差略高，整组线程数留出从 default 起步为 91/120，原森林为 94/120。按重复汇总的森林也没有增加首晚达标轮数。

仅在[前台容差 0.02 的影子对照](#后台提速与前台风险)中，混合模型额外触发 14 次，10 次后台比原选择快 5% 以上，未见前台丢失。首晚两个时段的 14/14/1050 都会由 default 推荐 Rusty，14/4/1050 都会由 Rusty 推荐 default。默认零容差时后者均保持 Rusty。两组来自独立固定策略运行，实际能否返回及扣除切换代价后的收益由[回切开发轨迹](../../../Tests/STAGED.md#回切开发轨迹)验证。这些配置参与过开发，不能用作盲测。

### 复现分组对照

先按上节准备单窗森林的跨时段参考结果。以下命令使用本地开发归档。

```bash
set -e
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
p=Agent/Model/results/.venv/bin/python
out=Agent/Model/results/night1.Lz0E9F7Q
dst="$out/grouped-frontend"
mkdir -p "$dst"
for model in outcome-forest repeat-forest joint-xgboost pass-set-forest forest-xgboost; do
  target="$dst/$model"
  "$p" -m Agent.Model.outcomes.train --model "$model" --features pressure \
    --train-since 20261208T081038 --train-windows 1 --group-checks threads \
    --dataset-dir Agent/Model/results/pairwise/dataset --replay-archive TestData \
    --output-dir "$target" > "$target.log"
  "$p" -m Agent.Model.outcomes.crosscheck --model-dir "$target" --dataset-dir "$out/dataset" \
    --replay-archive bench/overnight/night1.Lz0E9F7Q/queues \
    --reference-dir "$out/windows/outcome-forest-1-forward" --output-dir "$target-forward" --mapping-study
done
```

## 细测首段的性能漂移

在 Fedora 仓库根目录用 `Agent/Model/results/.venv/bin/python -m Tests.review_refine next.j2keth9y` 复核。原始归档来自 `night1.Lz0E9F7Q` 和 `next.j2keth9y`。两轮采用相同的 Wisp 内核、CPU 0–13、负载程序哈希和重叠点配置 ID。细测只完成第一个时段，共 32 次，其中 8 次纯后台、24 次混跑。

**在队列内前后稳定，跨队列的计算能力相差近三倍。** 每批先取四种策略纯后台事件数除以各自 CPU 秒的中位数，再对同一测试的各批取中位数。首晚四批为 2659.4，细测两批为 901.7，后者只有前者的 33.9%。两次运行中，8 线程纯后台每 30 秒都获得约 239 CPU 秒。归档没有同步记录 Fedora 的供电状态、实际频率或其他任务，无法确定宿主侧原因。

只有 1/6 个混合点四方都有成绩。8 次缺测全部来自 schbench 超过 1.5 秒额外计时预算，涉及 default 5 次、Rusty 2 次、Bpfland 1 次。16 次有成绩的混跑都能生成压力窗口，但请求 p99 全部超过 30 ms，其中 12 次还不满足 RPS 容差。唯一四方可比点为 14/14/1800。

| 当前调度器 | 首晚 RPS → 细测 RPS | 首晚 p99 → 细测 p99（ms） | 首晚 CPU PSI → 细测 CPU PSI（%） |
|---|---:|---:|---:|
| default | 1411.4 → 742.3 | 38.93 → 82.30 | 73.9 → 98.5 |
| LAVD | 1829.3 → 1426.2 | 13.92 → 58.05 | 38.5 → 67.5 |
| Bpfland | 1793.7 → 717.9 | 29.98 → 70.02 | 67.4 → 85.9 |
| Rusty | 1802.9 → 1031.5 | 17.09 → 46.40 | 41.0 → 70.4 |

首晚列为两个粗测时段的中位数，不能用中位数重判原始达标次数。CPU PSI 先在每次运行内对有效的五秒滚动窗口取中位数。两轮的 CPU 利用率均接近 100%，单用利用率难以区分压力。保留 PSI 和每 CPU 可运行任务数。纯后台速度只用于实验分层，不能把后台成绩或未来窗口送入在线模型。

本次中止数据仅供诊断，不参与训练和排名。若研究稳定的低容量环境，应单独建立开发基线，先找出仍有策略达标、策略之间存在分歧的负载区域，再做细测。

### 默认策略复测与宿主频率

默认调度器的 8 线程纯后台预检 `capacity.7n1c23w9` 再次复现了容量下降。以下取自终端回执，尚未读取此次预检的原始日志。此处首晚基准只含 default，区别于上文四策略中位数。

| 指标 | 首晚 | 复测 | 倍率 |
|---|---:|---:|---:|
| 每 CPU 秒事件数 | 2677.5 | 911.0 | 0.340 |
| 每秒事件数 | 21349.7 | 7267.3 | 0.340 |
| 两项相除估算的平均占用核数 | 7.97 | 7.98 | 约 1 |

8 个线程取得的 CPU 时间相近，每单位 CPU 时间完成的工作量大幅下降。这个现象在没有 Agent、没有切换 SCX、没有 schbench 的条件下也能复现。首晚四份与细测两份 default 对照的 `back.log` 显示，首秒吞吐中位数分别约为 19948 和 11936 事件/秒。逐次取第 3 秒后各秒吞吐的中位数，再跨运行取中位数，分别为 21401 和 7076。细测首秒已经较低，持续运行后差距进一步扩大。

Fedora 上的独立 6 秒排查使用相同线程数和素数上限。8 个忙核的频率快照约在第 1 秒从 4.6/4.0 GHz 降至 2.3/1.7 GHz 并维持，sysbench 从首秒约 12819 降到每秒约 6160，CPU 包温度从约 65–66°C 降至 51–53°C。当时宿主接电充电，tuned 为 balanced。Boxes 使用 KVM、host-passthrough，14 个 vCPU 均可在宿主 0–13 上运行。检查时 QEMU 及上级 cgroup 没有 CPU 配额限制或节流记录。

**目前最有证据的线索是宿主持续负载下降频。** 宿主短测与来宾预检分开执行，sysbench 二进制也不同。不能把 66% 的差距全部归因于降频，尚未确认触发策略。下次[容量预检](../../../Tests/STAGED.md#跨时段容量检查)将同步保留两端记录。复测和首晚不具备可比性，暂缓沿用首晚负载继续加测，保留原始质量阈值。

## 映射参数的单项对照

对两款历史后段压力模型分别复用首晚 24 个未见配置的两个时段。每个起始策略有 48 轮，四个起点共享同轮的固定策略成绩。每个有效窗口只给对照组打一次分，各参数组从独立的映射状态开始，依次处理窗口，缺窗会清空确认。每组只记录第一次允许离开当前策略的时刻，未触发则保持。默认配置的两份 `heldout_gate.csv` 与加入对照前逐字节一致。

表中“触发”是四个起点合计 192 条轨迹中首次允许切换的条数。“新增/丢失”仅比较同一条轨迹相对默认映射的前台达标变化。四个起点相互关联，不能当作 192 轮独立实验。

| 单项改动 | 森林触发 | 森林新增/丢失 | 联合 XGBoost 触发 | 联合 XGBoost 新增/丢失 |
|---|---:|---:|---:|---:|
| 默认 0.4、2 次、0.10、5% | 90 | — | 80 | — |
| EMA 系数 0.2 | 88 | 0/0 | 80 | 0/0 |
| EMA 系数 1 | 91 | 0/0 | 81 | 1/0 |
| 确认 1 次 | 91 | 0/0 | 84 | 2/0 |
| 确认 3 次 | 88 | 0/0 | 78 | 0/0 |
| 前台净收益门槛 0.05 | 98 | 0/0 | 86 | 2/0 |
| 前台净收益门槛 0.15 | 84 | 0/0 | 74 | 0/3 |
| 后台净收益门槛 3% 或 8% | 90 | 0/0 | 80 | 0/0 |

只比较两组均触发且目标相同的轨迹，确认 1 次和 3 次分别使首次允许切换的时间中位数提前和推后约 1 秒。森林将前台门槛提高到 0.15 可以少触发 6 次，且未丢失达标轮。相同改动让联合 XGBoost 丢失 3 轮。联合 XGBoost 减至一次确认或降低前台门槛时，新增达标都来自第二时段 LAVD 起步的 14/8/1800 和 4/14/800。保留现有默认值，待动态开发轨迹验证。固定策略日志假设已满足驻留，无法估计真实切换代价、回切表现或最佳驻留时间。

**后台机会主要受前台约束影响。** 从完整轮次中事后找出当前与候选前台均达标、候选后台快 5% 以上的方向，共 31 个起点、44 个候选方向。按默认映射在首个有效窗口的实际判定顺序统计，每个方向只归入首个匹配项。

| 模型 | 损害风险超限 | 前台净收益为负 | 共同达标分数不足 | 进入前台救回分支 | 进入后台收益比较 |
|---|---:|---:|---:|---:|---:|
| Outcome Forest | 14 | 23 | 1 | 6 | 0 |
| 联合 XGBoost | 9 | 28 | 2 | 5 | 0 |

在完整时间线的首次允许动作中，默认映射分别选中了其中 5 和 4 个方向，均由前台救回触发。降低后台阈值无法绕过前台约束。事后的候选成绩只用于评估。

### 后台提速与前台风险

基于上述发现，另做两组探索性回放。仅在后台分支允许前台净收益估计低至 −0.02 或 −0.05，仍要求损害风险不超过 0.10、共同达标分数至少 0.80、有足够配置支持、后台净收益超过 5%，并连续确认两次。这里的分数容差不代表能保证实际损失上限。两款模型均未重训。

| 模型 | 前台容差 | 额外触发 | 比原选择后台快 5% 以上 | 比原选择后台慢 5% 以上 | 丢失前台达标 | 同轮互相推荐的策略对 |
|---|---:|---:|---:|---:|---:|---:|
| Outcome Forest | 0.02 | 10 | 6 | 0 | 0 | 1 → 1 |
| Outcome Forest | 0.05 | 14 | 10 | 0 | 0 | 1 → 2 |
| 联合 XGBoost | 0.02 | 2 | 2 | 0 | 0 | 0 → 0 |
| 联合 XGBoost | 0.05 | 22 | 18 | 0 | 0 | 0 → 1 |

5 个百分点容差下，森林的 10 条改善在两个时段各占 5 条，联合 XGBoost 的 18 条各占 9 条。两者额外触发仅涉及 4 和 6 个不同配置，主要来自 SCX 起步后返回 default。**从 default 起步没有新增提速。** 固定策略成绩未扣除切换期间的损失，少量配置反复出现，无法据此推断线上收益。

`reciprocal_pairs` 在相同配置、批次和轮次内查找两个独立起点分别建议 A→B 和 B→A 的记录。容差 0.05 时两款模型都新增了一对 default 与 Bpfland 的反向建议，分别位于第二时段 14/4/1050 和 14/4/1800。这是潜在往返风险，实际是否频繁切换需要连续负载验证。**线上默认容差保持 0**，0.02 留作影子对照。

复用下节已生成的模型和开发集，可单独执行以下离线回放。输出的 `mapping_study.csv` 逐条给出基线与变体的目标、达标和首次允许时间。`mapping_study.json` 按起点和时段给出配对比较，另列触发原因、首窗后台机会的去向及互相推荐的记录。缺测不计成失败，后台差只统计两种选择均达标且吞吐为正的配对。

```bash
set -e
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
run=night1.Lz0E9F7Q
out="Agent/Model/results/$run"
for model in recent-pressure-outcome-forest recent-pressure-joint-xgboost; do
  Agent/Model/results/.venv/bin/python -m Agent.Model.outcomes.crosscheck \
    --model-dir "$out/activity/$model" --dataset-dir "$out/dataset" \
    --replay-archive "bench/overnight/$run/queues" --output-dir "$out/mapping/$model" --mapping-study
done
```

## 复现

在仓库根目录用 Bash，沿用[双时段开发数据](OUTCOMES.md#双时段开发数据)的 Python 环境和两份已审计的数据集。默认只读开发归档，不启动负载。以下命令使用已有的高压模型复查历史误差。若未运行过[校准实验](OUTCOMES.md#概率校准与时段检查)，可以去掉 `--tail-model` 参数，仍可对照相同配置和相近压力。

```bash
set -e
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
run=night1.Lz0E9F7Q
queues="bench/overnight/$run/queues"
out="Agent/Model/results/$run"
old=Agent/Model/results/pairwise/dataset
base="$out/activity"
split=20261208T081038
mkdir -p "$base"
python3 -m Agent.Model.outcomes.drift --history "$old" --dataset-dir "$out/dataset" \
  --period-split "$split" --output-dir "$base/drift" --tail-model "$out/calibration/joint-xgboost"

for model in joint-xgboost outcome-forest; do
  for features in pressure events activity; do
    for era in all recent; do
      scope=()
      ref=()
      if [[ $era == recent ]]; then
        scope=(--train-since "$split")
        ref=(--reference-dir "$base/all-pressure-$model-forward")
      fi
      if [[ $features != pressure ]]; then
        ref=(--reference-dir "$base/$era-pressure-$model-forward")
      fi
      dest="$base/$era-$features-$model"
      python3 -m Agent.Model.outcomes.train --model "$model" --features "$features" \
        --dataset-dir "$old" "${scope[@]}" --output-dir "$dest" >"$dest.log"
      python3 -m Agent.Model.outcomes.crosscheck --model-dir "$dest" --dataset-dir "$out/dataset" \
        --replay-archive "$queues" "${ref[@]}" --output-dir "$dest-forward"
    done
    dest="$base/night-$features-$model"
    python3 -m Agent.Model.outcomes.train --model "$model" --features "$features" \
      --dataset-dir "$out/dataset" --group-checks block threads --replay-archive "$queues" \
      --output-dir "$dest" >"$dest.log"
  done
done
```

## 结果口径

- [时段诊断](../outcomes/drift.py)输出 `periods.csv`、`profiles.csv`、`matched.csv` 和 `summary.json`。按采集队列、线程组合、当前策略统计技术失败。性能统计只使用有成绩的轮次，空值表示未知。高压分支按分界两侧分别列出当前策略、达标分数误差和目标缺测。反向回放只用于诊断。
- 先保留同配置重复，再对其余配置做相近压力匹配。要求当前策略和前后台线程数一致。比较各配置有效首窗的三项中位数，CPU 使用率和 CPU PSI 各差至多 5 个百分点，每 CPU 可运行任务数差至多 0.15。按最大相对偏差从小到大贪心匹配，每个时段和起点内不重复使用配置。这些容差只用于探索。相近压力仍可能对应不同 RPS，不能替代相同配置对照。
- [训练](../outcomes/train.py)的 `--train-since` 仅接受有 UTC 时间前缀的历史队列，包含分界点。截取后再做分组验证、拟合、校准和回放。保留完整训练归档的可训练配置 ID 用于排除重叠。该参数不能与双向分段验证 `--period-split` 混用。队列时间、线程数、目标 RPS、实测 p99 和后台吞吐均不进入状态向量。
- `--features pressure` 使用 CPU 使用率、每 CPU 可运行任务数、CPU PSI。`events` 再加入上下文切换和唤醒速率。`activity` 在 `events` 上增加唤醒延迟 p95。后两种需要 Collector 的调度探针，当前使用 1 秒采样，沿用 5 秒窗口。不支持额外探针或观测越界时不填零。
- [跨归档验证](../outcomes/crosscheck.py)的 `--reference-dir` 指向已完成的一组验证。检查运行、配置、当前策略、候选及两侧实测标签一致后，`validation.json → paired_scores` 仅对共同可预测的首窗方向计算配置等权的 Brier 分数。分数越低越好。另看 `first_action` 下的 `fully_unsupported`、`rescues`、`harms` 与 `vs_fixed`。评分覆盖与策略达标率是不同指标。

所有结果均来自开发集。后段训练、特征选择和匹配容差还需要独立验证。冻结前不使用 `holdout` 或 `transfer` 调参。
