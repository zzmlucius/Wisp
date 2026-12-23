# Wisp 分组结果模型与策略映射

面向 openEuler 24.03 LTS SP3、6.18.66-wisp618。建议保留成对森林作为对照，先让新模型在影子模式记录建议。现有数据是固定调度器的独立运行，只能比较同轮结果，无法估计真实切换代价或证明线上收益。

[联合预测、LightGBM / XGBoost 训练、采样间隔与切换代价](JOINT.md)

[跨时段诊断、训练范围和调度活动特征对照](DRIFT.md)

## 双时段开发数据

使用已取回的 `pilot` 和 `coarse` 队列。以下命令在仓库根目录执行，需要 [requirements-boost.txt](../requirements-boost.txt) 中的依赖。替换首行的归档名即可复用。所有训练产物留在 Git 忽略的 `results/` 下，已有线上模型不变。

```sh
run=night1.Lz0E9F7Q
queues="bench/overnight/$run/queues"
out="Agent/Model/results/$run"
python3 -m Agent.Model.pairwise.prepare_pairwise --results-dir "$queues" \
  --output-dir "$out/dataset"
python3 -m Agent.Model.outcomes.pairwise_baseline --dataset-dir "$out/dataset" \
  --output-dir "$out/pairwise-s"
for model in outcome-forest joint-forest joint-lightgbm joint-xgboost pressure-lookup
do
  python3 -m Agent.Model.outcomes.train --model "$model" --dataset-dir "$out/dataset" \
    --group-checks block threads --replay-archive "$queues" \
    --output-dir "$out/$model" >"$out/$model.log" || break
done
```

### 如何读验证结果

每个模型的 `validation.json` 顶层是按配置留出的首窗评分。另有两种独立验证，原始运行先分组，同一轮的所有调度器及有向 Pair 始终同折。每折单独拟合模型、特征范围和支持度。最终导出的模型在全部开发数据上重训。训练入口拒绝使用命名为 `holdout-block-N` 或 `transfer-block-N` 的盲测队列。

- `block_check` 将同编号的 pilot、coarse、refine 放在一起，轮流留出整个时段。查看 `matched.folds` 比较各时段都有四方成绩和起点窗口的相同配置。双向留出包含用后期预测早期，单看向未来的效果请看最后一折。
- `threads_check` 留出整个前后台线程组合，同组合的所有 RPS、重复时段与细测邻点一起留出。
- `pairwise-s/validation_config.json` 和 `validation_threads.json` 用原成对森林 S 的完整全机指标重训，比较相同留出轮次的首窗推荐。S 需要同配置至少两张同向票。双时段中只留一个时段训练时票数不足，不能借用另一时段的票，所以不报 S 的跨时段成绩。
- 各起点的 `after`、`fixed` 和 `oracle` 分别给出推荐、各固定策略和事后逐轮最优的达标率。三者使用相同的完整轮次，先在配置内取平均，再对配置等权。次数按轮统计。比较 `rescues / recoverable` 和 `harms / at_risk` 时，分母为零表示没有这种机会。
- `vs_fixed` 分别统计相对各固定策略的救回和损害，并比较两者都达标、后台吞吐为正时的吞吐变化。保持同一策略计为零变化。`directions` 以方向列出预测减实测的偏差、RMSE 和同一批有预测样本上的零收益 RMSE。后台误差使用对数倍率。每个方向的支持量可能不同。
- `absolute_scores` 按分数来源列出当前策略和候选策略的达标分数偏差、Brier 分数。偏差为预测减实测，Brier 分数为预测与 0/1 结果的均方差，越低越好。两者取相同的有预测且有实测的有向 Pair，在配置内平均后对配置等权。部分方向缺测时其余可比方向仍参与。联合模型的保持分数会在同窗多个方向复用，Pair 数不代表独立样本量。
- `heldout*.csv` 记录每轮建议，`heldout_actions*.csv` 记录各方向预测和实测收益。后缀 `_block`、`_threads` 对应两种留出。历史队列可继续单独用 `--period-split`，它要求配置不跨时段。

### 逐秒回放到首次允许切换

`--replay-archive` 指向制作数据集的原始队列，省略时只比较首窗。回放先核对归档首窗和审计表，再把每个留出运行的连续 5 秒窗口交给线上同一个 Gate，按秒推进。每轮假设当前策略已满足驻留时间。缺窗会中断确认。第一次允许切换后停止，未触发时按保持计分。用同轮固定策略的整场成绩评价目标，无需拼接切换后的虚构轨迹。

查看 `first_action` 及 `heldout_gate*.csv`。`outside_counts` 按指标记录决策前越界的窗口数，同一窗口可能有多项越界。`median_first_ready_s` 只统计触发的轮次，从前后台共同运行开始计到窗口结束。它不包括推理、内核加载及稳定等待。该方法能比较确认次数和滤波，不能标定真实驻留时间、切换代价、回切成功率或端到端收益。首窗与逐秒回放拥有不同数量的决策机会，比较单一参数要在同一回放模式下使用不同的 `--mapping` 文件和输出目录。

### 同一次运行的多窗口训练

训练默认只取已审计的首窗。提供 `--replay-archive` 后，可用 `--train-windows 3` 在每次运行中最多取三个 5 秒窗口。第一个仍使用审计表，后续依次取实际读数区间与前一窗不重叠的最早有效窗口。缺窗跳过，短轨迹不补齐。调度器编码、状态向量长度和推理接口不变。具体结果和复现命令见[跨时段对照](DRIFT.md#单窗与多窗口训练)。

- 先划分运行，再在各训练折内展开窗口。每个窗口仍只包含当前策略下的观测。相同运行的所有窗口共享同轮候选成绩与缺测掩码，窗口数不增加独立配置数或方向支持度。运行有 k 个窗口时每个窗口分得该次运行 1/k 的训练权重。检索模型先求运行内中位数，再按配置汇总。
- 分组校准的内层拟合也只展开训练侧，校准评分、高压统计和首窗评估仍按每次运行一个首窗计算。时间序列回放保持逐秒评分和同样的映射设置。多窗口产物的 `training_windows.csv` 记录窗口区间、顺序及权重，`model_metadata.json` 分列原始运行数与窗口数。
- 每次运行只有整场 SLO 和后台进度。用同一标签监督多个窗口适合当前固定负载队列，不能给变化轨迹中的每个阶段套上整场成绩。

### 联合达标集合与后台收益

保留原始状态向量和同轮有向 Pair。[三组对照](DRIFT.md#前台达标与后台收益的分开验证)共用原评测口径。均在训练折内构造监督，不改变线上采集列。

- `repeat-forest` 对同配置、时段、批次、起点、起点达标状态及候选均相同的历史重复求达标频率。每次运行只投一票。缺测候选不参加该组统计。此项检查硬标签波动的影响。
- [`pass-set-forest`](../outcomes/pass_set.py) 从当前状态预测整轮达标组合的分布。按 default、LAVD、Bpfland、Rusty 排序，`-+?+` 表示 default 失败、LAVD 和 Rusty 达标、Bpfland 缺测。先从当前策略已知的概率质量求保持分数，再在当前达标与失败两种条件下分别计算候选失败率和达标率。候选未知的质量从对应分母剔除。必要分支没有观测支持时弃权。所有候选共享同一个保持分数。
- `forest-xgboost` 沿用 `outcome-forest` 的各候选前台森林，只替换后台回归。它和 `pass-set-forest`、`joint-xgboost` 共用同一套 XGBoost 训练方法。只用双方均达标且吞吐为正的 Pair 训练后台对数收益，输入为起点状态与候选身份。未测方向不补预测。三者都需要 [XGBoost 依赖](../requirements-boost.txt)。

### 高压越界实验

默认继续越界保持。`--pressure-tail` 只对全机三项压力特征生效，建议先用于离线和影子比较。它在同一份模型产物内保存[高压统计](../outcomes/pressure_tail.py)。原模型在训练范围内给出预测。仅在 CPU PSI 超过当前调度器的训练上界时，才会检查高压统计。

1. 每折按当前调度器分别统计。按各配置的 PSI 中位数取最高四分之一，保留边界平局。要求每 CPU 可运行任务数至少为 1，CPU 使用率和可运行任务数不低于这组配置中各自中位数的最小值。每项指标最多向上超出一个训练极差，百分数不能超过 100。仅 CPU 使用率越界、较低压力越界或证据缺失仍保持。
2. 方向在训练折须见过当前策略达标、未达标两类对照。高压组内至少三个配置有救回记录，任何已知损害均否决该方向，包括某个其他候选缺测的轮次。正向统计只取四方完整的轮次，在配置内先平均。同窗各候选共享保持分数。
3. 双方达标、双方失败、救回、损害四种结果各加 0.5 个伪计数。逐一移除一个支持配置后，取最小的平滑前台收益 `front_floor`，映射层再扣切换成本。它只能表明对单个配置的敏感度，不能给出未来收益保证。高压分支不预测后台提速。切回常规模型或进入高压分支时，EMA 与连续确认均重置。日志中的 `estimate_source` 标记分数来源。

沿用上文的 `out`、`queues` 和已审计的历史数据集。下例只读原始数据，在独立目录训练。第二条命令加载已保存的模型和映射参数，在另一个开发归档中排除训练配置，环境、观测契约或配置清单不满足时拒绝评估。两个归档存在时间顺序，使用新模型回放旧数据只能检验跨归档差异。

```sh
for model in joint-xgboost outcome-forest
do
  dest="$out/pressure-tail/$model"
  python3 -m Agent.Model.outcomes.train --model "$model" --dataset-dir "$out/dataset" \
    --pressure-tail --group-checks block threads --replay-archive "$queues" \
    --output-dir "$dest" || break
  python3 -m Agent.Model.outcomes.crosscheck --model-dir "$dest" \
    --dataset-dir Agent/Model/results/pairwise/dataset --replay-archive TestData \
    --output-dir "$out/pressure-tail/history-$model" || break
done
```

`first_action.<起点>.vs_strict` 用同一批模型分数重放原先的越界保持规则。原规则会继续观察直到首次允许切换或本轮结束。`tail_switches` 是高压建议次数，`changed` 只计最终目标不同的轮次，`rescued` 和 `harmed` 比较新旧目标的达标情况。单看 `tail_switches` 会把仅提前切到相同目标的轮次也算进去。`incomplete` 单列四方不完整且目标改变的轮次，其中 `unknown` 表示至少一个目标缺成绩。

### 概率校准与时段检查

`--calibrate` 是可选的离线训练实验，默认关闭，可以独立于 `--pressure-tail` 使用。现有状态向量、同轮 Pair 标签与后台吞吐回归保持不变。目标是让保持与候选的达标分数更接近实际达标率。每次训练只使用本折训练集，留出集仅用于评分。

1. [校准器](../outcomes/calibration.py)将训练配置分成最多三组，按时间将采集时段切成前后两组。预测一个交叉分组前，同时排除相同配置组和相同时段组。pilot、coarse、refine 的同编号 block 合为一个时段。只有一个时段时只能隔离配置，检查 `training_periods` 可识别这种情况。没有可用训练样本的内折跳过。
2. 常规模型与高压分支分别拟合单调变换 `f(p) = a·p + b`，其中 `a ≥ 0`、`b ≥ 0`、`a+b ≤ 1`。以保持和候选两侧 Brier 分数的均值为目标。每个配置等权，配置内各时段等权，时段内的可比方向等权。增加总权重相当于一个配置的两个端点，约束分数靠近原值。
3. 救回、损害、保守前台收益均乘以 `a`，共同达标变为 `a·both_pass + b`，剩余概率归共同失败。保持与候选使用同一变换，净前台收益在扣成本前缩放为原来的 `a` 倍。未支持方向始终缺测。映射层同时检查原始损害风险，校准不能让原本被风险门槛否决的方向过关。
4. 每个来源至少需要三个独立配置。每个训练时段的保持、候选 Brier 都不得变差，否则该来源沿用原分数。检查使用内折留出预测的汇总统计。阈值与检查规则是开发期选择，仍需独立验证。模型的 `model_metadata.json → calibration` 和验证报告的 `calibration_by_fold` 记录拟合方案 `proposed`、实际采用值 `sources`、判定 `selection` 与训练统计 `reference`。`accepted` 也可能对应原样保留的系数。

沿用上文的 `out`、`queues`。历史归档需先按下节生成数据集。下例同时复现两种训练方向和历史分段实验。使用相同的依赖和映射参数，结果分目录保存。

~~~sh
set -e
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
base="$out/calibration"
old=Agent/Model/results/pairwise/dataset
split=20261208T081038
mkdir -p "$base"
for model in joint-xgboost outcome-forest
do
  python3 -m Agent.Model.outcomes.train --model "$model" --dataset-dir "$out/dataset" \
    --calibrate --pressure-tail --group-checks block threads --replay-archive "$queues" \
    --output-dir "$base/$model" >"$base/$model.log"
  python3 -m Agent.Model.outcomes.crosscheck --model-dir "$base/$model" \
    --dataset-dir "$old" --replay-archive TestData --output-dir "$base/history-$model"
  python3 -m Agent.Model.outcomes.crosscheck --model-dir "$base/$model" \
    --dataset-dir "$old" --replay-archive TestData --calibration-before "$split" \
    --output-dir "$base/temporal-$model"
  python3 -m Agent.Model.outcomes.train --model "$model" --dataset-dir "$old" \
    --calibrate --pressure-tail --period-split "$split" --group-checks threads \
    --replay-archive TestData --output-dir "$base/earlier-$model" >"$base/earlier-$model.log"
  python3 -m Agent.Model.outcomes.crosscheck --model-dir "$base/earlier-$model" \
    --dataset-dir "$out/dataset" --replay-archive "$queues" --output-dir "$base/forward-$model"
done
~~~

- `validation.json` 中的 `absolute_scores` 与 `raw_absolute_scores` 在相同的可比方向上分别评价校准后与校准前的首窗分数。`by_source` 分来源记录窗口、完整轮次、目标缺测、救回与损害。救回和损害相对起点，只计四方完整的轮次。`first_action.by_source` 按首次允许的动作来源分组，未触发记为 `hold`。
- `first_action.<起点>.vs_uncalibrated` 在同一条轨迹上用两个独立的 Gate 比较校准与原分数。两侧高压规则保持一致。`heldout_gate*.csv` 同时保存原分数对应的目标和触发时间。
- `forward-*` 用较早的历史归档训练，向后验证首晚未见配置。`history-*` 方向相反。`temporal-*` 额外指定 `--calibration-before`，先排除模型训练配置，再用 UTC 分界前的数据拟合新系数，跨界配置只保留后段用于评估。新系数须在原模型训练时段内通过同样的检查，比较基准为模型当前采用值。检查后才评价后段。该选项只适用于带 UTC 队列名的归档，不改写保存的模型。
- 跨归档时，若训练中有系数被拒绝，或显式使用了 `--calibration-before`，`unguarded` 和 `heldout*_direct.csv` 另外给出直接套用拟合系数的结果。指定时间分界时，直接对照使用分界前拟合的方案，见 `temporal_calibration`。这些开发集结果只能用于诊断，不能作为盲测成绩。

## 复用现有数据

在仓库根目录使用已安装 [requirements.txt](../requirements.txt) 的 Python。已有 `Agent/Model/results/pairwise/dataset` 时，直接运行后两条命令。第一条只读取本地归档。所有命令都不启动负载。

```sh
python3 -m Agent.Model.pairwise.prepare_pairwise --results-dir TestData \
  --output-dir Agent/Model/results/pairwise/dataset
python3 -m Agent.Model.outcomes.train --model outcome-forest \
  --period-split 20261208T081038 --output-dir Agent/Model/results/outcomes/outcome-forest
python3 -m Agent.Model.outcomes.train --model pressure-lookup \
  --period-split 20261208T081038 --output-dir Agent/Model/results/outcomes/pressure-lookup
```

默认使用全机 CPU 使用率、每 CPU 可运行任务数、全机 CPU PSI some 和当前调度器编码。森林支持 `--features full` 复用完整指标。另选输出目录可保留两种产物。`--view cgroup` 在压力特征上加入前后台各自的 CPU 用量和 PSI，适合已有两组 cgroup 的场景。独立 Agent 没有这种分组，会拒绝该模型。

[数据组织](../outcomes/dataset.py)按 `config_id + batch_id + round` 对齐混合负载。默认取当前策略的首个合格窗口，也支持[多窗口训练](#同一次运行的多窗口训练)。其他运行只提供同轮监督。合格的零值、平局、全失败及多方达标均保留。技术失败和缺失成绩只屏蔽对应候选。纯前台和纯后台没有混入。门槛沿用原始配置，前台须同时满足 RPS 容差和 p99 上限。

| 当前 A | 候选 B | 本轮监督 |
| --- | --- | --- |
| 未达标 | 达标 | `rescue=1` |
| 达标 | 未达标 | `harm=1` |
| 达标 | 达标 | `both_pass=1`，两侧吞吐均为正时附加 `log(events_B/events_A)` |
| 未达标 | 未达标 | 三项均为 0，后台收益留空 |

[模型](../outcomes/models.py)对每个受支持的候选给出这三个事件的估计值和有条件的后台收益。保持当前策略的相对收益为 0。事件分数未经线上校准。

- **outcome-forest** 对每个目标分别拟合多输出森林和条件吞吐森林。每个训练任务内配置等权。支持量为当前方向有对照的不同训练配置数。
- **pressure-lookup** 以当前策略下各配置的重复观测中位数作为代表，按归一化绝对距离取最近五个配置。百分数除以 100，消耗核数除以训练 CPU 数。先在配置内平均，再对有对照的配置等权平均。支持量只计入选中的不同配置。
- 每折仅用训练配置建立模型、检索库和分策略的输入范围。默认任一使用的指标超出训练最小值至最大值，或当前策略从未见过，整窗弃权。范围内仍可能发生分布漂移。

## 从评分到切换

[在线循环](../Switcher/online.py)每秒取最近五个约 1 秒的模型样本。成对模型和新模型通过 `score_actions(current_policy, samples, bounds=...)` 返回 [ScoredWindow](../scoring.py)。既有 `predict_policy` 仍可用于单窗口回放，旧四分类模型继续返回策略名。只有主模型的结果能到达[执行器](../Switcher/switcher.py)。

[映射层](../Switcher/mapping.py)使用单调时钟。下列参数是实验初值，可通过 `--mapping 文件路径` 传入 JSON 对象覆盖部分字段。

| 设置 | 默认 | 含义 |
| --- | ---: | --- |
| `alpha` | 0.4 | 指数平滑给当前值的权重，1 表示关闭平滑 |
| `confirmations` | 2 | 连续选择同一目标所需的新鲜窗口数，正整数。1 表示单窗确认 |
| `residence_s` | 30 | 从切换稳定确认起算。首次从 default 决策免等待 |
| `pair_threshold` | 0.65 | 成对胜分唯一最高且严格超过门槛 |
| `min_configs` | 3 | 新模型各方向、条件收益分别检查配置支持量 |
| `max_harm` | 0.10 | 破坏前台达标的事件分数上限，原始值超限立即否决 |
| `front_margin` | 0.10 | 优先选择前台净收益唯一最高且严格超过门槛的候选 |
| `min_both_pass` | 0.80 | 无前台改善候选时，要求双方达标分数足够高 |
| `back_front_tolerance` | 0 | 仅后台分支使用。默认要求前台净收益非负。实验值允许前台净收益最低为该数的负值，仍须通过原有风险、共同达标、支持度和后台净收益检查。不得超过 `max_harm`，详见[离线对照](DRIFT.md#映射参数的单项对照) |
| `min_gain` | 0.05 | 再要求条件后台净收益严格超过门槛，选唯一最高者 |
| `horizon_s` | 30 | 用于摊销一次切换损失的预计有效秒数 |
| `switch_costs` | 空表 | 可按方向提供前后台等效损失秒数，见[配置示例](JOINT.md#收益与切换代价) |

平局、无支持或改善不足时保持。失效的候选不继承旧分数。相邻窗口末端间隔须在 0.5 至 1.5 秒内。正常情况下相邻窗口共享四条采样。目标改变时重新计数，保持时清零。重复窗口、缺口、无效输入和策略期变化都会清空平滑及确认状态。驻留期持续评分，到期时仍需新鲜证据。执行前复核内核，窗口超过 1.5 秒即失效。失败后沿用现有的默认策略恢复和停止流程。

## 影子运行

先在 Wisp 来宾构建 Collector 和探针，使用已委派的普通用户。仅加载可信本地训练产物。下例启动真实采集，需要采集权限，观察期间不会变更调度器。成对森林的重建方法见[成对训练说明](PAIRWISE.md)。

```sh
python3 -m Agent.main observe --seconds 90 \
  --model Agent/Model/results/pairwise/evaluation/models/random-forest \
  --shadow-model Agent/Model/results/outcomes/outcome-forest \
  --shadow-model Agent/Model/results/outcomes/pressure-lookup
```

输出目录中的 `run.json` 记录模型目录和映射设置。`decisions.jsonl` 中 `raw` 是原始估计，`filtered` 是进入选择规则的值。成对模型的 `scores` 是候选胜分，新模型的 `scores` 是候选达标分数。查看 `reason`、`action` 和 `shadows` 可区分保持、确认、冷却和影子建议。观察模式的 `would_switch` 可以连续出现，不能把它累计为真实切换次数。

独立 Agent 的自动模式仍要求 `--config` 和 `--allow-switch`。新主模型的训练内核版本和 CPU 集合必须匹配。原成对产物缺少这两项元数据。当前没有实时应用反馈，无法据此保证业务达标或做业务回退。

要让两个压力模型同时观察 schbench 和 sysbench，先将可信模型复制到 Wisp 来宾的对应目录。用具备 cgroup 委派权限、已安装模型依赖的普通用户在仓库根目录运行。下例启动真实负载并保持默认调度器。每个 RPS 阶段重新启动负载，清空窗口及连续确认状态。

```sh
m=Agent/Model/results/night1.Lz0E9F7Q/activity
python3 -m Agent.Model.Switcher.online_demo observe \
  --config Bench/Mixbench/mixtest.vm.json --rps 300 1400 300 \
  --model "$m/recent-pressure-outcome-forest" \
  --shadow-model "$m/recent-pressure-joint-xgboost"
```

两个模型使用同一采样流和判断时刻，各自维护平滑及连续确认。每段的 `shadow.json` 报告首次可用时间、首次确认时间和目标、就绪窗口数、推理耗时中位数。分歧只在双方有效且窗口起止相同的记录上统计。对照 `decisions.jsonl` 可检查逐窗原因。观察结果不能衡量切换后的实际收益。

将 `observe` 换为 `scx_lavd --allow-switch` 或 `scx_rusty --allow-switch` 会真实加载指定策略，结束后恢复默认并检查 `final-kernel.json`。运行期间模型只给建议。单独做固定策略对照时去掉两个模型参数。

### 从原始采样离线比较模型

若主模型使用了[策略快照](../../../Tests/STAGED.md#保存策略与逐窗评测)，独立 Agent、`online_demo`、比赛对照和离线多模型回放均可将 `--model` 指向快照根目录。线上采集间隔和映射随快照一起加载。离线多模型回放会核对日志中的策略编号，`--mapping` 仅影响对照项。

采集开销实验和正式对照只在来宾运行主模型。取回后可以在 Fedora 用[离线回放](../Switcher/model_replay.py)比较同一策略期间的不同模型，无需重新启动负载。输入为一个完整的固定观察目录或新版自动控制目录，例如 `results/return-baseline/block-01/auto`。保留 `workload-meta.json`、`workload.csv`、`workload-status.jsonl`、`decisions.jsonl` 和 `observation.json` 或 `trajectory.json`。只从可信目录加载训练产物。

```bash
m=Agent/Model/results/night1.Lz0E9F7Q/grouped-frontend
Agent/Model/results/.venv/bin/python -m Agent.Model.Switcher.model_replay \
  results/return-baseline/block-01/auto --model "$m/forest-xgboost" \
  --shadow-model "$m/outcome-forest" --shadow-model "$m/pass-set-forest"
```

`--model` 指向原主模型。参与比较的结果模型须使用相同特征契约和训练环境。回放按原始采样间隔重新聚合，核对主模型的窗口边界、原始预测、平滑结果、确认次数和动作。基线不一致时停止。可加 `--mapping` 指向 JSON，覆盖其中列出的参数，主模型和候选模型都会额外用该设置回放，原始基线保持不变。

每次实际切换确认后重建窗口、平滑和驻留计时。每段只比较第一次允许切换的目标及时间，目标相同时才报告延迟差。报告的 `switched` 只描述原轨迹，`first` 表示当时有建议达到门槛，`expired` 表示执行前已过期的次数。候选使用原决策时间，不能由此评估它的推理耗时，或推断它接管后的负载变化与性能。旧版自动日志缺少真实策略确认时间，无法安全回放。

### 一份观察日志对照多组映射参数

新的固定策略观察会把当前策略、内核快照、实际确认时间、模型列表和原始映射参数写到 `observation.json`。在含有该文件和 `decisions.jsonl` 的观察目录上执行以下命令即可离线分析。示例中的 `$folder` 指独立 Agent 的输出目录或集成实验中的单个 `phase-XX` 目录。

```bash
python3 -m Agent.Model.Switcher.observe_replay "$folder"
```

[离线回放](../Switcher/observe_replay.py)按原判断时刻读取每个结果模型的未平滑分数，分别复现主模型和影子模型的原始建议、确认次数和动作。基线不一致时停止。每个变体维护自己的 EMA 和确认状态，丢弃窗口及无效数据会中断确认。固定 SCX 起点还对照 15 和 45 秒最短驻留，使用策略实际确认时间。初始 default 免驻留，不做这两项比较。

报告列出首次就绪时间、目标、冷却窗口数，以及与原映射相比就绪建议有差异的窗口数。模型同名时用 `index` 对应启动顺序。该过程不加载模型、不执行切换。持续就绪的多个窗口可能对应同一个建议。旧日志缺少策略确认时刻，不能据此推算驻留效果。

## 本地存档回放

训练共使用 143 个配置、1,414 个当前窗口和 3,672 个可比方向。保存的 `heldout.csv` 含配置折号、估计和越界指标，`validation.json` 分起点统计。下表仅取默认策略起步、四方结果完整的 247 轮，103 个配置等权。采用单个首窗，不含平滑、驻留和真实切换。跨时段按上述队列前缀双向留出，场景也随时段变化。该对照用于开发选型，仍需独立验证。

| 策略 | 配置五折达标率 | 跨时段达标率 |
| --- | ---: | ---: |
| 固定 default | 24.11% | 24.11% |
| 固定 LAVD | 42.88% | 42.88% |
| 原成对森林 S | 46.12% | 38.19% |
| 新森林，三项压力指标 | 46.76% | 35.76% |
| 新森林，完整指标 | 48.54% | 18.93% |
| 五配置检索，三项压力指标 | 39.16% | 34.79% |

新森林采用三项压力指标时，在配置五折中以 default 起步救回 70 轮、损害 1 轮。以 LAVD 起步救回 7 轮、损害 8 轮。跨时段从 default 起步有 86 轮越界保持。当前数据尚不足以支持用新模型替换成对基线。

## 边界开发集的局部收益预测

12 月 21 日的 Wisp 归档 `night1.wXmuQLQn` 已完成两个时段的独立迁移检查。14 线程纯后台 default 为 12459.8–12484.4 events/s，12 轮都有四方成绩，48 条混合运行均有观察窗。原来的四个首晚快照从 default 起步都为 6/12，原地保持为 8/12。三次可救回时旧主策略都推荐 Rusty，另两次在 `8/8/300` 从达标的 default 切到超限的 Bpfland。改变 EMA 或确认次数没有修复这次排序。

独立检查完成后，这批记录被用于开发拟合。原始文件、首晚模型、独立报告和盲测不改动，不在归档目录生成训练索引。新快照的 metadata 记录已用配置，后续评估必须排除训练配置。以下开发分数不能作为独立测试成绩。

### 方法

- `local-pressure` 复用全机 CPU 利用率、每 CPU 可运行任务数、CPU PSI 及当前策略。负载点、阶段号、RPS 和其他策略的遥测均不进入推理。沿用同一轮 Pair 的救回、损害、共同达标三项联合标签和共同达标时的后台对数收益。动作门槛、EMA、连续确认、驻留和成本计算沿用原映射。
- 训练折按当前策略分开，每场的有效窗口逐列取中位数。同一配置的重复场次再聚合，避免把重叠窗口或多个时段算成多个独立配置。百分数除以 100 后按欧氏距离寻找最近三个配置，边界同距离时全部保留。权重为 `exp(-2 × (距离 / 第三近距离)²)`，距离全为零时等权。每一方向单独排除缺失标签，后台分母只用有共同达标进度的配置。
- 到最近原型的距离超过训练折内各不同原型最近邻距离的中位数时保持。只有单一位置时仅接受相同位置。这个范围随当前策略和训练折重新估计。与所有模型一样，映射默认至少需要三个不同配置的支持。
- 评测先按整场分组，再计算训练原型。验证轨迹按真实时序逐秒滚动，五秒窗口只看当前和过去，首次允许切换后停止。缺窗和越界分别统计，实际分数来自同轮固定策略的整场结果。本实验估计首次动作质量，无法测量真实切换损失。
- 未启用附加校准或高压外推的局部模型以 JSON 保存。仅导出配置原型和联合标签统计。加载时重建半径，校验每个动作的范围、维度、快照编号与文件摘要。其他模型继续使用原有 joblib 路径和依赖版本检查。

### 从 default 起步的结果

| 同一训练折与映射 | 留一时段 | 留一配置 | 仅用第一时段其他配置预测第二时段 |
|---|---:|---:|---:|
| 固定 default | 8/12 | 8/12 | 4/6 |
| 固定 LAVD | 9/12 | 9/12 | 4/6 |
| pressure-lookup | 8/12 | 7/12 | 3/6 |
| outcome-forest | 10/12 | 8/12 | 3/6 |
| forest-xgboost | 10/12 | 8/12 | 3/6 |
| joint-lightgbm | 8/12 | 8/12 | 4/6 |
| pass-set-forest | 8/12 | 7/12 | 3/6 |
| local-pressure | 11/12 | 11/12 | 5/6 |

按首晚数据单独训练的 local-pressure 迁移到本次归档只有 8/12。应同时考察模型和容量变化。留一配置时新模型救回 3/3、损害 0/8、切换 4 次、整轮越界 4 次，双方达标的 8 轮后台吞吐中位变化为 0%。两时段只有 6 个不同配置，三列有重叠，不能叠加或判断显著性。前向验证只有一次可救回机会。

**返回仍有局限。** 从 LAVD 起步，留一时段可救回 2/2，留一配置为 0/2。剔除 `14/4/650` 后，训练折缺少从 LAVD 起步可救回的任何正例，这两次的 25 个窗口也均在支持范围外。当前保持越界保护。要验证新负载上的返回能力，仍需独立的返回机会。

两个时段中 `14/4/650` 均只有 default 达标，`4/14/300` 均只有 LAVD 与 Bpfland 达标。`8/14/300` 在第二时段四方均失败。留一时段回放与全量开发快照自检都支持前两个点的 default ↔ LAVD 组合，包括从达标者起步时保持。该组合用于[真实切换和间隔标定](../../../Tests/CLOSED_LOOP.md)，另留盲测评价泛化。

### 复现

在 Fedora 仓库根目录用 Bash 执行。已有输出可直接查看，复跑请为模型、参考快照及开发报告选用新目录。已有 `policy-rehearsal/local-pressure` 时可跳过首晚模型训练和冻结。

```bash
p=Agent/Model/results/.venv/bin/python
base=Agent/Model/results/night1.Lz0E9F7Q
dst="$base/policy-rehearsal"
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
"$p" -m Agent.Model.outcomes.train --model local-pressure --features pressure \
  --dataset-dir "$base/dataset" --replay-archive bench/overnight/night1.Lz0E9F7Q/queues \
  --group-checks block threads --train-windows 3 --output-dir "$base/local-pressure"
"$p" -m Agent.Model.policy freeze --model "$base/local-pressure" --output "$dst/local-pressure"

study=Agent/Model/results/night1.wXmuQLQn/boundary-portable
"$p" -m Tests.boundary_study night1.wXmuQLQn --output "$study" \
  --reference "$dst"/{forest-xgboost,outcome-forest,joint-lightgbm-3,pass-set-forest,local-pressure}
python3 -S -m Agent.Model.policy verify "$study/policy"
```

`report.md` 给出各起点成绩和错失机会，`report.json` 包含完整质量检查、参考快照和候选点，`decisions.csv` 标明每个决策的折号和训练折可救回配置数。`policy/` 为全体可比开发配置另行拟合的快照。使用 `--reference` 传入额外历史模型时同时进行该架构的本批重训对照。数据异常或参考配置重叠时拒绝生成快照。
