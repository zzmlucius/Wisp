# Wisp 分阶段实验

已有开发模型后，按[采集间隔、真实切换代价与五方闭环](CLOSED_LOOP.md)统一负载点、配对方向和计时口径。

目标环境为 **openEuler 24.03 LTS-SP3，6.18.66-wisp618，CPU 0–13**。本轮优先回答三个问题。同一工作量换个时间还会得到同样的排序吗？模型在没见过的并发组合下能否超过固定 LAVD？计入切换期间的损失后，Agent 能否提高前台达标率并保住后台进度？

**12 月 21 日的双时段达标边界测试已完成。该环境下一步运行[双向切换成本和采样标定](CLOSED_LOOP.md#当前环境的下一步)。** 新环境首次建立历史数据时，先跑 pilot 1，检查结果，再跑 coarse 1。约 3 小时 49 分钟就能判断数据质量和粗略的策略分歧。只有粗测表明局部加密有价值时再细测。

## 首晚一键运行

在 **Fedora 宿主的 GNOME 终端**进入本仓库。先启动已按[复现手册](../docs/openeuler-sp3-wisp618/README.md)准备好的 openEuler 虚拟机。默认 SSH 地址是 `root@192.168.122.220`。地址有变化时先执行 `export WISP_GUEST=root@实际地址`。只想看计划时加 `--preview`，不会连接来宾。

| 任选一条命令 | 顺序 | 正式尝试 | 来宾服务时限 |
| --- | --- | ---: | ---: |
| `bash Tests/night1.sh --pilot-only` | 初测 1 | 24 | 75 分钟 |
| `bash Tests/night1.sh` | 初测 1 → 粗测 1 | 140 | 4 小时 30 分钟 |
| `bash Tests/night1.sh --two-blocks` | 初测 1 → 粗测 1 → 初测 2 → 粗测 2 | 280 | 8 小时 |
| `bash Tests/night1.sh --rebase` | [独立容量验证](#独立容量验证)，正序和反序各一轮 | 48 | 2 小时 |
| `bash Tests/night1.sh --boundary` | [达标边界测试](#达标边界测试)，正序和反序各一轮 | 64 | 1 小时 50 分钟 |

[宿主脚本](night1.sh)将本地测试代码和 VM 配置传入来宾新建的 `/opt/Wisp/bench/overnight/night1.XXXXXXXX/`，复用来宾 `/opt/Wisp` 下的 schbench 构建和原生 Collector。无需提交代码或手动复制脚本。服务以 `wisp` 用户运行，首次启动按提示完成 SSH 和该用户的 sudo 认证。通过短测后，[首晚队列](night1.py)会真实加载、切换和卸载三种 SCX，和默认调度器对照。保持 SSH 及终端打开，宿主接电，不要合盖或手动挂起。

每段结束检查所有已完成时段的对照和缺测。单次 p99 超限会记入成绩，质量检查未通过则停止追加时段。启动时打印手动取回命令，同时保存在宿主仓库的 `bench/overnight/night1.*.txt`。来宾的 `output/status.json` 记录总体进度，`output/summary.txt` 记录各段报告，`output/queues/` 保存正式数据，`output/check/` 单独保存预检。初测、粗测计划结束时生成 `output/queues/round-results.csv`。独立验证和达标边界测试均不生成训练索引。两轮粗测都通过后会给出细测建议，不会自动加测。

### 取回和复核细测

在 Fedora 仓库根目录执行。用 `status` 中对应的 `next.*` 名称替换示例。已取回同名结果时，复核直接读取本地目录，无需再次认证。

```sh
python3 Tests/after_night1.py status
Agent/Model/results/.venv/bin/python -m Tests.review_refine next.j2keth9y --fetch
```

只想取回原始文件可执行 `python3 Tests/after_night1.py fetch next.j2keth9y`。结果保存在 `bench/overnight/next.j2keth9y/`。两种取回方式都不会启动新测试。复核输出在 `Agent/Model/results/next.j2keth9y/review/`。

- `quality_stop` 表示质量检查暂停了后续测试。复核只读已结束的时段，无需第二段、训练索引或已训练模型。先看 `summary.json` 中的四方可比轮次、各策略缺测原因和纯后台对照，再查 `attempts.csv` 中对应的 RPS、请求 p99、进程计时和技术错误。技术缺测与性能未达标分开统计。采样缺窗另外列入 `issues`。先查明原因，再决定是否重跑。
- 本地有首晚归档时，`matched.csv` 按完整配置 ID 和调度器对照首晚粗测。每个成绩取技术有效重复的中位数。压力三指标先在每次运行内对有效五秒窗口取中位数，缺测留空。首晚与本次纯后台各批速度的最大值与最小值之比超过 1.10 时，本次复核只输出诊断。若首晚归档缺失或配置无法匹配，跨时段可比性标为未知。
- 双时段 `completed` 且未发现上述漂移时，额外加载首晚对应的[历史压力模型](../Agent/Model/docs/DRIFT.md)，排除参与过训练的配置，分中心、邻近点和时段回放首次允许的动作。模型比较只统计四方都有成绩的轮次。复核不训练、不改映射、不处理盲测。

### 跨时段容量检查

在 Fedora 终端运行下面的第一条命令。来宾使用默认调度器运行 30 秒的 8 线程 sysbench CPU。它复用首晚工作目录，核对 CPU 集合、程序哈希及参数，无需调度器切换或来宾 sudo。第二条只预览带检查的细测计划。

```sh
python3 Tests/after_night1.py capacity night1.Lz0E9F7Q
python3 Tests/after_night1.py refine night1.Lz0E9F7Q --check-capacity --focus 14/14/1800 14/14/1050 --preview
```

预检分别比较每秒事件数和每 CPU 秒事件数，基准为首晚两段粗测首尾共四次 **default** 的中位数。任一倍率落在 1/1.10 到 1.10 之外时返回 1。预检用内核回收的进程 CPU 时间，首晚用后台 cgroup CPU 时间，10% 为粗筛线。结果保存在来宾单独的 `capacity.*/capacity.json` 和 `back.log`。预检通过也要保留正式队列的四方首尾对照。

独立的 `capacity` 命令收到完整结果后会自动写入 Fedora 的 `bench/overnight/capacity.XXXXXXXX/`，超出容差也保留。除来宾的两个文件外，[宿主采样](host_capacity.py)另写 `host.json`。在收到来宾开始与结束标记之间约每 500 ms 读取一次各核运行时间、频率、电源偏好、供电状态和包温度，缺失传感器留空。只记录测量数据，不保存 SSH 终端内容。宿主与来宾通过标记粗略对齐，存在传输延迟。

`host.json` 的 `summary` 对比首秒和第 3 秒后的忙核频率及来宾逐秒吞吐。忙核指采样间隔内忙时占比至少 60% 的逻辑 CPU，先对每个时刻的忙核取频率中位数，再对时段取中位数。频率快照和逐秒吞吐仅供排查，预检仍使用完整运行的最终计数。随正式队列执行的 `--check-capacity` 只在来宾留档。旧预检可从 `status` 查到，按目录名取回，例如 `python3 Tests/after_night1.py fetch capacity.7n1c23w9`。旧记录没有同步宿主数据，已有本地目录不会被覆盖。

若预检发现漂移，优先核对宿主供电、电源模式、频率限制、并发负载和 VM 配置。先恢复可比环境或单独建立新基线。去掉第二条的 `--preview` 会先预检，通过后才真实启动两个细测时段并切换调度器。预检失败时不会创建新细测队列。

### 独立容量验证

当宿主使用的核心或容量已经改变，先看[电源和核心记录](../Agent/Model/docs/DRIFT.md#宿主电源模式与实际使用的核心)。要在新环境继续开发，可在 Fedora 终端运行以下命令。它使用新建的目录和当前测试代码，实际切换来宾调度器，无需重跑首晚或反复尝试 8 线程预检。

```bash
bash Tests/night1.sh --rebase --preview
bash Tests/night1.sh --rebase
```

每段预算 42.5 分钟，两段合计 85 分钟，另加启动和短测。先用 14 线程纯后台覆盖全机，再测 `14/14/300`、`14/14/650`、`14/14/1050`、`14/4/650` 四个混合点，最后复测纯后台。第二段反序。650 RPS 同时覆盖轻、重后台，1050 是与首晚重叠的工作量。档位是探索值，未按 8 线程速度等比例外推 14 线程上限。

四方可比率低于 70%、四策略纯后台每 CPU 秒事件数的批中位数相差超过 10%、default 对照缺失、配置不一致或任一速度最大值与最小值之比超过 1.10 都会暂停。每段结束都检查已完成的全部时段。新对照只用于本次开发验证，不合并旧的 8 线程对照，不生成训练索引。两段均通过后再对同配置做策略快照回放。四个点只能帮助定位高压分歧与缺测，不能作为盲测结论。

用脚本输出的目录名替换下面的示例。在宿主本地，所有新版 `night1.sh` 运行都会另存同名 `.host.jsonl`。开头记录来宾和宿主的时钟读数、宿主内核、CPU 分组与 intel-lpmd 包版本。此后约每 5 秒记录 TuneD、供电状态、逐核频率及 CPU 计数。时钟差包含连接延迟，超长挂起或校时后需重新核对。来宾占比统计宿主上所有虚拟机，多台并行时无法单独归因。此文件在来宾结果目录旁，无需额外取回。

```bash
run=night1.XXXXXXXX
python3 Tests/after_night1.py fetch "$run"
python3 Tests/host_capacity.py "bench/overnight/$run.host.jsonl"
q="bench/overnight/$run/queues"
python3 -m Tests.stage_report "$q/rebase-block-01" "$q/rebase-block-02"
```

若首段中止，仅传第一段给 `Tests.stage_report`。对照 `Tests.policy_report` 时同样传入两段目录和可信的 `--policy`、全新 `--output`，省略 `--reference`。该报告的 `attempts.csv` 单列工作负载实际获得的 CPU 核数与来宾 steal 占比。旧 `capacity.*` 可以用 `python3 Tests/host_capacity.py bench/overnight/capacity.ymb6u18o/host.json` 离线复查，未采集的字段保持未知。

已有[四份开发快照](#开发集影子对照)时，在 Fedora 仓库根目录可以一次完成取回、宿主记录检查和回放。把 `night1.XXXXXXXX` 换成本次独立验证的目录名。仅在本地还没有同名归档时，`--fetch` 才通过 SSH 下载。已有归档可省略该参数。

```bash
Agent/Model/results/.venv/bin/python -m Tests.review_rebase night1.XXXXXXXX --fetch \
  --snapshots Agent/Model/results/night1.Lz0E9F7Q/policy-rehearsal
```

脚本不启动负载，不更新模型。默认输出到 `Agent/Model/results/<本次目录名>/rebase/`，复核时另传新的 `--output`。状态为 `quality_stop` 时保留已完成时段的诊断，不做策略比较。宿主统计中的来宾计数覆盖率表示有效 CPU 计数间隔所占的时间比例。计数倒退、缺失或大于该段总增量时，该段不参与来宾占比的分子或分母。

### 达标边界测试

[12 月 21 日的验证](../Agent/Model/docs/DRIFT.md#独立验证的来宾结果)中，14/14 组合降到 300 RPS 时所有策略的 p99 仍超限。保留 schbench locking、sysbench CPU、30 ms、目标 RPS ±2% 和同步预算，改变前后台线程数。仍用 14 线程纯后台做首尾对照。两段各预算 55 分钟，另加启动和短测。

| 前台 / 后台 / RPS | 想验证的问题 |
|---|---|
| 4/8/300、4/14/300、8/8/300、8/14/300 | 固定请求速率，分别改变前台并发和后台竞争，寻找 default 失败而 SCX 达标的轮次 |
| 8/4/300 | 减少后台竞争，检查是否出现至少两种策略达标、可以比较后台收益的轮次 |
| 14/4/650 | 复测上次仅 default 达标的条件，检查 SCX 起步能否给出正确返回建议 |

在 Fedora 终端运行。第一条仅预览。第二条使用已准备好的[四份可信快照](#开发集影子对照)，启动前验证快照，测试结束或质量中止后取回并复核。SSH 可能在结束时再次要求输入来宾密码。

```bash
bash Tests/night1.sh --boundary --preview
bash Tests/night1.sh --boundary --review=Agent/Model/results/night1.Lz0E9F7Q/policy-rehearsal
```

没有快照时可省略 `--review=...` 单独测试。稍后按[独立容量验证的取回步骤](#独立容量验证)运行同一个 `Tests.review_rebase` 命令，程序按计划自动识别阶段。结果保存在 `Agent/Model/results/<本次目录名>/boundary/`。两段完成、各段四方完整至少 5/6 且独立容量检查通过后才比较模型。不合并 `rebase` 和 `boundary` 的结果。若没有可救回或共同达标的轮次，应报告对应能力未测得。

### 采样间隔对照

运行 `python3 -m Tests.sampling_study plan` 预览。正式实验需要完成容量排查，准备好 Wisp 来宾的完整仓库、VM 配置、核心 Collector、模型依赖、`gi` 和已复制的可信压力模型。下例在来宾 root 终端通过 systemd 委派给普通用户，只观察默认策略。需确保 wisp 可以写入结果目录。

```sh
cd /opt/Wisp
systemd-run --quiet --wait --pty --collect \
  -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager \
  --working-directory=/opt/Wisp --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin \
  /opt/Wisp/.venv/bin/python -m Tests.sampling_study run --profile full \
  --model Agent/Model/results/night1.Lz0E9F7Q/activity/recent-pressure-outcome-forest \
  --output results/sampling-full
```

- `full` 对 300 → 1400 → 300 和反向轨迹各跑两轮。三档间隔为 250、500、1000 ms。首轮随机设置顺序，第二轮反序。按每段 60 秒和每条轨迹前冷却 30 秒计算约 42 分钟。可用 `--profile smoke` 和单独的输出目录联调，约 7.5 分钟。两个阶段之间会重启负载进程，Agent 和采集器连续运行。模型看不到 RPS 和阶段边界。
- 每秒做一次判断，窗口固定为 5 秒。按两个负载共同运行的真实区间评分。第一次有效输出可能包含上一段数据，另报首次完全位于新阶段的窗口、首次有训练支持的完整窗口和首个通过确认的建议。首段冷启动不纳入阶段变化配对。建议就绪不代表实际发生切换。
- `report.md` 和 `report.json` 保存实际采样间隔、单核 CPU 占用、缺窗率和相邻有效窗口的执行建议变化率。Agent CPU 时间扣除测试进程管理，Collector 单独按回收时的 CPU 时间统计。缺窗包括被丢弃且未写入决策日志的时隙。越界保持单列。只有三档均有有效轨迹的组参与配对，技术错误保留原因。若某项响应未出现，报告配对分母，不将其计成零延迟。
- 可在本地运行 `python3 -m Tests.sampling_study report results/sampling-full` 从原始记录重建报告。优先比较同一轨迹下的缺窗、支持率、延迟和开销。未见稳定收益时保留 1000 ms。
- 使用结果模型的新观察目录会自动执行[同一日志的映射回放](../Agent/Model/docs/OUTCOMES.md#一份观察日志对照多组映射参数)。每档采样间隔只需原计划的轨迹，映射变体不额外启动负载。先连续回放整段，再按真实负载时刻分段，避免边界信息进入决策。`report.json` 中的 `mappings` 和 Markdown 表格排除冷启动，按间隔给出首次目标相同时的就绪时间差、新增或失去就绪的阶段数、改换目标次数及稳态建议变化次数差。保持 default 的观察不能验证真实回切和切换代价。

## 1. 预算和取舍

| 阶段 | 每个时段的混合点 | 两个时段合计尝试 | 两个时段合计预算 | 用途 |
| --- | ---: | ---: | ---: | --- |
| `pilot` | 4 | 48 | 1 小时 25 分 | 复核旧档位反常结果，检查机器漂移 |
| `coarse` | 27 | 232 | 6 小时 13 分 | 覆盖 9 组线程和 3 档压力，筛选模型和细测点 |
| `refine` 可选 | 每个中心 3 点，最多 18 | 40–160 | 1 小时 13 分至 4 小时 20 分 | 同点复测，加测中心上下各 10% |
| `holdout` | 9 | 88 | 2 小时 28 分 | 冻结后验证未见过的线程组合 |
| `transfer` 可选 | 9 | 88 | 2 小时 28 分 | 在同一组盲测点上关闭 schbench locking |

时间来自 [旧归档](../TestData/README.md)。按混合队列内连续两批 `results` 目录的 UTC 启动时间相减，8 个队列共 136 个间隔。原来每批 12 次加批间休息，中位数 866.6 秒，p95 为 877.8 秒。扣除 45 秒批间休息，按 p95 推算单次约 69.4 秒。新队列每批只跑四种策略各一次，暂按 **375 秒/批，再加每队列 5 分钟** 预算，包含批间休息及额外余量。表格逐项向上取整，合计按秒计算。首次单轮实测后用 `status.json` 的起止时间更新估算。预览显示的是预算，预检显示的是配置等待时间下限。

- **只做诊断**可在 42 分 30 秒停下。加第一轮粗测共 3 小时 48 分 45 秒。只有一次观测时只报告现象。
- **推荐**按 `pilot 1 → coarse 1 → pilot 2 → coarse 2` 跑完开发段，耗时约 7 小时 38 分。中间隔着别的负载就能拉开重复时段，无需空等一夜。冻结模型和阈值后跑两轮 `holdout`，静态共 368 次、10 小时 05 分。加 3 小时动态验证、15 分钟首次联调和 1 小时离线分析，约 **14 小时 20 分**。
- **有余量**时，先从粗测报告选 1–2 个中心，最多 6 个。全部细测须在冻结前完成。若计划跑 `transfer`，冻结后按 `holdout 1 → transfer 1 → transfer 2 → holdout 2` 平衡顺序。五个静态阶段全部跑满共 616 次、16 小时 52 分 30 秒。加上动态、采样、额外的转换与跨应用实验、首次联调和分析，约 27 小时机时。跨应用需要先补工具，预算不含开发和部署。
- **72 小时是从首次预检起算的墙钟预算**，含等待、补测和分析。建议 36 小时内结束常规实验，最多另留 12 小时处理故障和复核，余下 24 小时留给环境延误和整理。每个新时段开始前按实测速率核算剩余时间，先保留盲测、动态验证和整理时间。放不下完整时段就跳过可选项。脚本逐段启动，未设置全局自动倒计时。

## 2. 为什么这样取点

[历史分析](../docs/wisp_review/workload.md)中，原来 250 的倍数和补测档位几乎没有同时段对照。14 前台、4 后台在 500 RPS 时仅 3/12 严格达标，625 RPS 却有 12/12。旧混合试验共 432 轮，只有 247 轮四方都技术有效，其中 76 轮全部不达标。继续均匀填满更细的网格很难查明这些现象。

1. **区分时段和压力。** `pilot` 固定 14/4，重跑 500、625、1500、1625。每个时段都覆盖这四档。比较同档跨时段和同时段相邻档位。若两个时段结论相反，可在开发段加 `pilot 3`，再用 42.5 分钟。记录宿主其他任务、电源、频率限制、来宾 steal 和 CPU 拓扑，条件不一致时分开报告。
2. **按并发度选粗测范围。** 旧纯前台 default 下，4 worker 在 1000 RPS 有 2/3 满足吞吐要求，1125 已为 0/3。8 worker 在 1375 为 3/3，1500 为 1/3。14 worker 在 2000 仍为 3/3，容量上界未知。混合时争用更早出现，因此以下三档向中低压倾斜。它们是试探值，不能解释成已经测准的容量百分位。
3. **留出新的组合。** `holdout` 的线程组合和 RPS 均不参与开发。`transfer` 只改变前台锁行为，检查同一工具内部的迁移。要支持跨应用结论，还需第 5 节的独立应用实验。

| 阶段 | 前台 worker | 后台线程 | 目标 RPS |
| --- | ---: | --- | --- |
| coarse | 4 | 4、8、14 各跑一遍 | 220、450、800 |
| coarse | 8 | 4、8、14 各跑一遍 | 350、800、1250 |
| coarse | 14 | 4、8、14 各跑一遍 | 450、1050、1800 |
| holdout / transfer | 6 | 10 | 280、620、960 |
| holdout / transfer | 10 | 6 | 410、910、1410 |
| holdout / transfer | 12 | 12 | 430、980、1530 |

[阶段定义](staged.py)将奇数时段的配置按固定种子打乱，下一偶数时段反序，平衡每个点在队列中的早晚位置。每个时段首尾各插一批相同的纯后台 8 线程 sysbench。每批由 Mixbench 独立随机排列 default、LAVD、Bpfland、Rusty，种子和顺序见 `metadata.json`。每次负载 30 秒、冷却 30 秒、调度器稳定等待沿用 VM 的 5 秒，批间 45 秒。采样固定 1 秒，避免把采样频率也变成实验变量。

## 3. 运行和阶段检查

仓库根目录可直接预览，不启动负载、构建或切换调度器。

```sh
python3 Tests/Finegraintest.py --stage pilot --block 1 --preview
python3 Tests/Finegraintest.py --stage coarse --block 2 --preview
python3 Tests/Finegraintest.py --stage refine --focus 8/14/800 14/8/1050 --preview
python3 Tests/Finegraintest.py --stage holdout --preview
```

实跑前按 [来宾复现手册](../docs/openeuler-sp3-wisp618/README.md) 准备工具、用户和 BPF，并确保宿主保持唤醒。VM 模板的相对路径从 Mixbench 目录解析。下面在来宾 root 终端执行，测试进程以 `wisp` 身份运行。每条 `run_wisp_stage` 独立执行，先检查上一步结果。

```sh
cd /opt/Wisp
test -f Bench/Mixbench/mixtest.vm.json || cp docs/openeuler-sp3-wisp618/mixtest.vm.json Bench/Mixbench/mixtest.vm.json
uname -r

run_wisp_stage() {
  systemd-run --quiet --wait --pty --collect \
    -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager \
    -p RuntimeMaxSec=4h -p TimeoutStopSec=90s -p KillMode=mixed \
    --working-directory=/opt/Wisp --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin \
    /opt/Wisp/Tests/Finegraintest.py --headless \
    --config /opt/Wisp/Bench/Mixbench/mixtest.vm.json "$@"
}

run_wisp_stage --stage pilot --block 1 --check-ready
run_wisp_stage --stage pilot --block 1
```

`--check-ready` 会在最低 RPS 混合点实跑一次并核验调度器加载卸载，不计为正式样本。实际队列位于 `Bench/Mixbench/bench/results/finegraintest/<时间戳>-<PID>-pilot-block-01/`。`group.json` 记录顺序和预算，`status.json` 记录进度。检查阶段和正式队列可能同后缀，按正式输出的完整路径选择。退出码 1 可能表示有超限成绩，先看 `status.json`。只接受 `completed` 或 `completed_with_invalid_results`。中断和控制器故障先核验恢复默认调度器，再重跑该时段，避免按分数挑结果。

在仓库根目录运行[阶段报告](stage_report.py)，参数用实际队列路径替换。只分析成绩时无需模型依赖。多个时段应位于同一父目录。

```sh
python3 -m Tests.stage_report "$pilot1"
# 每段都检查。两轮粗测完成后一起运行，得到细测建议
python3 -m Tests.stage_report "$coarse1" "$coarse2"
```

- 报告的 `+` 表示技术有效、实际 RPS 落在目标 ±2% 内且请求 p99 ≤ 30 ms，`-` 表示技术有效但未达标，`?` 表示缺测。保留全失败和全通过的轮次。分别列出各策略的缺测数，缺测不能当作性能失败。比较模型和固定策略时共用四方可比轮次。
- 纯后台每批取四策略的 `总事件数 / 该后台进程的 CPU 秒` 的中位数。若对照缺失、所选时段对照的最大值与最小值之比超过 1.10，或任一时段混合点的四方可比率低于 70%，报告返回 1 并暂停推荐细测。显式指定 `--write-index` 时仍完整导出所选开发数据，保留低质量时段供排查。两个阈值为初始排查线。优先核对宿主争用、steal、前台计时超限与采集缺口。旧数据有 297 次混合技术失败，default 占 146 次、LAVD 只有 6 次，需把这种不均衡单独披露。保留原始失败记录，不能放宽门槛刷通过率。
- 同一组 `coarse` 的两个以上时段通过检查后，取每段都可比的点。优先选四策略达标情况有分歧的点，再看跨时段达标集合是否改变，以及共同达标者之间的后台吞吐差距。始终全失败、或全通过且后台差距中位数不到 5% 的点不加测。每组线程最多一个中心，总数不超过 6。若同组全部档位都失败，先复核单侧容量和技术错误，避免在不可行区加密。
- 例如报告推荐 `8/14/800`，用 `run_wisp_stage --stage refine --block 1 --focus 8/14/800`，下一时段仅改为 `--block 2`。测 720、800、880，每个时段约 36 分钟。优先检查新增点是否重现原先的分歧。没有推荐就结束开发段。

## 4. 训练和盲测

先用已有的 Pairwise S、联合森林、LightGBM 和 XGBoost 在粗测上回放，观察哪些模型值得训练。比较时使用相同特征视图和可比轮次。若用新开发数据训练，把选中的完整开发队列复制到**独立的空归档目录**。下方 `dev1`、`dev2` 指向该目录下的两轮粗测，也可再传入试测或细测队列。`--write-index` 仅新建共同父目录的 `round-results.csv`，拒绝覆盖和纳入盲测。旧 `TestData` 单独保留。

```sh
python3 -m Tests.stage_report --write-index "$dev1" "$dev2"
python3 -m Agent.Model.pairwise.prepare_pairwise --results-dir "$(dirname "$dev1")" \
  --output-dir Agent/Model/results/staged/dataset
python3 -m Agent.Model.outcomes.train --dataset-dir Agent/Model/results/staged/dataset \
  --model joint-lightgbm --output-dir Agent/Model/results/staged/joint-lightgbm
```

使用已安装[模型依赖](../Agent/Model/docs/JOINT.md)的 Python。生成数据集至少要 5 个不同的混合配置，单独 `pilot` 仅适合诊断。以 `config_id + batch_id + round` 组织同轮监督，先按配置分组再展开有向 Pair。保留不同时间的重复和策略缺测掩码。每段只有一轮，不能仅按 `round=1` 跨批配对。首轮粗测可为联合模型提供动作监督，若尚未产生稳定的成对赢家，`pairs.csv` 只有表头。要重训旧 Pairwise 仍需同点重复获得一致票。旧 `--period-split` 要求配置不跨时段，本设计刻意重复配置，勿套用旧切分。若同一中心附近做了细测，内部评估应整组留出这些近邻。以最终整组盲测为准。

### 保存策略与逐窗评测

在 Fedora 仓库根目录可用开发归档演练。下例使用[分组对照](../Agent/Model/docs/DRIFT.md#复现分组对照)生成的混合模型。目录名为示例，脚本不会覆盖已有输出。演练不会启动虚拟机、下发策略或访问盲测队列。

```sh
p=Agent/Model/results/.venv/bin/python
out=Agent/Model/results/night1.Lz0E9F7Q
queues=bench/overnight/night1.Lz0E9F7Q/queues
policy=results/rehearsal-policy
"$p" -m Agent.Model.policy freeze --model "$out/grouped-frontend/forest-xgboost" \
  --sample-interval-ms 1000 --output "$policy"
"$p" -m Agent.Model.policy verify "$policy"
"$p" -m Tests.policy_report "$queues/coarse-block-01" "$queues/coarse-block-02" \
  --policy "$policy" --output results/rehearsal-coarse
```

- [策略快照](../Agent/Model/policy.py)只复制推理所需的模型、元数据与特征契约，并在 `policy.json` 保存完整映射、采集间隔、训练环境和文件校验值。默认采用训练时 `validation.json` 的映射。冻结时可用 `--mapping` 指定另一份 JSON，此时未写的字段采用 `MappingConfig` 默认值。复制整个快照到来宾后重新执行 `verify`，核对两端的 `policy_id`。校验值用于发现文件变化，只能加载可信来源的模型。另行记录代码版本、VM 配置及工作量，策略编号不覆盖这些内容。
- [逐窗报告](policy_report.py)从原始运行记录重新构造各起点的时间序列，使用同一份 EMA、确认次数、风险和收益门槛及已配置的方向成本。固定策略运行按已经驻留处理，首次确认后取同轮对应策略的整场成绩估算。没有观测窗时保持，技术失败单列。它不能验证真实驻留时间或切换损失。报告注明原始记录和冻结采集间隔，1 秒存档无法验证 250 或 500 ms 采集。
- `report.md` 主表只计入每个时段都四方可比的配置，保留四个起点。各时段成绩另列。逐次证据见 `attempts.csv`、`decisions.csv`，与每个固定策略的比较见 `report.json` 的 `matched.<起点>.vs_fixed`。其中 `paired_default` 以配置为单位对达标率差做 5,000 次配对重采样，同一配置的重复时段始终一起取样。开发回放排除历史训练归档中的配置。盲测与已知配置重叠时拒绝评分。
- 对 `next.*` 自动读取同级来源首晚的纯后台对照，也可用 `--reference` 指定首晚 `queues`。比较四次 default 基准与本次首尾的每 CPU 秒事件数、每秒事件数中位数。质量中止、四方可比率过低、容量检查失败或盲测时段不齐时只输出诊断，退出码为 1。不会创建训练索引。

### 开发集影子对照

使用[分组训练](../Agent/Model/docs/DRIFT.md#复现分组对照)和[三窗训练](../Agent/Model/docs/DRIFT.md#复现单窗和三窗对照)生成的本地可信模型。首次准备时执行冻结命令，有现成快照时直接使用。下面的回放读取首晚粗测，也可改为本次独立验证的两个时段。

```bash
p=Agent/Model/results/.venv/bin/python
out=Agent/Model/results/night1.Lz0E9F7Q
snap="$out/policy-rehearsal"
for model in forest-xgboost outcome-forest pass-set-forest; do
  "$p" -m Agent.Model.policy freeze --model "$out/grouped-frontend/$model" --output "$snap/$model"
done
"$p" -m Agent.Model.policy freeze --model "$out/windows/joint-lightgbm-3" --output "$snap/joint-lightgbm-3"

q=bench/overnight/night1.Lz0E9F7Q/queues
"$p" -m Tests.policy_report "$q/coarse-block-01" "$q/coarse-block-02" \
  --policy "$snap/forest-xgboost" --shadow "$snap/outcome-forest" \
  --shadow "$snap/pass-set-forest" --shadow "$snap/joint-lightgbm-3" \
  --mapping-study --output "$out/development-comparison"
```

- 所有策略必须使用同一环境、特征契约与采集间隔。先排除任一模型训练或历史归档里出现的配置，再取各时段均有四方结果的交集。每个模型只对自己的起点轨迹打分一次。无观测窗和完全越界均计为保持。
- `comparison.csv` 按运行和快照记录首次确认的动作。相对主策略的后台变化只统计双方前台达标且吞吐为正的运行。`report.json` 的 `missed_rescues` 将有其他选择可达标却没救回的轮次分成缺窗、全程越界、有支持但保持和选错候选。四个调度器都不达标时不算漏救。
- `forecasts.csv` 保存首个有效窗口各方向的预测与实测。`common_front` 与 `common_back` 分别标记可用于共同误差的方向。各模型在自身支持范围的误差见 `available_error`。共同方向误差见 `common_error`。无预测或无标签保留为空，不补零。
- `--mapping-study` 可单独使用。它复用主策略的整条预测序列，每组参数单独做平滑和连续确认。`mapping_study.csv` 和 `mapping_study.json` 保留每种起点、时段和参数的配对证据。四个起点共用同轮实测，不能当作四轮独立重复。两种选项均禁止用于盲测。

### 冻结后盲测

完成开发标定后再保存正式快照，冻结工作量和报告指标，随后才运行 `holdout` 和 `transfer`。在取回归档后，使用正式快照分别执行以下命令。`$blind` 为本次归档的 `queues` 目录，`$policy` 为正式快照根目录。未运行的阶段跳过。

```sh
"$p" -m Tests.policy_report "$blind/holdout-block-01" "$blind/holdout-block-02" \
  --policy "$policy" --output results/holdout-report
"$p" -m Tests.policy_report "$blind/transfer-block-01" "$blind/transfer-block-02" \
  --policy "$policy" --output results/transfer-report
```

### 旧模型首窗对照

旧版首窗报告仍可用于对照。它只检查单个窗口，跳过连续确认和 EMA，不应当作冻结策略的成绩。两类盲测分别报告，不用结果调参。

```sh
python3 -m Tests.stage_report "$holdout1" "$holdout2" \
  --model Agent/Model/results/staged/joint-lightgbm \
  --model Agent/Model/results/pairwise/evaluation/models/random-forest
```

报告列出固定四策略成绩。分别从 default 和 LAVD 起步，仅根据当前策略的首个可用 5 秒窗决定去向，用同轮对应策略的整次成绩估计结果。无预测按保持处理。救回分母是起点失败但有人达标的轮次，损害分母是起点本来达标的轮次。后台变化只在起点和所选策略均达标时计算，含保持。每个时段分别列出分子分母，汇总时先对同配置重复取均值，再配置等权。盲测只有 9 个配置，不能把重叠窗口或有向 Pair 当成独立样本。若两个时段方向相反或配对区间跨零，结论记为不确定，保留固定基线。静态回放无法证明切换后的真实收益。

## 5. 动态验证和可选扩展

正式闭环使用[自动五方对照](README.md#比赛对照测试)，在同一来宾执行四种固定策略和 `auto`。默认 `full` 覆盖双向 300、1400 RPS 轨迹各三轮，前后台 14/14，每段 60 秒，共 30 场。负载和冷却约 105 分钟，另计准备、切换和恢复。各阶段重启负载，Agent 的观察窗口、平滑和驻留状态跨段保留。首窗、切换及恢复前的所有负载成绩计入整段。另用 [online_demo](../Agent/Model/Switcher/online_demo.py) 做逐段影子演示，它在阶段之间清空观察窗口。

### 回切开发轨迹

首晚 14/14 的 450、1050、1800 RPS 共六轮，default 均未达标。仅改变前台目标可能一直没有回切机会。首晚 1050 RPS 下，14/14 的 Rusty 两轮均达标，14/4 的四种策略均达标且 default 后台两轮都比最快的 SCX 快约 13%。据此设计 `return`，固定 14 个前台工作线程与 1050 RPS，后台按 14 → 4 → 14 和反方向变化。两条轨迹各一轮、每种策略一次，共 10 场，约 35 分钟另计准备和恢复。仅供开发，勿合入正式报告。

在仓库根目录运行 `python3 -m Tests.competition plan --profile return` 预览。通过[容量预检](#跨时段容量检查)、完成普通用户权限配置并将可信模型复制到来宾后，可在来宾 root 终端运行下面的示例。该命令在专用 Wisp 来宾实际切换调度器。

```sh
cd /opt/Wisp
systemd-run --quiet --wait --pty --collect \
  -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager \
  --working-directory=/opt/Wisp --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin \
  /opt/Wisp/.venv/bin/python -m Tests.competition run --profile return \
  --model Agent/Model/results/night1.Lz0E9F7Q/grouped-frontend/forest-xgboost \
  --output results/return-baseline --allow-switch
```

基线沿用 1000 ms 采集、5 秒窗口、1 秒决策、EMA 0.4、连续两次确认和切换后最短驻留 30 秒。先检查回切机会及缺测。若需验证影子对照，在另一个输出目录复用相同种子，加 `--mapping` 指向仅含 `{"back_front_tolerance": 0.02}` 的 JSON。比较实际返回、停留、反向切换和整段达标及后台收益。[历史回放](../Agent/Model/docs/DRIFT.md#前台达标与后台收益的分开验证)没有计入真实切换成本。

### 定时切换代价

预览用 `python3 -m Tests.transition_study plan`。在相同的专用来宾、容量和委派条件下，准备好 VM 配置、原版 schbench、gcc、sysbench 和 SCX。[Fedora 一键标定](CLOSED_LOOP.md#当前环境的下一步)会携带宿主已校验的 `schbench.c`。下方手动运行方式需在来宾准备固定提交的源码，也可用 `--source` 指定文件。脚本校验源码后在新结果目录编译诊断副本，正式二进制保持原样。以下命令真实切换全机调度器。

```sh
cd /opt/Wisp
systemd-run --quiet --wait --pty --collect \
  -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager \
  --working-directory=/opt/Wisp --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin \
  /opt/Wisp/.venv/bin/python -m Tests.transition_study run --profile smoke \
  --config Bench/Mixbench/mixtest.vm.json --output results/transitions-smoke --allow-switch
```

- `smoke` 在 300 RPS 运行 4 场，约 8.3 分钟。通过后改用 `--profile full --output results/transitions-full`，300 和 1400 RPS 各三组，共 24 场，约 50 分钟，另计准备和恢复。默认 A 为 default，B 为 LAVD。可另用 `--other scx_rusty` 和新目录补测。每组随机排列 A→A、A→B、B→B、B→A，保持组不重载。
- 前后台连续运行 95 秒。以后启动一方的执行时刻为起点，30 秒时发起动作，保留 60 秒观察期与 5 秒余量。动作偏移超过 100 ms、负载覆盖不全、原始日志异常或调度器状态不符时停止。每个方向比较动作前 25 秒的同起点后台速度，倍率超过 1.10 时排除该配对。
- [前台探针](transition_trace.h)在线程本地记录请求结束时刻和原生延迟桶，结束后写出。重算整场 p99 和 RPS 核对原生结果。每 5 秒按配置门槛单独判定，默认 RPS 在目标 ±2% 内且 p99 ≤ 30 ms。5 秒达标时间仅用于诊断，正式成绩使用原版整段结果。记录请求有额外开销。后台按 sysbench 逐秒 EPS 与观察区间的重叠时长积分，起点用执行时间近似，不能精确还原逐事件时间。
- `python3 -m Tests.transition_study report results/transitions-smoke` 复查证据并生成报告。在动作后 5、15、30、60 秒分别报告相对保持 A 的净变化、相对稳定 B 的损失。设累计事件数为 E，后台等效损失秒为 `h × (E_BB − E_AB) / E_AA`，与[映射层](../Agent/Model/docs/JOINT.md#收益与切换代价)使用相同分母。前台损失为 B→B 与 A→B 达标秒数之差。报告保留负值和缺测，不自动写入 `switch_costs`。确认耗时包含稳定等待，不能代替损失。

| 可选项 | 实验设计 | 预算 |
| --- | --- | ---: |
| 采样频率 | 只用压力模型，`observe` 下针对两条相同轨迹各跑 2 轮，随机比较 `--sample-interval-ms 1000/500/250`。比较 Agent CPU、缺窗、决策变化和首次反应时间。仍按 1 秒决策，没有稳定改善就保留 1000 ms | 12 场，约 1 小时 |
| [真实转换成本](#定时切换代价) | 相同连续负载下双向比较保持和切换，两组固定对照共用 | 24 场约 50 分钟，另计准备和恢复 |
| 跨应用，需独立 HTTP 发压端 | 保留 sysbench，前台换成固定开环 HTTP 服务。先用 default 校准可持续容量 C，固定服务自己的 SLO。按 0.4、0.75、0.95 C 和后台 4/14 线程，四个固定策略及冻结 Agent 各跑 3 轮。记录计划到达、实际发出、完成、超时和端到端 p99。整类服务留出 | 校准 30 分钟，90 场 × 2 分，约 3.5 小时 |

如果盲测和动态结果仍无法超过固定 LAVD，下一笔预算优先用于查明哪些负载需要离开 LAVD，以及错误切换的真实损失。继续增加相同稳态网格的密度放在最后。
