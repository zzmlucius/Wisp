# 模型与调度器切换接口 v1

接口版本为 `Agent.Model.predictor.PREDICTION_API_VERSION == 1`。这是同进程的 Python 接口。切换层接收模型推荐，负责将逻辑策略名映射到本机执行方式并核验内核状态。

新在线入口使用[窗口评分与映射](OUTCOMES.md)。成对模型和分组结果模型提供 `score_actions`。下文的 `predict_policy` 保留为单窗口兼容接口，未经过跨窗口滤波、连续确认或驻留检查。自动执行请走 `decide_online` 或 `Switcher.decide`。

## 调用方式

```python
from Agent.Model.predictor import PolicyPredictor

# 改为 "decision-tree" 可加载默认决策树
predictor = PolicyPredictor.load_selected("random-forest")

result = predictor.predict_policy(
    current_policy,
    samples,
    bounds=(policy_confirmed_ns, decision_ns),
)
```

应用启动时加载一次。 `load_selected("decision-tree")` 读取 `results/fedora/decision-tree/depth-7/`，`load_selected("random-forest")` 读取 `results/fedora/random-forest/`。需要指定其他产物时可直接调用 `PolicyPredictor.load(Path(...))`。旧的 `Agent.Model.train_tree.PolicyPredictor` 导入路径继续可用。加载目录需同时包含 `model.joblib`、`feature_schema.json` 和 `model_metadata.json`，并安装 [requirements.txt](../requirements.txt) 指定的版本。模型目录来自本地可信训练产物。克隆仓库后，可按 [训练说明](../README.md) 重建产物。

### 输入

```python
def predict_policy(
    current_policy: PolicyName,
    samples: Sequence[Sample],
    *,
    bounds: tuple[int, int] | None = None,
) -> PredictionResult:
    ...
```

| 参数 | 约定 |
| --- | --- |
| `current_policy` | 内核已确认生效的策略。固定为 `default`、`scx_lavd`、`scx_bpfland`、`scx_rusty` 四者之一，区分大小写。 |
| `samples` | 来自同一调度器生效期间的 `Agent.Model.features.Sample` 序列。按时间戳严格递增，使用同一台机器的 `CLOCK_MONOTONIC`。 |
| `bounds` | 可选的闭区间 `(start_ns, decision_ns)`，要求 `0 <= start_ns < decision_ns`。切换层调用时应显式传入当前策略确认生效时间和本次决策时间。两端都以单调时钟纳秒表示。 |

`Sample` 包含 `timestamp_monotonic_ns`（整数纳秒）、`dt_s`（实际采样间隔，秒）、`values`（按指标名存放的数值）和 `windows`（按指标名存放的 `(status, start_ns, end_ns)`）。字段名、单位和采样设定以模型随附的 `feature_schema.json` 为准。从 Collector 输出接入时，将同一时间戳的 CSV 样本和 JSONL 状态配对，再按采集元数据中的列名填入这两个映射。

当前模型从最近的 5 个连续采样构造特征，标称约 5 秒。选中窗口及指标读数范围必须落在给定边界内，所需指标状态均为 `ok`，数值必须有限（允许 0）。特征选择、聚合和调度器编码由模型接口完成。

### 返回值

`PredictionResult` 是以下两种字典之一。切换层按 `predicted_policy` 是否为 `None` 分支。

| 情形 | 必有字段 | 类型与含义 |
| --- | --- | --- |
| 有推荐 | `predicted_policy` | 上述四种策略名之一，可以等于 `current_policy`。 |
| 有推荐 | `window_start_ns`、`window_end_ns` | 整数，实际使用的观测窗口边界，均为 `CLOCK_MONOTONIC` 纳秒。 |
| 无推荐 | `predicted_policy` | Python `None`。 |
| 无推荐 | `reason` | 面向日志的诊断字符串。无需解析具体文字来决定是否切换。 |

```python
# 有推荐
{"predicted_policy": "scx_lavd",
 "window_start_ns": 10_000_000_000, "window_end_ns": 15_000_000_000}

# 无推荐
{"predicted_policy": None,
 "reason": "no continuous five-sample window within observation bounds"}
```

观测不足、时间戳不递增或所需指标不可用时返回无推荐。模型文件或版本不匹配、调用边界非法、模型返回未知名称等错误会以异常报告。切换层应记录错误并保持当前策略。

## 切换层接入约定

1. **确认当前策略。** 读取内核 sched_ext 状态。现有 [策略核验代码](../../../Bench/Compile/compilebench_runner/policy.py) 使用 `/sys/kernel/sched_ext/state`、`root/ops` 和 `enable_seq`。内核正在切换或策略无法确认时，跳过本次决策。
2. **按返回值处理。** `None` 或推荐等于当前策略时保持原样。推荐是其他已知策略时，先确认采样以来内核仍处于同一个策略生效周期，再交给切换逻辑。发现外部切换或状态变化时丢弃该推荐。
3. **执行并核验。** `default` 对应停用 sched_ext 并核验 `state=disabled`。三种 `scx_*` 对应加载本机配置的调度器并核验 `state=enabled` 和预期 `root/ops`。版本、二进制路径、启动参数和所需权限由切换层维护。切换成功后清空旧策略的采样缓存，重新积累当前策略的观测窗口。

切换层至少应验收三条分支。当前为 `default` 且推荐 `scx_lavd` 时进入切换流程，当前已经是 `scx_lavd` 时保持，返回 `None` 时保持。
