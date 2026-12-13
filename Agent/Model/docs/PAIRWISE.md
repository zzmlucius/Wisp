# Wisp 成对偏好模型

从 Wisp 根目录运行。输入是带 `round-results.csv` 的 `TestData/`，以及通过相对路径关联的每批、每轮原始文件。安装 `Agent/Model/requirements.txt` 中固定的 scikit-learn 版本。

```sh
python3 -m Agent.Model.pairwise.prepare_pairwise --results-dir TestData \
  --output-dir Agent/Model/results/pairwise/dataset
python3 -m Agent.Model.pairwise.train_pairwise --dataset-dir Agent/Model/results/pairwise/dataset \
  --output-dir Agent/Model/results/pairwise/evaluation \
  --legacy-dataset Agent/Model/results/openeuler-rps125/dataset
python3 -m unittest Agent.Model.tests.test_model Agent.Model.tests.test_pairwise
```

省略 `--legacy-dataset` 可在没有旧训练产物时运行。提供它时，旧四分类树和森林在新的配置折上重训，并纳入同一批回放对照。原有模型目录独立保留。

## 标签和观测

每个混合配置有六个无方向策略对。轮内比较限定在同一配置、批次和轮次。原始前台门槛是实际 RPS 在目标 ±2% 且 p99 ≤ 30 ms。单方达标时给达标方一票，双方达标时吞吐高出严格超过 5% 才投票。S 要求至少两张同向原票且无反票，M 接受原票 2:1。R 在双方均未达标时比较两项超限量，要求两项均不更差且至少一项改善达到工程阈值。R 需要两张同向辅助票、无相反辅助票或原票。原票和辅助票独立计数。

纯前台以严格达标和较低请求 p99 投 S 票，纯后台以较高吞吐投 S 票。0 RPS 是纯后台，配置目标为 null，前台成绩为空。全部 144 个混合配置都进入固定验证折，包括没有明确偏好的配置。成对模型的训练权重按配置、配置内策略对、正反方向和该方向的有效来源运行分摊。

主模型使用 12 项全机或 CPU 集合指标、4 维当前策略编码和 4 维候选策略编码。成对两侧使用各自的 Collector 窗口。配置、应用成绩、对方观测和标签层只出现在审计与监督输入。选用约 5 秒首个可用窗口，边界取已启用原生进程的执行交集，并核对 Collector 列、单位、时间戳和探针。单侧进程区间来自 `execution.json`。线上采用同一个聚合函数，在决策边界内选最新可用窗口。cgroup 消融加入四项前后台范围指标，纯前台扩展仅作为单独实验。

## 结果位置

- `dataset/label_statistics.json` 保存原始 S、M、R 和弃权统计、RPS 分布、窗口筛选及吞吐阈值 2%、10% 的敏感性。
- `dataset/run_evidence.csv`、`round_votes.csv`、`preferences.csv` 可从运行追溯到每票及最终偏好，`main/pairs.csv` 和 `cgroup/pairs.csv` 是成对特征。覆盖率和队列 RPS 分布分别保存在 `coverage.json`、`queue_rps.json`。
- `dataset/folds.json` 保存固定折号。`evaluation/fold_support.csv` 列出每折训练支持量，`heldout_pairs.csv` 和 `heldout_replay.csv` 保存留出方向预测及推荐的同轮实测对照。
- `evaluation/comparison.json` 保存共同 S 对上的分类结果、两类消融、留一队列压力检查和回放摘要。`config_deltas.csv` 保存逐配置的配对差。区间使用配置级自助重采样，技术失败单列，并另报将推荐缺成绩按失败计的前台达标率。
- `evaluation/models/random-forest/` 含所选模型、schema、参数和 sklearn 版本。训练程序在留出评估完成后用全开发集重拟合，再核对重载分数。

回放使用原始门槛，是同轮固定策略实测成绩的离线比较。它用于开发选型。部署需要另外验证独立负载与实际切换开销。

## 模型接口

```python
from pathlib import Path
from Agent.Model.predictor import PolicyPredictor

predictor = PolicyPredictor.load(Path("Agent/Model/results/pairwise/evaluation/models/random-forest"))
result = predictor.predict_policy(current_policy, samples, bounds=(start_ns, decision_ns))
```

成对模型继续返回 `predicted_policy` 和实际窗口边界，并附三个候选的 `scores` 及 `reason`。分数是模型的正类输出。未支持候选分数为 `None`。唯一最高分必须严格超过 0.65 才推荐切换，最高并列、没有支持候选或低分时返回当前策略。观测不可用时 `predicted_policy` 为 `None`，切换层仍按既有协议保持当前策略。

设计参考 Liargkovas 等人的离线实测偏好、系统观测和保留当前配置的决策方式。Wisp 的三轮标签、工程差距和切换门槛见本项目规则。[论文 §3、§4.2 和算法 1](https://www.cs.columbia.edu/~kkaffes/papers/set-it-and-forget-it-pacmi25.pdf)
