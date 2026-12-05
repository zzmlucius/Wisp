# Finegraintest

[Finegraintest.py](Finegraintest.py) 生成测试矩阵和 Collector 配置。[finegrain_queue.py](finegrain_queue.py) 负责预检、sudo 授权、防休眠、随机测试四种调度器、冷却和保存进度。

## 按一小时分组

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

现有复现记录中 bpfland 开启 PSI 后曾报 `Arena ... access at unmapped address`。请先运行 `--check-ready` 并确认通过，再启动正式分组；代码分组验证无法替代来宾实际加载验证。
