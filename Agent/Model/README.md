# Wisp 离线训练

在 Wisp 根目录运行。输入可以是 Finegraintest 合并归档、包含多个批次的结果目录，或单个 Mixbench 批次。每个批次需有 `summary.csv`、生效的 `mixtest.json`、快照和逐次采集数据。

```sh
python3 -m venv /tmp/wisp-model-venv
/tmp/wisp-model-venv/bin/python -m pip install -r Agent/Model/requirements.txt
/tmp/wisp-model-venv/bin/python -m Agent.Model.prepare_dataset \
  --results-dir Agent/Collector/result --output-dir Agent/Model/results/dataset
/tmp/wisp-model-venv/bin/python -m Agent.Model.train_tree \
  --dataset-dir Agent/Model/results/dataset --output-dir Agent/Model/results/tree
/tmp/wisp-model-venv/bin/python -m unittest Agent.Model.test_model
```

## 特征和标签

- **20 维输入**来自 Collector 的 16 项数值和 4 项调度器独热编码。首版排除归档未采得的磁盘读写队列和未经验证的运行队列。部署时需要相同的指标、cgroup 和调度探针。时间戳、线程数、RPS 和成绩等保存在对照记录中。
- 训练取共同进程窗口内首个合格的五个连续约 1 秒采样，逐项检查指标状态和原始读数窗口。以实际边界记录约 5 秒的观测。共同窗口沿用采集层的后来启动时间到较早的最后存活确认时间，原生统计的起止只做了近似核验。率按实际 `dt_s` 加权，逐秒 p90、p95 取均值。缺值跳过运行，有效的零保留。技术有效但请求超限的运行同样可以提供特征。
- 同一配置的运行共享一个标签。每轮在实际 RPS 落入配置容差、请求 p99 达标的调度器中比较后台吞吐。三轮至少独占第一两次即可确定多数胜标签。由多批重复组成的配置要求赢得过半轮次，且至少赢两轮。若没有赢家，p99 上限从生效配置值（本归档 30 ms）每次增加 5 ms，直到得到赢家或候选集合无法再扩大。
- 若多数胜规则仍未选出赢家，按各调度器技术有效且成绩完整的轮次计算实测 `avg_rps` 中位数，取唯一最小者作为兜底标签。该规则不要求前台达标。最低值并列或无可用成绩时，标签留空。标签来源和实测 RPS 中位数记录在 `label_evidence.csv`。

## 产物和模型接口

提取目录包含 `dataset.csv`、`feature_schema.json`、`label_evidence.csv`、`run_evidence.csv`、`configurations.json` 和 `coverage.json`。用 `run_id` 关联训练行和实测记录，用 `config_id` 确认对照配置。

训练目录包含模型、配套 schema、`tree.txt`、逐行留出预测 `predictions.csv` 和 `validation.json`。验证按完整配置分五折。报告用同批同轮的固定策略实测成绩估算表现，按原始 RPS 和 p99 上限核验达标率，只在当前策略和预测策略都达标的配对内比较后台吞吐。

`PolicyPredictor.load(Path(...)).predict_policy(current_policy, samples)` 从可信本地训练目录加载模型，接受同一调度器期间按时间排序的 `Agent.Model.features.Sample` 序列。每条样本包含单调时钟时间戳、`dt_s`、指标值和每项的状态与读数边界。调用方可用 `bounds=(start_ns, decision_ns)` 限制历史范围。模型用最近的同规格窗口预测，返回 `predicted_policy`；窗口不可用时返回空推荐及原因。

切换层的接口签名、返回值及接入流程见 [模型与调度器切换接口 v1](SWITCHING_INTERFACE.md)。
