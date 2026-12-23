# 比赛对照测试

当前 Wisp 环境已完成双时段边界测试。优先从 Fedora [一次完成标定和三轮闭环](CLOSED_LOOP.md#一次完成标定和三轮闭环)，自动取回、复核并打包结果。下方提供手动运行方法。

先看[五方闭环对照](competition/README.md)和[采集与真实切换代价标定](CLOSED_LOOP.md)。在仓库根目录运行 `python3 -m Tests.competition demo --profile showcase --output results/demo`，打开 `results/demo/report.html` 可检查稳态和变化场景。模拟演示无需模型或 openEuler。来宾 `--mock` 会真实切换全机调度器。

比赛环境沿用 [openEuler 24.03 LTS-SP3 与 Wisp 内核](../docs/openeuler-sp3-wisp618/README.md)。确认内核为 `6.18.66-wisp618`，无外部 SCX。来宾需有完整仓库、Mixtest VM 配置、原版 schbench、sysbench、三个 SCX、已构建的 Collector 和受信的全机模型。下例假设模型对应 CPU 0–13，`/opt/Wisp/.venv` 可导入模型依赖和系统的 `gi`，`wisp` 有结果写权限和 sudo 授权。在来宾 root 终端运行，下方命令会切换全机调度器。

```sh
cd /opt/Wisp
test -f Bench/Mixbench/mixtest.vm.json || cp docs/openeuler-sp3-wisp618/mixtest.vm.json Bench/Mixbench/
systemd-run --quiet --wait --pty --collect \
  -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager \
  --working-directory=/opt/Wisp --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin \
  /opt/Wisp/.venv/bin/python -m Tests.competition run --profile smoke \
  --model Agent/Model/results/night1.Lz0E9F7Q/activity/recent-pressure-outcome-forest \
  --output results/competition-smoke --allow-switch
```

短测验证五组执行，负载和冷却共 7.5 分钟。正式对照换用 `--profile full --output results/competition-full`，共 105 分钟，另计准备、调度器稳定和收尾。每段重启两种负载，段间有短暂停顿。模型预加载一次，四种固定策略均不启动 Agent 采集和推理。仅 `auto` 在整条轨迹内持续运行 Agent。真实测试与训练数据采集应分开运行。

结束后查看输出目录的 `report.md`。技术缺测时 `run` 和 `report` 返回非零，性能未达标会计入比较。执行中断后先确认内核已恢复默认策略，可用 `python3 -m Tests.competition report results/competition-smoke` 重建已有阶段的报告。

正式对照时，将上例的 `--model` 指向已核验的[策略快照根目录](STAGED.md#保存策略与逐窗评测)。不再附加 `--mapping` 或 `--sample-interval-ms`。核对比赛报告与离线报告中的 `policy_id`。普通训练目录仍可用于开发，默认 1000 ms。只有压力模型可选择 250 或 500 ms，仍按每秒决策。先做[容量预检](STAGED.md#跨时段容量检查)。开发时可用[回切轨迹](STAGED.md#回切开发轨迹)改变后台线程数，另用[连续发压实验](STAGED.md#定时切换代价)标定切换成本。三类报告分开保存。

新报告的 `response` 按负载共同运行区间和内核确认时刻重建策略路径。返回机会限定为 SCX 起步，四个固定对照完整，且仅 default 达标或它达标并且后台超过其余达标策略中的最快者，领先幅度须大于 `min_gain`。这是离线诊断条件，Agent 看不到对照结果。返回耗时从本段共同负载开始计算，段末清理不计入。动作跨界、证据缺失和无机会分别列出。缺少时钟时仍可读整段性能表，诊断缺测见 `response.errors` 与 `response.records`。

# Finegraintest

**第一晚**在 Fedora GNOME 终端、仓库根目录执行 `bash Tests/night1.sh`。默认跑一次初测和粗测，预计 3 小时 49 分钟。加 `--two-blocks` 可连续反序复测，预计 7 小时 38 分钟。[来宾地址、预览及结果取回](STAGED.md#首晚一键运行)

后续开发实验可先做 [30 秒容量检查](STAGED.md#跨时段容量检查)，再[复核细测](STAGED.md#取回和复核细测)。单独比较 250、500 和 1000 ms 的采集开销与响应时间，见[采样间隔对照](STAGED.md#采样间隔对照)。

在 openEuler 24.03 LTS-SP3 的 Wisp 内核上，建议先看[分阶段实验](STAGED.md)。首段约 43 分钟，双时段粗测加盲测约 10 小时，之后按结果决定是否细测。运行 `python3 Tests/Finegraintest.py --stage pilot --preview` 可离线查看顺序和预算。以下保留原始矩阵的复现步骤。

[Finegraintest.py](Finegraintest.py) 生成测试矩阵和 Collector 配置。[finegrain_queue.py](finegrain_queue.py) 负责预检、sudo 授权、防休眠、随机测试四种调度器、冷却和保存进度。

## 分两批运行，每批约 8 小时

| 参数 | 目标 RPS | 对应一小时组号 |
| --- | --- | --- |
| `--part 1` | 250、500、750、1000 | 1、3、5、7、9、11、13、15、17 |
| `--part 2` | 1250、1500、1750、2000 | 2、4、6、8、10、12、14、16、18 |

每批覆盖全部 9 种前后台线程组合，共 36 种配置、108 轮、432 次尝试。单次负载 30 秒、冷却 30 秒，配置间休息 45 秒，共 7 小时 38 分 15 秒。来宾配置的每次调度器稳定等待为 5 秒，计入后约 8 小时 14 分钟，另有预检和收尾开销。每批使用一个 Python 队列，启动时认证一次 sudo，组内自动刷新。结果目录以 `-part-01` 或 `-part-02` 结尾，`group.json` 记录批号、原组号和实际配置。

在 Fedora 的 **GNOME 桌面终端**运行下方整条命令。若当前看到 openEuler 的 `[root@localhost ~]#`，先用 `exit` 退出 SSH 回到 Fedora，或在 Fedora 桌面另开一个终端。可运行 `cat /etc/os-release` 确认当前系统为 Fedora。命令内的 `ssh` 会连接来宾，并执行其中的 `systemd-run`。先确认来宾运行 `6.18.66-wisp618`。最外层的 `systemd-inhibit` 防止 Fedora 自动休眠，`gnome-session-inhibit` 阻止 GNOME 因空闲而熄屏。来宾进程通过 `--headless` 持有来宾的休眠锁。命令退出时释放这些锁，恢复原来的自动熄屏行为。

```sh
systemd-inhibit --no-ask-password --what=idle:sleep --mode=block \
  --who=Wisp-Finegraintest --why='OpenEuler benchmark' -- \
  gnome-session-inhibit --inhibit=idle --inhibit=suspend \
  --app-id=Wisp-Finegraintest --reason='OpenEuler benchmark' \
  ssh -t root@192.168.122.220 'systemd-run --quiet --wait --pty --collect \
    -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager \
    --working-directory=/opt/Wisp --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin \
    /opt/Wisp/Tests/Finegraintest.py --headless --part 1'
```

首次验证可在远端命令结束引号前加 `--check-ready`。下一批将 `--part 1` 改为 `--part 2`。运行期间保持该终端和 SSH 连接，避免手动锁屏、合盖或挂起宿主机。

## 按一小时分组

第二批可先用 `--groups 2 4` 运行约两小时。将上面 Fedora 防熄屏命令内的 `--part 1` 改为 `--groups 2 4`。它覆盖前台 4 worker、后台 4 或 8 线程、目标 RPS 1250、1500、1750、2000，共 8 种配置、24 轮、96 次尝试。按来宾已配置的等待时间计算为 1 小时 49 分 15 秒，另有预检、准备和收尾。整段使用同一个队列，结果目录以 `-groups-02-04` 结尾。

第 2、4、6 组完成后，可一次运行剩余第 8、10、12、14、16、18 组，共 24 种配置、72 轮、288 次尝试。固定负载和等待共 5 小时 29 分 15 秒，计入预检、准备和收尾预计约 6 小时。

从 Fedora GNOME 终端运行最后一批。

```sh
systemd-inhibit --no-ask-password --what=idle:sleep --mode=block \
  --who=Wisp-Finegraintest --why='OpenEuler benchmark' -- \
  gnome-session-inhibit --inhibit=idle --inhibit=suspend \
  --app-id=Wisp-Finegraintest --reason='OpenEuler benchmark' \
  ssh -t root@192.168.122.220 'systemd-run --quiet --wait --pty --collect \
    -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager \
    --working-directory=/opt/Wisp --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin \
    /opt/Wisp/Tests/Finegraintest.py --headless --groups 8 10 12 14 16 18'
```

来宾结果目录以 `-groups-08-10-12-14-16-18` 结尾。

完整矩阵为前台 worker 4、8、14 × 后台线程 4、8、14 × RPS 250 到 2000（步长 250），共 72 种配置。每种配置重复 3 轮，每轮随机测试 default、lavd、bpfland、rusty，共 864 次尝试。

现在分为 **18 组，每组 4 种配置、12 轮、48 次尝试**。每种配置的三轮和四种调度器都在同一组完成。前后台各运行 30 秒，每次尝试前冷却 30 秒，配置批次间额外休息 45 秒。每组负载及冷却共 50 分 15 秒，另有预检、调度器切换、采集及收尾，预计约一小时；虚拟机负载可能使运行延长。

从 Wisp 根目录运行以下命令。

```sh
./Tests/Finegraintest.py --list-groups
./Tests/Finegraintest.py --group 1 --headless --check
./Tests/Finegraintest.py --group 1 --headless --check-ready
./Tests/Finegraintest.py --group 1 --headless
# 下一次运行改用 --group 2，依次到 --group 18
```

每个前后台线程组合分两组，奇数组测试 RPS 250、500、750、1000，偶数组测试 1250、1500、1750、2000。

| 组号 | 前台 worker | 后台线程 |
| --- | ---: | ---: |
| 1、2 | 4 | 4 |
| 3、4 | 4 | 8 |
| 5、6 | 4 | 14 |
| 7、8 | 8 | 4 |
| 9、10 | 8 | 8 |
| 11、12 | 8 | 14 |
| 13、14 | 14 | 4 |
| 15、16 | 14 | 8 |
| 17、18 | 14 | 14 |

不带参数会提示选择分组。`--all` 连续运行原来的完整矩阵。`--check` 验证依赖和配置，`--check-ebpf` 实跑一次默认策略以核验调度指标和探针卸载，`--check-ready` 另核验全部调度器加载和卸载。检查可指定 `--group`，未指定时按全量配置预检。

每组是独立进程，启动时可能输入一次 sudo 密码，组内由同一 Python 父进程刷新授权，后续提权均非交互。结束后释放防休眠锁。前台超限会记录成绩并继续，批次未完成或调度器收尾异常时停止队列。

结果位于 `Bench/Mixbench/bench/results/finegraintest/<时间戳>-<PID>-group-01/`。`group.json` 记录组号和实际配置列表，`preflight.json` 保存配置与程序哈希，`status.json` 保存各批状态。每批 `results/<配置及时间戳>/summary.csv` 保存基准成绩，每次尝试的 `finegrain-workload.csv`、`finegrain-workload-status.jsonl` 和 `finegrain-workload-meta.json` 保存采集数据。终端在每轮完成后显示组内进度。

再次执行相同组号会创建新的结果目录。中断后先查看原组 `status.json`，重新运行该组会完整重测 48 次，历史数据保留。汇总时每个组号选择一次已完整完成的运行，避免重复计入。

## openEuler 虚拟机

### 单侧基准与 125 RPS 网格

从 Fedora GNOME 终端使用上面的防熄屏命令，将远端脚本结尾的 `--part 1` 换为下表参数。每种配置依旧运行 30 秒，重复三轮，每轮随机测试四种调度器，并保留 Collector 采样。

| 场景 | 参数 | 配置和耗时 |
| --- | --- | --- |
| 纯后台 | `--baseline back` | sysbench 4、8、14 线程，共 3 种配置、36 次，固定负载和等待约 41 分钟 |
| 纯前台，低档 | `--baseline front --rps-step 125 --part 1` | schbench 4、8、14 worker，125 到 1000 RPS，共 24 种配置、288 次，约 5 小时 29 分钟 |
| 纯前台，高档 | `--baseline front --rps-step 125 --part 2` | 1125 到 2000 RPS，其余同低档 |
| 混合，第 1 组 | `--rps-step 125 --group 1` | 前 4 后 4，125、375、625、875 RPS，共 4 种配置、48 次，约 54 分钟 |
| 混合，全部缺口 | `--rps-step 125 --all` | 9 种线程组合 × 8 个新增 RPS 档位，共 72 种配置、864 次，约 16 小时 29 分钟 |

耗时按 5 秒调度器稳定等待配置计算，另有预检、准备和收尾。用 `--rps-step 125 --list-groups` 查看 18 组，也可用 `--rps-step 125 --groups 1 2` 合并运行约两小时。混合补测档位为 125、375、625、875、1125、1375、1625、1875 RPS，汇总时与原有 250 倍数档位合并。纯后台的 RPS 记为空。纯前台基准覆盖完整的 125 步长档位，可与同 worker、同 RPS 的混合测试对照。单侧基准结果用 `baseline-front`、`baseline-back` 后缀区分，125 步长结果名包含 `rps125`。

系统依赖、内核和调度器安装见 [openEuler 复现手册](../docs/openeuler-sp3-wisp618/README.md)。配置里的 CPU 范围、程序路径必须符合来宾。可通过 `--config` 指定独立的 VM 配置，配置中相对路径按配置文件所在目录解析。归档中的 VM 示例需先复制到 Mixbench 目录，再核对 CPU 范围。

```sh
cp docs/openeuler-sp3-wisp618/mixtest.vm.json Bench/Mixbench/mixtest.vm.json
# 核对该文件的 cpus 和 /usr/local/bin/scx_*，以及当前内核
./Tests/Finegraintest.py --group 1 --config Bench/Mixbench/mixtest.vm.json --headless --check-ready
```

使用专用普通用户和带 cgroup 委派的服务。在来宾 root 的 SSH 终端运行以下命令，测试实际以 `wisp` 用户运行，sudo 认证输入 `wisp` 的密码。需要先按复现手册配置用户、polkit 和目录权限。

```sh
systemd-run --quiet --wait --pty --collect \
  -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager \
  --working-directory=/opt/Wisp --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin \
  /opt/Wisp/Tests/Finegraintest.py --headless --group 1 \
  --config /opt/Wisp/Bench/Mixbench/mixtest.vm.json
```

无 GNOME 的来宾使用 `--headless`，以 logind 阻止来宾休眠。要求 cgroup v2、CPU 与 I/O PSI，以及可写的委派 cgroup。无可用 CPU 温度传感器时记为空，继续执行定时冷却。宿主 Fedora 也需保持唤醒。`runqueue_verified` 保持 `false`。

### 首批八小时内的混合补测

第 1–8 组覆盖前台 4 worker 配后台 4、8、14 线程，以及前台 8 worker 配后台 4 线程。四个线程组合都跑八个新增 RPS 档位，共 32 种配置、96 轮、384 次。固定负载和等待为 7 小时 19 分 15 秒，实际耗时另计准备和收尾。

从 Fedora GNOME 终端执行。先确认来宾已启动 `6.18.66-wisp618`。

```sh
timeout --signal=TERM --kill-after=15s 28770s \
  systemd-inhibit --no-ask-password --what=idle:sleep --mode=block \
  --who=Wisp-Finegraintest-125 --why='OpenEuler benchmark' -- \
  gnome-session-inhibit --inhibit=idle --inhibit=suspend \
  --app-id=Wisp-Finegraintest-125 --reason='OpenEuler benchmark' \
  ssh -t root@192.168.122.220 'systemd-run --quiet --wait --pty --collect \
    -p User=wisp -p Delegate=yes -p DelegateSubgroup=manager \
    -p RuntimeMaxSec=7h57min -p TimeoutStopSec=60s -p KillMode=mixed \
    --working-directory=/opt/Wisp --setenv=PATH=/usr/local/bin:/usr/sbin:/usr/bin \
    /opt/Wisp/Tests/Finegraintest.py --headless --rps-step 125 --groups 1 2 3 4 5 6 7 8'
```

来宾服务达到 7 小时 57 分钟时发送 SIGTERM，请求脚本保存进度并卸载调度器，最多给 60 秒收尾。Fedora 外层命令从启动起最多 7 小时 59 分 45 秒，随命令退出释放 GNOME 防熄屏锁和 logind 防休眠锁。正常完成也立即释放。若触发时限，可在结果目录的 `status.json` 查看完成进度。首批完整结束后剩第 9–18 组。

来宾默认路径 `/usr/local/bin/scx_bpfland` 使用已验证的官方 v1.1.4 正式版。程序哈希、历史故障与回退方法见 [bpfland 环境记录](../docs/openeuler-sp3-wisp618/BPFLAND.md)。
