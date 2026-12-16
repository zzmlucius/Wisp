# Wisp 分组结果模型与策略映射

面向 openEuler 24.03 LTS SP3、6.18.66-wisp618。建议保留成对森林作为对照，先让新模型在影子模式记录建议。现有数据是固定调度器的独立运行，只能比较同轮结果，无法估计真实切换代价或证明线上收益。

[联合预测、LightGBM / XGBoost 训练、采样间隔与切换代价](JOINT.md)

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

[数据组织](../outcomes/dataset.py)按 `config_id + batch_id + round` 对齐混合负载。每条训练记录只用当前策略的首个合格窗口作输入。其他运行只提供同轮监督。合格的零值、平局、全失败及多方达标均保留。技术失败和缺失成绩只屏蔽对应候选。纯前台和纯后台没有混入。门槛沿用原始配置，前台须同时满足 RPS 容差和 p99 上限。

| 当前 A | 候选 B | 本轮监督 |
| --- | --- | --- |
| 未达标 | 达标 | `rescue=1` |
| 达标 | 未达标 | `harm=1` |
| 达标 | 达标 | `both_pass=1`，两侧吞吐均为正时附加 `log(events_B/events_A)` |
| 未达标 | 未达标 | 三项均为 0，后台收益留空 |

[模型](../outcomes/models.py)对每个受支持的候选给出这三个事件的估计值和有条件的后台收益。保持当前策略的相对收益为 0。事件分数未经线上校准。

- **outcome-forest** 对每个目标分别拟合多输出森林和条件吞吐森林。每个训练任务内配置等权。支持量为当前方向有对照的不同训练配置数。
- **pressure-lookup** 以当前策略下各配置的重复观测中位数作为代表，按归一化绝对距离取最近五个配置。百分数除以 100，消耗核数除以训练 CPU 数。先在配置内平均，再对有对照的配置等权平均。支持量只计入选中的不同配置。
- 每折仅用训练配置建立模型、检索库和分策略的输入范围。任一使用的指标超出训练最小值至最大值，或当前策略从未见过，整窗弃权。范围内仍可能发生分布漂移。

## 从评分到切换

[在线循环](../Switcher/online.py)每秒取最近五个约 1 秒的模型样本。成对模型和新模型通过 `score_actions(current_policy, samples, bounds=...)` 返回 [ScoredWindow](../scoring.py)。既有 `predict_policy` 仍可用于单窗口回放，旧四分类模型继续返回策略名。只有主模型的结果能到达[执行器](../Switcher/switcher.py)。

[映射层](../Switcher/mapping.py)使用单调时钟。下列参数是实验初值，可通过 `--mapping 文件路径` 传入 JSON 对象覆盖部分字段。

| 设置 | 默认 | 含义 |
| --- | ---: | --- |
| `alpha` | 0.4 | 指数平滑给当前值的权重，1 表示关闭平滑 |
| `residence_s` | 30 | 从切换稳定确认起算。首次从 default 决策免等待 |
| `pair_threshold` | 0.65 | 成对胜分唯一最高且严格超过门槛 |
| `min_configs` | 3 | 新模型各方向、条件收益分别检查配置支持量 |
| `max_harm` | 0.10 | 破坏前台达标的事件分数上限，原始值超限立即否决 |
| `front_margin` | 0.10 | 优先选择前台净收益唯一最高且严格超过门槛的候选 |
| `min_both_pass` | 0.80 | 无前台改善候选时，要求双方达标分数足够高且前台净改善非负 |
| `min_gain` | 0.05 | 再要求条件后台净收益严格超过门槛，选唯一最高者 |
| `horizon_s` | 30 | 用于摊销一次切换损失的预计有效秒数 |
| `switch_costs` | 空表 | 可按方向提供前后台等效损失秒数，见[配置示例](JOINT.md#收益与切换代价) |

平局、无支持或改善不足则保持。失效的候选不继承旧分数。连续两个不同窗口给出同一目标才可切换，两者末端间隔须在 0.5 至 1.5 秒内。两个窗口共享四条采样。缺口、无效输入和策略期变化都会清空平滑及确认状态。驻留期持续评分，到期时仍需新鲜证据。执行前复核内核，窗口超过 1.5 秒即失效。失败后沿用现有的默认策略恢复和停止流程。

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
