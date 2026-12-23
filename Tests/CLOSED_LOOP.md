# 从采集间隔到真实闭环

## 本轮入口 · 双窗候选 RC1

**已完成开发拟合、原始代价复核与候选封存。待运行 openEuler 真实闭环。** 本轮不需要重做标定。旧版四场景流程保留在下方，供复现上轮结果使用。

启动 14 vCPU 的 openEuler 24.03 LTS-SP3 虚拟机，确认使用 `6.18.66-wisp618`。Fedora 保持插电、沿用上轮的电源模式，避免其他高负载任务。在 **Fedora 桌面终端** 运行以下命令。实测会切换整个来宾的 CPU 调度器。

```bash
cd /home/lucius/Documents/code/Wisp
bash Tests/night1.sh --candidate=Agent/Model/results/night1.wXmuQLQn/dual-rc1 --allow-switch
```

- 默认核验一轮，共 30 场，负载和冷却合计 75 分钟，另计初始化、切换和恢复。建议预留约 1.5 小时。
- 三轮对照在同一命令后加 `--three-rounds`，共 90 场，负载和冷却合计 225 分钟，建议预留约 4.5 小时。使用独立的固定顺序，前面一轮不会合并进去。时间充足可以直接跑三轮。
- 将 `--allow-switch` 换为 `--preview` 仅做 Fedora 本地预览。核对策略编号以 `7b7f0798938c` 开头，协议编号以 `4c1297ebe426` 开头。
- 默认连接 `root@192.168.122.220`。只在启动时按提示依次认证 SSH 和来宾 wisp 的 sudo。看到 **启动认证完成，可以离开** 后保持虚拟机、终端和网络在线。后续 SSH 复用连接、sudo 每 30 秒非交互刷新，取回禁止交互。连接或授权失效会报错，按启动时打印的命令手动取回。

### 场景设计

每场运行 schbench 前台和 sysbench CPU 后台。三个点按前台线程、后台线程、目标 RPS 表示。A 为 `14/4/650`，B 为 `4/14/300`，C 为 `4/8/300`。各点来源于开发数据，用于复核策略动作，不能用来证明未知负载泛化。

| 轨迹 | 想验证什么 | 关键证据 |
|---|---|---|
| A | 前台并发高、后台轻，起点已经合适时能否保持 | 有模型支持的保持次数、误伤次数 |
| B | 前台线程较少但后台争抢强，冷启动能否尽快救回 | 建议时间、首次观测目标时间、整段 P99 |
| C | 两个开发时段四种策略均达标，是否过度调节 | 前台风险、后台收益和无收益切换 |
| A → B → A | 压力突升后能否切出并及时返回 | 双向机会、漏切、恢复时长、整段损失 |
| B → A → B | 改变起始条件，检验反复识别 | 只把后两段计作变化响应，关注第二次高压 |
| A → C → A | 与 A → B → A 的 RPS 和前台线程轨迹相同，仅中段后台线程减少 | 负载变化但未必需要切换，防止按 RPS 或时间机械切换 |

每组比较无 Agent 的 default、LAVD、BPFLand、Rusty 和一个从 default 起步的真实 Agent。每轮打乱场景，按打乱后的策略顺序循环轮换位置。五方各自运行相同轨迹。段长 60 秒，每场之前冷却 30 秒。段间重启两种负载，同场 Agent 保留状态，场间恢复 default。场景代号、时间表和固定策略得分只进入测试器。Agent 只读实时观测与自身策略状态。

### 判读与冻结

1. **先核对完整性。** 脚本自动取回到 `bench/overnight/showcase.XXXXXXXX/`。打开 `report.html`，用 `report.md`、`phases.csv`、`report.json` 和原始轨迹复核。检查 `status.json`、五方可比数、恢复状态、决策日志和窗口异常。核验一轮应有 12 个配对阶段，三轮 36 个。缺测、越界动作、无可用决策和模型无支持分别解释。发生 `quality_stop` 时先定位原因，保留低分与缺测，不能据此宣布获胜。
2. **整段为主。** 无预热裁剪。每段同时要求实际 RPS 在目标 ±2% 内且请求 P99 ≤ 30 ms。用五方共同有效的同轮同阶段比较达标数，相对 default 和全程最佳单一固定策略分别列出差值。仅在双方达标时对比后台事件率。分轮看结果是否一致。各段相关，不能把 5 秒窗当独立重复。缺测时另报所有计划段在最有利和最不利赋值下的达标率差范围。
3. **行为解释。** 当当前策略对应的固定臂未达标且至少一个其他臂达标时，才算救回机会。当前策略达标、其他合格臂后台优势均不超过 5% 时，检查主动保持。15 秒抵达率只计负载变化后的机会，未抵达保留在分母。冷启动单列。分开核对建议、动作发起、控制器首次观测目标、稳定确认四个时刻。首次观测受轮询延迟影响。切到达标调度器仍可能整段失败。
4. **恢复过程为辅。** 五方都用相同的插桩 schbench，独立构建，保留原生统计。插桩有开销，不与旧轮未插桩成绩直接相减。用单调时钟对齐前后台共同运行起点，取前 55 秒的 11 个不重叠窗口，留出退出边界，保留首窗。每窗用实际完成请求数和原生延迟桶复算吞吐及 P99。末次动作首次观测后，连续两个完整窗口达标才确认恢复，时间取第二窗结束。前台退出过晚仅在其为唯一异常、原始日志与全量请求匹配、共同覆盖充足时保留辅助统计，整段仍缺测。
5. **定版。** 一轮只验链路和行为。三轮结果完整后复核相对两个基线的整段改善、前台退化和变化场景表现。未超过最佳固定策略时如实报告。只有在决定保留同一快照后，再独立执行 `holdout`、`transfer`，用 `Tests.policy_report` 的 `--policy` 指向该目录下的 `policy`。只报告单快照结果，盲测与开发分开，不根据盲测调整参数。测试完成不等同于自动发布。

### 复现候选

`Tests.dual_study` 只从双时段 boundary 开发记录拟合，读取已完成的采样标定，重新核对 24 场切换原始记录。模型保留状态向量和配对动作收益。2 秒与 5 秒分别按每次运行的窗口中位数形成原型，按配置和时段分组验证。比较新旧模型时共用原映射，避免将完整开发集的代价注入分折。静态来源视作已驻留，实际轨迹按真实时钟重新执行驻留限制。

| 开发检查 | local-pressure | dual-pressure |
|---|---:|---:|
| 留一时段，四种起点合计达标 | 43/48 | 43/48 |
| 留一配置，四种起点合计达标 | 38/48 | 38/48 |
| 留一配置，default 起步达标 | 11/12 | 11/12 |
| 前一时段训练且留出配置 | 17/24 | 17/24 |
| 旧闭环 B 同段同目标建议，中位秒 | 6.71 | 3.84 |
| 旧闭环返回 A 的建议 | 5/6 | 6/6 |

回放只比较每个已观测策略期间的首次建议，在真实确认点重启，不能推算另一条轨迹的实际成绩。留出 A 后仍缺少相近的回切训练样本。短窗只用于预测前台净改善至少 0.5、风险至多 0.1 的动作。切换窗口时重置 EMA 和确认。SCX 可运行队列容许最多两个线程的额外波动，条件是 CPU 和 PSI 距离不超过训练半径的一半。

保留 1 秒采集和决策、EMA 系数 0.4、连续两次确认、切换后驻留 30 秒。只允许已标定的 default ↔ LAVD。按 30 秒收益期，在各方向重复获益的目标点上取三组损失中位数。切入 LAVD 的前台和后台等效损失分别约 10 秒和 0.790 秒，回到 default 分别约 0 秒和 0.082 秒。损失已包含执行开销，不能再次扣除。这是开发条件下的估计。

以下命令用于从现有本地归档重新生成独立候选。目录必须是新的。冻结的 `policy.json` 绑定模型、特征、采集和映射，`protocol.json` 另绑定开发报告、运行源码、VM 配置、场景顺序和计分规则。模型和原始数据继续由 Git 忽略。修改运行源码后须另建候选并复核。

```bash
Agent/Model/results/.venv/bin/python -m Tests.dual_study \
  --output Agent/Model/results/night1.wXmuQLQn/dual-rebuild
```

## 上轮基线与标定复现

在 openEuler 24.03 LTS-SP3、`6.18.66-wisp618`、CPU 0–13 复测。前台 schbench 和后台 sysbench CPU 使用同一份 VM 配置。三项实验使用相同负载点，分别回答“什么时候决定切”“发起切换后多久值得”和“整个阶段是否真的更好”。

| 阶段 | 做法 | 预算 | 主要证据 |
|---|---|---:|---|
| 定点 | 两个时段验证四种固定策略 | 110 分钟，已有合格结果可跳过 | 是否有稳定的保持、救回和返回机会 |
| 采集 | 保持 default，观察三档采集时钟 | 42 分钟 | 首次同目标建议就绪、缺窗、CPU 占用 |
| 代价 | 两个点，各 3 组四场随机对照 | 每对调度器 50 分钟 | 前台达标秒、后台进度、双向净收益 |
| 闭环 | 四种场景，每组五种方式 | 1 轮 50 分钟，3 轮 150 分钟 | 整段成绩、保持率、抵达时间、往返与退化证据 |

已有合格负载点时，采集、首对代价和一轮闭环约 2 小时 22 分钟。正式三轮约 4 小时 02 分钟。以上另计准备、冷却以外的进程启停和恢复。新增调度器方向按模型建议频率排序，优先测最常使用的方向。

### 上轮开发数据

`night1.wXmuQLQn` 已完成两个边界时段，原始归档和宿主日志均已取回。12 轮全部四方可比。旧快照的独立迁移评估已完成，之后将这批记录用于开发拟合。见[分折方法、结果与复跑](../Agent/Model/docs/OUTCOMES.md#边界开发集的局部收益预测)。

### 一次完成标定和三轮闭环

由测试人员启动 openEuler 虚拟机。Fedora 保持插电，沿用上次的 `balanced` 模式，关闭其他高负载任务。在 **Fedora** 仓库根目录执行以下一条命令，**会切换整个来宾的 CPU 调度器**。

```bash
bash Tests/night1.sh \
  --calibrate=Agent/Model/results/night1.wXmuQLQn/boundary-portable \
  --resume=calibration.mq6AY0Vg --deliver --allow-switch
```

把 `--allow-switch` 换成 `--preview` 可在本地只读检查。启动时按提示先输入来宾 root 的 SSH 密码，再输入来宾 wisp 的 sudo 密码。看到 **启动认证完成，可以离开** 后即可休息。脚本复用 SSH 连接，每 30 秒在来宾非交互刷新 sudo 授权，自动取回也禁止提示密码。若授权失效会停止，取回失败可稍后手动取回。请保持终端、网络和虚拟机运行。预计 229.5 分钟，另计初始化、切换、恢复和可能的补测，建议预留 4.5 至 5 小时。

1. 复核并复用 6 场，补齐 18 场切换对照，观察 1000、500、250 ms 三档间隔。在默认调度器恢复后，若定时或采样窗口缺失，允许补测一次。切换前后台速度偏离超过可比范围时整对补测。原始尝试与原因存入分项目录的 `excluded/`。有效的低分会保留。
2. 通过标定检查后，固定模型与映射，按推荐间隔生成快照。连续跑稳定 A、稳定 B、A → B → A、B → A → B 三轮，比较 default、LAVD、BPFLand、Rusty 和 Agent，共 60 场。正式实测保留所有结果。内核状态异常、授权失效或标定不完整时会停止。
3. 结束后自动尝试取回。新的 `bench/overnight/calibration.XXXXXXXX/` 中，`status.json` 记录标定进度，`delivery.json` 记录全流程进度。通过复核会生成 `Wisp-results.tar.gz` 和 `SHA256SUMS`。打开 `showcase/report.html` 查看对照，`showcase/phases.csv` 可逐段核对。结果包包含冻结快照和复算闭环所需的记录，不包含认证日志。完整标定原始证据留在本地归档。

如果自动取回失败，按终端打印的实际目录名执行取回命令，再运行 `python3 -S -m Tests.delivery bench/overnight/calibration.XXXXXXXX`。本机已有完整归档时只需复核，不要重新启动测试。若实测缺少五方可比阶段，先查看诊断报告，不会生成完整结果包。

### 单独继续标定

启动专用 openEuler 虚拟机，保持宿主电源模式与上次一致。在 **Fedora** 仓库根目录执行。第一条命令只检查本地归档，第二条会实际切换来宾调度器。

```bash
study=Agent/Model/results/night1.wXmuQLQn/boundary-portable
bash Tests/night1.sh --calibrate="$study" --resume=calibration.mq6AY0Vg --preview
bash Tests/night1.sh --calibrate="$study" --resume=calibration.mq6AY0Vg --allow-switch
```

原归档中 6 场通过复核。第 7 场缺少原始校验记录，从第 2 组 LAVD → default 重测。剩余 18 场切换对照约 37.5 分钟，三档采集间隔约 42 分钟，另计初始化、切换和恢复。续测写入新目录，保留原归档。若再次中断，请用新取回的归档名续测。

只复用同一起始策略、同次启动内完成的保持与切换配对，检查原始证据、切换前后台速度、快照、负载、内核和实验程序。若同组两对来自不同时段，目标稳态损失估计可能受时段差异影响。采集间隔实验会完整重跑。

标定时，若唯一异常是 schbench 延迟退出，脚本会复核原始日志与双负载覆盖范围。切换实验必须覆盖动作后的完整 60 秒，采集实验要求覆盖至少 99% 的 60 秒窗口。报告标明延迟退出的场次。正式闭环的整段判定规则保持不变。

### 从头标定

仅在需要重新跑完全部 24 场时使用下面的命令。第一条只在本机检查 JSON 快照、开发报告和唯一的双向候选，第二条才运行真实实验。

```bash
study=Agent/Model/results/night1.wXmuQLQn/boundary-portable
bash Tests/night1.sh --calibrate="$study" --preview
bash Tests/night1.sh --calibrate="$study" --allow-switch
```

- 默认来宾为 `root@192.168.122.220`。启动器复制运行代码、实验配置、开发报告和 JSON 快照到来宾的独立目录。原始归档和训练环境留在 Fedora。使用来宾已有的 Collector、原版 schbench 及构建记录、gcc、sysbench、三个 SCX 和系统 Python。模型推理无需在来宾安装 sklearn、XGBoost 或 LightGBM。
- 标定需要编译诊断副本。启动器先校验 Fedora 的固定版本 `schbench.c`，只将这一份源码随包发送，在来宾独立目录中复核并编译。来宾原版程序继续用于采样和闭环。若 Fedora 缺少源码，会尝试使用来宾已有源码。两边均缺少时，在 Fedora 仓库根目录运行 `./Bench/Schbench/build-schbench` 后重试。
- **会实际切换整个来宾的 CPU 调度器。** 首先测 default ↔ LAVD 的四臂代价，接着在 default 上观察 1000、500、250 ms 三档间隔。最后按相同负载和方向联合分析。约 92 分钟，另计初始化、切换和恢复。技术失败会中止并保留现场。中间没有 Agent 自动调度的正式闭环比赛。
- 保持终端打开，按提示输入 SSH 和来宾 wisp 用户的 sudo 密码。结束时尝试取回，可能再次要求 SSH 密码。宿主的 `bench/overnight/calibration.XXXXXXXX.txt` 记录手动取回命令。同名目录含 `status.json`、`transitions/report.md`、`sampling/report.md` 和 `calibration/report.md`。请先核对状态和两个分项报告，联合估计只描述从 default 出发的动作。
- 已执行一键标定时无需再做下面两项手动实验。需要诊断某个分项时可使用下方命令和新目录。

## 从 Fedora 接着运行闭环

以下步骤仅用于单独标定。使用 `--deliver` 时已自动执行三轮闭环，无需重复启动。单独标定成功后，终端会打印带实际目录名的下一条命令。**先查看采集和切换报告。** 标定归档中的 `policy/` 使用推荐间隔，继承原模型和映射。采集间隔变化时 `policy_id` 随之变化。联合估计没有给出持续净收益，依然可以通过闭环测量负载实际成绩。未实测的方向、负损失和确认时间都不直接写入 `switch_costs`。

在 Fedora 仓库根目录执行，将 `calibration.XXXXXXXX` 换成本次已取回的目录名。预览只读本地文件。实测会切换整个来宾的 CPU 调度器，结束时尝试自动取回。

```bash
archive=bench/overnight/calibration.XXXXXXXX
bash Tests/night1.sh --showcase="$archive" --preview
bash Tests/night1.sh --showcase="$archive" --allow-switch
```

默认先跑 1 轮，约 50 分钟，另计初始化、切换和恢复。若已决定直接做 3 轮，在实测命令末尾加 `--three-rounds`，约 150 分钟。三轮独立建档，不能把先跑的一轮作为其中一轮。只需跑所选的版本。

- 主机与来宾分别核对标定状态、报告摘要、负载点和快照。使用 `--calibrated` 时，不能再传入其他负载点、间隔或映射。若需修改映射做消融实验，使用下方手动冻结流程。
- 同一轮包括稳定 A、稳定 B、A → B → A、B → A → B，每条轨迹分别跑四个固定策略和 Agent。稳定 B 从 default 起步，先看切入后能否持续保持。变化场看切入和回切是否及时，整段达标分数保留冷启动和动作损失。
- 自动取回后在 Fedora 重建 `bench/overnight/showcase.XXXXXXXX/report.html`。核对每场 Agent 的 `trajectory.json` 及 `workload-meta.json`。模型、映射或间隔不符的场次列为技术缺测。开发负载点的成绩只能验证闭环行为。
- 如果取回被中断，按同名 `.txt` 中的命令手动取回。也可运行 `python3 Tests/after_night1.py status` 查看来宾目录。只取回已结束的归档，本地已有同名目录时拒绝覆盖。

## 1. 固定实验条件

在 Fedora 仓库根目录先做[达标边界测试](STAGED.md#达标边界测试)。快照目录、容量检查和取回流程见该节。已具备合格结果时直接使用。

```bash
bash Tests/night1.sh --boundary --preview
bash Tests/night1.sh --boundary --review=Agent/Model/results/night1.Lz0E9F7Q/policy-rehearsal
```

使用两个时段都技术有效、容量可比的结果。A 点优先选 default 稳定达标且值得保持的负载，B 点选 default 失守、同一个 SCX 重复达标的负载。若希望验证返回，还要检查 B 的胜者在 A 是否失守或落后。以下 `14/4/650`、`4/14/300` 为双时段开发归档中通过上述要求的两个点，格式为前台工作线程数/后台线程数/目标 RPS。不能把一次达标当作稳定分歧，也不能用本批演示点证明盲测泛化。

先在本地预览，三个计划都使用同一对点。只有实验编排与评分脚本知道阶段和负载参数。

```bash
python3 -m Tests.sampling_study plan --points 14/4/650 4/14/300
python3 -m Tests.transition_study plan --points 14/4/650 4/14/300 --other scx_lavd
python3 -m Tests.competition plan --profile showcase --points 14/4/650 4/14/300
```

## 2. 独立测量，再联合判断

在专用来宾部署**包含采集和切换实验改动的完整工作区**。准备[采集依赖](STAGED.md#采样间隔对照)、[诊断探针依赖](STAGED.md#定时切换代价)、`Bench/Mixbench/mixtest.vm.json` 和可信的全机压力模型快照。下例假定快照在 `results/dev-policy`，来宾 root 使用 Bash 委派给普通用户。每次选择新结果目录。第一项只观察 default，第二项会切换全机调度器。

```bash
cd /opt/Wisp
points=(14/4/650 4/14/300)
run_wisp_experiment() {
  systemd-run --quiet --wait --pty --collect \
    -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager \
    --working-directory=/opt/Wisp --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin \
    /opt/Wisp/.venv/bin/python -m "$@"
}
run_wisp_experiment Tests.sampling_study run --profile full --points "${points[@]}" \
  --model results/dev-policy --output results/sampling
```

采集保持 5 秒窗口、每秒决策一次。250 和 500 ms 的原始观测聚合回 1 秒。A → B → A 和反向各两轮，排除冷启动，按轨迹配对。先用同一映射设置，避免把确认次数、驻留时间或 EMA 的影响算进采集收益。读 `results/sampling/report.json` 中的 `recommendation`。

- 四组都齐全才推荐。以 1000 ms 为基线，先看 500 ms，再看 250 ms。至少 4 个同目标可比变化中，至少 75% 提前 0.5 秒，或者至少 3 组缺窗率降低 1 个百分点。
- 原来已就绪的目标不得丢失或改变。单核 Agent 和 Collector 合计 CPU 增幅中位数不超过 0.5 个百分点。建议变化率、越界率、缺窗率各自增幅中位数不超过 1 个百分点。未满足时保留 1000 ms。这是预设筛选规则，最终结果由闭环验证。

核对来宾恢复正常后在同一 Bash 会话执行。下例同时测 default 到 LAVD 以及反向。其他常用方向另选目录，例如用 `--base scx_rusty --other scx_lavd`。

```bash
run_wisp_experiment Tests.transition_study run --profile full --points "${points[@]}" \
  --other scx_lavd --allow-switch --output results/cost-lavd
```

同一负载连续运行 95 秒，第 30 秒发起动作，保持组不重载。对每个方向，比较“切入目标”和“留在起点”得到净变化，再与“一直运行目标”比较估算过渡损失。按 5、15、30、60 秒累积，保留负值和缺测。控制器确认耗时包含稳定等待，后台按逐秒速率估算，诊断探针只用于代价实验。正式闭环用原版负载。

净获益定义为前台达标时间增加，或两者前台全程达标且后台事件数提高超过 5%。同一方向、同一点的三次有效重复里，至少两次从某检查点起到后续所有检查点都净获益，才报告该最早检查点。没有证据时保持未测，不按零成本处理。

将两个完整目录放在同一机器上，在仓库根目录执行。可在 `--transitions` 后追加其他代价目录。

```bash
python3 -m Tests.calibration --sampling results/sampling \
  --transitions results/cost-lavd --output results/calibration
```

`results/calibration/report.md` 按负载点、方向和间隔配对。**预计所需阶段时长 ≈ 首次建议就绪时间中位数 + 动作后持续净获益的最早检查点**。第二项已经包含执行与确认，不能重复加。观察组一直运行 default，反向切换只在代价和闭环报告中评价。这个估算用于筛选有机会获益的阶段，不自动修改驻留时间或写入 `switch_costs`。

## 3. 冻结后验证

按[五方闭环说明](competition/README.md)冻结选定的间隔、映射和模型，核对 `policy_id`。在同一来宾使用预先确定的两个负载点和独立输出目录。如果要验证缩短间隔是否改善真实成绩，可先在开发轨迹上固定其他参数，分别用 1000 ms 和候选间隔各跑一轮。团队正式报告使用预先冻结的配置。

```bash
run_wisp_experiment Tests.competition run --profile showcase --rounds 3 --seed 618 \
  --points "${points[@]}" --model results/final-policy --allow-switch --output results/final
```

打开 `results/final/report.html`。先看五方共同有效的前台达标数，再看共同达标时的后台吞吐。稳定 A、B 看保持和迟切，双向轨迹看变化后 15 秒内抵达次数、未抵达机会、反复切换及整段成绩。15 秒仅为展示线。按 `report.md` 的退化链接复查原始记录。无有效决策、超出训练支持、缺测和无可切换机会分别解释。
