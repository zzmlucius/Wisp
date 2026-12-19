# 多调度器联合预测与切换收益

在 openEuler 24.03 LTS SP3、6.18.66-wisp618 上，先用影子模式比较策略。当前的固定调度器存档可以监督同场景策略差异，尚不能测出真实的切换代价。建议继续保留原成对森林 S 和固定 LAVD 作为对照。

## 训练入口

在 Wisp 根目录运行。需要已有的 [pairwise 审计数据](OUTCOMES.md#复用现有数据)。无需重新跑负载。仅用联合随机森林时安装原 `requirements.txt` 即可。LightGBM 和 CPU 版 XGBoost 的版本见 [requirements-boost.txt](../requirements-boost.txt)。

```sh
python3 -m pip install -r Agent/Model/requirements-boost.txt
for model in joint-forest joint-lightgbm joint-xgboost
do
  python3 -m Agent.Model.outcomes.train --model "$model" \
    --period-split 20261208T081038 \
    --output-dir "Agent/Model/results/outcomes/$model"
done
```

加 `--view cgroup` 并将输出目录改为 `Agent/Model/results/outcomes/cgroup/$model`，可复现前后台各自有 cgroup 的版本。独立 Agent 使用全机模型。模型文件仅应从可信目录加载。

## 状态、Pair 和联合结果

[数据层](../outcomes/dataset.py)以同配置、同批次、同轮为可比条件。先按配置划分训练和留出，再在训练折内展开 [A→B 有向 Pair](../outcomes/joint.py)。每个 Pair 的输入只有 A 的已完成系统窗口、A 编码和 B 编码。B 的实测窗口只在 B 自己作为起点时使用。每个拟合任务先让配置等权，配置内再平分给方向和重复轮次。缺测不补零。

联合模型共享以下估计。前台达标要求实际 RPS 和请求 p99 同时通过原生门槛。

1. 以 A 的状态向量预测保持 A 的达标分数 `q`，每窗仅计算一次。
2. 在 A 未达标的 Pair 上预测 B 达标的条件分数 `r`，在 A 达标的 Pair 上预测 B 失败的条件分数 `h`。所有候选共享这两套模型。某个方向在训练折内缺失任一分支时，对该方向弃权。
3. 同窗的候选 B 达标分数为 `(1−q)r + q(1−h)`。救回分数为 `(1−q)r`，损害分数为 `qh`，二者相减等于 B 相对 A 的前台收益。保持 A 的收益恒为 0。
4. 只在 A、B 均达标且后台进度均为正的 Pair 上拟合 `g = log(events_B / events_A)`。回到相对收益时使用 `exp(g)−1`，对应几何倍率。

`raw_scores` 按调度器名记录同一窗口的四个达标分数，未知项为 null。`raw` 和 `filtered` 分别记录进入映射层时和平滑后的分项估计，`gains` 记录映射层实际比较的前后台净收益。若模型启用[离线校准](OUTCOMES.md#概率校准与时段检查)，`raw_scores` 已包含校准，`raw_harm` 保留校准前的损害风险。线上不更新系数。

## 采集与决策时钟

[采集适配](../sampling.py)复用 C Collector 已有的单调时钟和小数秒间隔。保留 **1000 ms** 默认间隔。全机压力模型读取 CPU 使用率、每 CPU 可运行任务数和 CPU PSI。所有主模型和影子模型都只使用压力指标时，可选 `--sample-interval-ms 250` 或 `500`。独立 Agent 此时无需挂载调度探针。含调度延迟分位数等完整指标的模型仍用 1000 ms。

每 4 或 2 个连续短采样形成一个约 1 秒的模型样本。速率按实际 dt 加权，可运行任务数取块末瞬时值。保留各来源的最早和最晚读数边界。原始缺口会打断窗口，任一子样本的指标无效会使对应聚合指标无效。模型仍以最近 5 个模型样本为窗口，每秒评估一次。短采样聚合只能近似原一秒测量，现有一秒存档不能证明更短间隔更优。

在 Wisp 来宾使用普通用户观察压力模型，可运行以下命令。此命令启动采集，不改动内核调度器。

```sh
make -C Agent/Collector
python3 -m Agent.main observe --seconds 90 --sample-interval-ms 1000 \
  --model Agent/Model/results/outcomes/joint-forest \
  --shadow-model Agent/Model/results/outcomes/joint-lightgbm \
  --shadow-model Agent/Model/results/outcomes/joint-xgboost
```

## 收益与切换代价

[映射层](../Switcher/mapping.py)沿用 EMA、两次连续确认、切换确认后最短驻留和窗口时效核验。[参数表](OUTCOMES.md#从评分到切换)中的门槛作用于扣除成本后的收益。收益观察期 `horizon_s` 和驻留时间是独立参数。

下面是一份**假设值**示例，可保存为 JSON 后通过 `--mapping` 用于离线留出回放、独立 Agent 或集成演示。只配置了两条方向。

```json
{
  "horizon_s": 30,
  "switch_costs": {
    "default->scx_lavd": {"front_loss_s": 1.0, "back_loss_s": 1.5},
    "scx_lavd->default": {"front_loss_s": 0.3, "back_loss_s": 0.5}
  }
}
```

- 前台净收益为 `rescue − harm − front_loss_s / horizon_s`。前台损失以折合达标时间计量。
- 后台净收益为 `exp(g) − 1 − back_loss_s / horizon_s`。后台损失以少完成的工作量除以保持原策略时的每秒进度计量。仅在双方达标分数足够高、前台净收益非负时考虑。
- 例如，预测前台达标率改善 12 个百分点，30 秒内损失 1 秒等效达标时间，则净改善约 8.67 个百分点，低于默认 10 个百分点的门槛。
- 默认代价表为空，回放报告以未扣代价的静态差异为准。有表时只允许列明的方向，禁止把缺测方向当作免费切换。旧分类和成对胜分模型无法提供同单位收益，配置成本表时会保持当前策略。真实损失需由同负载的保持与切换轨迹测量，不能直接使用调度器启动秒数。

## Wisp 存档上的离线结果

全机三项压力指标与加入前后台 cgroup 的七项指标分别拟合。各模型使用同一批 1,414 个窗口、3,672 个有向对照。下表从 default 起步，取 247 个四方结果完整的轮次，103 个配置等权。跨时段按上述队列前缀双向留出，场景和时段同时改变。只对首窗做静态估计，不含实际切换、平滑和驻留。

| 模型 | 全机五折 | 全机跨时段 | cgroup 五折 | cgroup 跨时段 |
| --- | ---: | ---: | ---: | ---: |
| 联合随机森林 | 43.53% | 35.11% | 42.56% | 31.88% |
| 联合 LightGBM | 44.82% | 25.08% | 47.90% | 27.02% |
| 联合 XGBoost | 44.98% | 23.79% | 46.93% | 26.05% |

同口径下固定 default 为 24.11%，固定 LAVD 为 42.88%，原成对森林 S 为五折 46.12%、跨时段 38.19%。在 cgroup 五折、LAVD 起步时，LightGBM 和 XGBoost 各救回 11 轮、损害 0 轮。跨时段同一起点下，LightGBM 救回 0 轮、损害 9 轮，XGBoost 救回 1 轮、损害 0 轮。尚无稳定优势。

`heldout_actions.csv` 按 Pair 保存留出折号、实测增益、预测增益、净增益和保持分数。`validation.json` 中的 `gain_error` 只统计真值与预测均有支持的 Pair，先在配置内取均方误差，再对配置等权平均并开方。`zero_rmse` 在完全相同的方向上始终预测零收益。该项覆盖四种起点，分母与上表不同。

| 全机前台收益 RMSE，越小越好 | 配置五折，3,600 对 | 跨时段，2,203 对 |
| --- | ---: | ---: |
| 始终预测零收益 | 0.468 | 0.534 |
| 联合随机森林 | 0.441 | 0.603 |
| 联合 LightGBM | 0.450 | 0.652 |
| 联合 XGBoost | 0.448 | 0.642 |

三种模型在跨时段的收益误差均高于零收益基线。建议先保留影子运行，避免仅凭单次五折成绩开启自动切换。
