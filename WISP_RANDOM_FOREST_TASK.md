# Wisp 随机森林初版实现任务

给 Wisp 增加一个离线随机森林分类器，用同一批 Mixbench 数据与现有深度 3 的决策树做对照。模型输入为**当前调度器编码和观测窗口内的系统负载特征**，输出为**推荐调度器**。先读仓库的 `AGENTS.md`、现有训练入口及 `WISP_TRAINING_TASK.md`（如有），沿用实际目录结构和文件命名。

## 1. 复用训练和推理接口

| 项目 | 实现要求 |
| --- | --- |
| 训练数据 | 读取现有 `dataset.csv` 和 `feature_schema.json`。按 `feature_names` 的顺序取 `X`，以 `target_policy` 为标签，以 `config_id` 为分组。 |
| 数据处理 | 复用现有窗口聚合、当前调度器独热编码、单位和缺失值处理。用同一批可用运行和同一套标签训练两个模型。若现有标签有兜底来源，在评估报告标明并分项统计。 |
| 训练入口 | 优先扩展现有入口，例如新增 `--model random-forest`。如仓库采用独立入口，可加 `train_forest.py` 并复用现有数据加载和评估函数。模型产物写入独立目录。 |
| 推理入口 | 沿用 `predict_policy(current_policy, samples)` 或仓库已有的等价接口。加载森林后，按随模型保存的 schema 构造特征，返回 `predicted_policy` 或缺失原因。调度器切换由调用方决定。 |

## 2. 构建初版模型

直接使用 scikit-learn。以下参数用于第一轮固定配置对照。

```python
from sklearn.ensemble import RandomForestClassifier

model = RandomForestClassifier(
    n_estimators=100,
    max_depth=5,
    min_samples_leaf=10,
    max_features="sqrt",
    random_state=42,
    n_jobs=-1,
)
```

先完成这组参数的训练与验证。需要再调参时，固定其他参数，比较 `max_depth ∈ {3, 5, 8}` 和 `min_samples_leaf ∈ {5, 10, 15}` 的 9 种组合。`class_weight` 先用默认值。如果用这些验证折选参，在报告中将其标为调参结果。若要报告选参后模型对新配置的表现，使用未参与选参的完整配置，或在外层分组验证的每个训练折内单独选参。

## 3. 对照验证与产物

- 按 `config_id` 做五折 `GroupKFold`，森林和单棵决策树使用同一份折分配。同一配置下的全部调度器、重复运行及采样都进入同一折。验证预测来自该折的训练模型。
- 用相同的实测对照记录比较两种模型。报告推荐命中率、按 Mixbench 原有 RPS 和 p99 门槛计算的**前台达标率**，以及**双方都达标的共同记录上的后台 `back_events_s`**。每项给出分母或覆盖数，保留已有的固定调度器或保持当前策略对照。
- 保存 `predictions.csv`，至少包含 `run_id, config_id, current_policy, target_policy, predicted_policy, fold`。保存评估结果、实际超参数、随机种子以及 scikit-learn 版本。
- 用选定参数在完整训练集上拟合可加载的森林模型，随模型保存 `feature_schema.json`。使用相同观测验证保存前后的推荐一致。交付复现命令和实际运行结果，注明所用数据范围。

## 参考

- [scikit-learn RandomForestClassifier](https://scikit-learn.org/stable/modules/generated/sklearn.ensemble.RandomForestClassifier.html)
- [scikit-learn GroupKFold](https://scikit-learn.org/stable/modules/generated/sklearn.model_selection.GroupKFold.html)
