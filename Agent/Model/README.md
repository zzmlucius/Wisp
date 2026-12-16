# Wisp 模型与策略映射

比赛环境请先读[多调度器联合预测与切换收益](docs/JOINT.md)和[分组训练、映射与影子模式](docs/OUTCOMES.md)。已有的成对随机森林可以继续使用。下文的 Fedora 路径用于复现旧四分类实验。

## 旧四分类训练

在 Wisp 根目录运行。输入可以是 Finegraintest 合并归档、包含多个批次的结果目录，或单个 Mixbench 批次。每个批次需有 `summary.csv`、生效的 `mixtest.json`、快照和逐次采集数据。

```sh
python3 -m venv /tmp/wisp-model-venv
/tmp/wisp-model-venv/bin/python -m pip install -r Agent/Model/requirements.txt
/tmp/wisp-model-venv/bin/python -m Agent.Model.multiclass.prepare_dataset \
  --results-dir Agent/Collector/result --output-dir Agent/Model/results/fedora/dataset
/tmp/wisp-model-venv/bin/python -m Agent.Model.multiclass.train_tree \
  --dataset-dir Agent/Model/results/fedora/dataset --output-dir Agent/Model/results/fedora/decision-tree/depth-7
/tmp/wisp-model-venv/bin/python -m unittest Agent.Model.tests.test_model
```

## 模型层代码

| 路径 | 职责 |
| --- | --- |
| [`features.py`](features.py) | 定义采样结构、指标与特征顺序，从连续观测聚合特征向量 |
| [`predictor.py`](predictor.py) · [`scoring.py`](scoring.py) | 加载模型并提供 `score_actions` 和原有的 `predict_policy` |
| [`data/evidence.py`](data/evidence.py) | 复用审计后的原始成绩和当前策略窗口 |
| [`outcomes/`](outcomes/) | 联合预测、条件收益森林、压力检索与按配置留出验证 |
| [`Switcher/mapping.py`](Switcher/mapping.py) | 选策、风险限制、平滑、连续确认与驻留 |
| [`Switcher/online.py`](Switcher/online.py) · [`Switcher/switcher.py`](Switcher/switcher.py) | 在线观察、影子对照、执行前检查和失败恢复 |
| [`data/records.py`](data/records.py) | 读取并校验原始测试成绩、实验配置和 Collector 采样 |
| [`multiclass/prepare_dataset.py`](multiclass/prepare_dataset.py) | 为每个配置提取赢家标签与训练数据 |
| [`multiclass/train_tree.py`](multiclass/train_tree.py) | 训练预测四种调度器之一的决策树或随机森林，按负载配置分折验证 |
| [`multiclass/compare_models.py`](multiclass/compare_models.py) | 在共同留出记录上比较多分类树、森林及保持当前策略 |
| [`pairwise/rules.py`](pairwise/rules.py) | 定义 S、M、R 成对偏好、候选编码和切换判定 |
| [`pairwise/prepare_pairwise.py`](pairwise/prepare_pairwise.py) | 审计原始成绩、逐轮投票、关联采样窗口并导出成对样本 |
| [`pairwise/train_pairwise.py`](pairwise/train_pairwise.py) | 训练成对模型，比较留出回放并保存最终模型 |
| [`tests/`](tests/) | `test_model.py` 验证数据与模型接口，`test_pairwise.py` 验证投票和切换边界 |
| [`docs/`](docs/) | `PAIRWISE.md` 记录成对训练方法，`SWITCHING_INTERFACE.md` 定义切换层接入接口 |
| [`requirements.txt`](requirements.txt) | 记录训练和加载模型所需的 Python 依赖版本 |

根目录的 `train_tree.py` 保留旧的训练命令和导入入口。

## 训练产物目录

| 目录（相对于 `results/`） | 内容 |
| --- | --- |
| `fedora/` | Fedora 的训练数据、不同深度的决策树、随机森林和比较报告 |
| `openeuler-rps250/` | openEuler 250 RPS 步长实验的训练数据、模型和比较报告 |
| `openeuler-rps125/` | openEuler 125 RPS 步长实验的训练数据、模型和比较报告 |
| `pairwise/` | 成对偏好数据、留出回放报告和最终模型。见 [成对训练说明](docs/PAIRWISE.md) |

同一实验的决策树按 `decision-tree/depth-N/` 保存。多分类随机森林在 `random-forest/`。同一模型的 `model.joblib`、特征定义、元数据和验证产物放在一起。

## 特征和标签

- **20 维输入**来自 Collector 的 16 项数值和 4 项调度器独热编码。首版排除归档未采得的磁盘读写队列和未经验证的运行队列。部署时需要相同的指标、cgroup 和调度探针。时间戳、线程数、RPS 和成绩等保存在对照记录中。
- 训练取共同进程窗口内首个合格的五个连续约 1 秒采样，逐项检查指标状态和原始读数窗口。以实际边界记录约 5 秒的观测。共同窗口沿用采集层的后来启动时间到较早的最后存活确认时间，原生统计的起止只做了近似核验。率按实际 `dt_s` 加权，逐秒 p90、p95 取均值。缺值跳过运行，有效的零保留。技术有效但请求超限的运行同样可以提供特征。
- 同一配置的运行共享一个标签。每轮在实际 RPS 落入配置容差、请求 p99 达标的调度器中比较后台吞吐。三轮至少独占第一两次即可确定多数胜标签。由多批重复组成的配置要求赢得过半轮次，且至少赢两轮。若没有赢家，p99 上限从生效配置值（本归档 30 ms）每次增加 5 ms，直到得到赢家或候选集合无法再扩大。
- 若多数胜规则仍未选出赢家，按各调度器技术有效且成绩完整的轮次计算实测 `avg_rps` 中位数，取唯一最小者作为兜底标签。该规则不要求前台达标。最低值并列或无可用成绩时，标签留空。标签来源和实测 RPS 中位数记录在 `label_evidence.csv`。

## 产物和模型接口

提取目录包含 `dataset.csv`、`feature_schema.json`、`label_evidence.csv`、`run_evidence.csv`、`configurations.json` 和 `coverage.json`。用 `run_id` 关联训练行和实测记录，用 `config_id` 确认对照配置。

训练目录包含模型、配套 schema、`tree.txt`、逐行留出预测 `predictions.csv` 和 `validation.json`。验证按完整配置分五折。报告用同批同轮的固定策略实测成绩估算表现，按原始 RPS 和 p99 上限核验达标率，只在当前策略和预测策略都达标的配对内比较后台吞吐。

`PolicyPredictor.load(Path(...)).predict_policy(current_policy, samples)` 从可信本地训练目录加载模型，接受同一调度器期间按时间排序的 `Agent.Model.features.Sample` 序列。每条样本包含单调时钟时间戳、`dt_s`、指标值和每项的状态与读数边界。调用方可用 `bounds=(start_ns, decision_ns)` 限制历史范围。模型用最近的同规格窗口预测，返回 `predicted_policy`；窗口不可用时返回空推荐及原因。

切换层的接口签名、返回值及接入流程见 [模型与调度器切换接口 v1](docs/SWITCHING_INTERFACE.md)。


## 随机森林与决策树对照

从 Wisp 根目录运行。以下两次训练读取同一份现有训练表和实测对照，按同一套五折配置分组。树的对照产物独立保存，默认决策树仍由 `results/fedora/decision-tree/depth-7/` 读取。

```sh
python3 -m Agent.Model.multiclass.train_tree --dataset-dir Agent/Model/results/fedora/dataset \
  --model decision-tree --max-depth 3 --output-dir Agent/Model/results/fedora/decision-tree/depth-3
python3 -m Agent.Model.multiclass.train_tree --dataset-dir Agent/Model/results/fedora/dataset \
  --model random-forest --output-dir Agent/Model/results/fedora/random-forest
python3 -m Agent.Model.multiclass.compare_models --tree-dir Agent/Model/results/fedora/decision-tree/depth-3 \
  --forest-dir Agent/Model/results/fedora/random-forest \
  --output Agent/Model/results/fedora/comparison.json
```

随机森林使用 100 棵树，最大深度 5，叶节点最少 10 个样本，`max_features="sqrt"`，随机种子 42，类别权重使用默认值。模型目录内保存模型、特征 schema、实际参数、scikit-learn 版本和逐条验证预测。对照程序校验输入文件哈希及逐条折号；预测使用对应训练折的模型。

| 指标 | 保持当前策略 | 3 层决策树 | 随机森林 |
| --- | ---: | ---: | ---: |
| 赢家命中（852 条） | 214（25.12%） | 351（41.20%） | 413（48.47%） |
| 多数胜标签命中（53 组、631 条） | 158（25.04%） | 258（40.89%） | 300（47.54%） |
| 最低实测 RPS 兜底标签命中（19 组、221 条） | 56（25.34%） | 93（42.08%） | 113（51.13%） |
| 前台按原始 RPS 和 p99 门槛达标率（三方都有实测对照的 830 条） | 42.05% | 47.11% | 50.72% |
| 后台平均 events/s（三方都达标的 257 条） | 11,377.30 | 11,873.72 | 12,079.93 |

仅比较树和森林时，两者共同达标的 371 条记录中，后台平均吞吐分别为 **12,915.75** 和 **13,064.65 events/s**。这些数字来自同批同轮的离线实测对照。原始归档有 72 组、864 条尝试，训练排除了 12 条技术无效记录。兜底标签来自最低实测 RPS 的规则，需结合原始前台达标率解释。

切换模型时，只改加载参数。两个产物共用 `predict_policy(current_policy, samples, bounds=...)` 和既有返回格式。

```python
from Agent.Model.predictor import PolicyPredictor

predictor = PolicyPredictor.load_selected("random-forest")
# predictor = PolicyPredictor.load_selected("decision-tree")
```

指定独立的 3 层树或其他路径时，使用 `PolicyPredictor.load(Path(...))`。加载后，缺少可用观测窗口时，两种模型都返回空推荐。
