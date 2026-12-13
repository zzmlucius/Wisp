# openEuler Finegraintest 原始数据

`finegraintest/` 保留来宾结果目录下 11 个正式队列及其原有层级。

| 场景 | 配置数 | 尝试数 |
| --- | ---: | ---: |
| 混合，125 到 2000 RPS，步长 125 | 144 | 1728 |
| 纯前台，125 到 2000 RPS，步长 125 | 48 | 576 |
| 纯后台，sysbench 4、8、14 线程 | 3 | 36 |

每种配置包含三轮，每轮保存四种调度器各自的成绩。可从 `round-results.csv` 按配置、轮次、调度器查询目标和实际 RPS、请求 p99、后台 events/s、原始有效性及技术有效性。`config_path`、`summary_path` 和 `workload_path` 都是相对于本目录的路径。原始成绩保存在各批的 `summary.csv`，有效配置保存在同目录的 `mixtest.json`，逐次采集保存在对应运行目录的 `finegrain-workload.csv`。有 1 次尝试没有生成该文件，汇总表保留该尝试的成绩、错误及空采集路径。

**0 RPS** 对应脚本的 `--baseline back`。它只运行 sysbench，不启动 schbench，配置中的 `rps` 是 JSON `null`。汇总表的目标 RPS、实际 RPS 和请求 p99 留空。纯前台没有 sysbench，后台 events/s 留空。

生效配置记录 CPU 列表、前后台线程数、`latency_limit_us` 和 `rps_tolerance`。`rps_tolerance` 是相对比例，0.02 表示实际 RPS 必须在计算目标值上下 2% 的范围内才算 RPS 达标。各次原始 `valid` 标志按当时的脚本判定保留，可用实际 RPS 和请求 p99 另行计算前台是否达标。
