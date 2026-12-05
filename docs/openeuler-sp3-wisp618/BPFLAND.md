# openEuler bpfland 切换故障及兼容版本

2026-12-05 在 openEuler 24.03 LTS SP3、Linux `6.18.66-wisp618`、14 vCPU、cgroup v2、`psi=1` 下验证。上游正式版已于同日启用到默认路径 `/usr/local/bin/scx_bpfland`，并保留旧程序备份。

## 原因与复现

原 `/usr/local/bin/scx_bpfland` 来自提交 `c8ab7bd73b98702e6c49264c774e1b8d48a75886`，包含 #3954 的 EDQ 重构。它在 `main.bpf.c` 的 `try_lookup_task_ctx()` 中，将非零 `p->scx.dsq_vtime` 直接解释成 Arena 内的任务上下文地址，`ops.enable()` 将该地址缓存在这个字段中。

来宾实际构建源码 `kernel/sched/ext.c` 的 `scx_disable_task()` 和 `scx_exit_task()` 未清零 `dsq_vtime`。切换调度器时，上一调度器的值因此能进入新调度器的地址快速路径，读取已失效或未映射的 Arena 内存。报错栈落在 `bpfland_enqueue`，例如 `tctx->target` 的读取，随后还可出现 EDQ 操作错误。

本次重启后，原版本单独运行 20 秒成功。接着按 lavd → bpfland → bpfland → rusty → bpfland → lavd → bpfland 切换，4 次 bpfland 最终均退出 1。最后一次曾短暂存活，但当时内核已禁用它。复现没有启动基准负载或 Collector，因此不能将此前故障简单归因于 PSI 或采集压力。

上游已有清除遗留字段的内核修复 `5771e79e461e72140b752496b69275b9e6bd1a75`，相关后续修复还覆盖 READY 状态和 exit_task 的清理时序。本次采用兼容版本，内核保持 `6.18.66-wisp618`。[上游字段清理补丁及说明](https://lore-kernel.gnuweeb.org/sched-ext/20261128102535.655465-8-arighi%40nvidia.com/T/)

## 当前启用的版本

采用正式发布的 **v1.1.4**，提交 `e7b3a219617472cf78880ac424714e52c932db61`。该版本使用重构前的 vruntime 实现，任务上下文从 task-storage map 取得，避开上述 Arena 指针缓存路径。原故障版本和此版本都输出 `1.1.4`，必须结合提交和哈希区分。[v1.1.4 发布页](https://github.com/sched-ext/scx/releases/tag/v1.1.4)

| 项目 | 来宾路径或值 |
| --- | --- |
| 独立制品副本 | `/opt/wisp-schedulers/bpfland-v1.1.4/bin/scx_bpfland` |
| 默认程序 | `/usr/local/bin/scx_bpfland` |
| 原程序备份 | `/opt/wisp-schedulers/backups/scx_bpfland-c8ab7bd-original` |
| 制品信息 | `/opt/wisp-schedulers/bpfland-v1.1.4/manifest.json` |
| 独立配置 | `/opt/Wisp/Bench/Mixbench/mixtest.bpfland-v1.1.4.json` |
| 诊断日志 | `/var/tmp/wisp-bpfland-diag.TLxxoS/` |
| 原程序 SHA-256 | `1832fd8de360ada90b6b1f2f780f60416bb19ac2135ed6ac3f969660cdca6885` |
| 兼容程序 SHA-256 | `a6db9743fa48b541d105ec56938fc2f6d75cf8f344ae7ea5992430db98b2de37` |
| 原配置 SHA-256 | `9dd94b2710a3507bc58d27df3af39b9487679c7978086b8348a309eddd98a053` |

默认 `mixtest.json` 的命令仍指向 `/usr/local/bin/scx_bpfland`，该路径已原子替换为上表正式版。原程序备份已按哈希核验，当前配置哈希仍为表中值。先前用于验证的独立配置和制品副本也已保留。当前环境的三种程序及 manifest 一并归档到 `scx-1.1.4-openEuler-x86_64-current.tar.zst`。

构建采用未修改的上游源码，在 Fedora 使用 Rust/Cargo 1.100.0、Clang 22.1.8、GCC 16.2.1，并按 [原复现手册的来宾 sysroot 链接方法](README.md#从源码重建) 链接 openEuler glibc 2.38，执行 `cargo build --locked --release --target x86_64-unknown-linux-gnu -p scx_bpfland`。将手册中的 SCX 提交改成上述正式版提交。此次本地缓存完整，构建额外使用 `--offline`；重建环境可联网下载锁定依赖。最高依赖的 GLIBC 符号版本核验为 `2.38`。

## 验证范围

验证结果见来宾日志 `transitions.json`、`release-transitions.json`、`load-check.json` 和各次原生程序日志。

- 兼容版本完成 9 次顺序加载，其中 bpfland 加载 5 次，包含 lavd、rusty 后的切换和 bpfland 重载。每次观察 8 秒，内核保持 enabled，主动卸载后退出码 0，最终 disabled。
- 混合负载检查使用普通用户 `wisp`，前后台同时运行 30 秒，覆盖前 4 / 后 4 / RPS 250、前 8 / 后 8 / RPS 1000、前 14 / 后 14 / RPS 2000。每次先运行 lavd 或 rusty，再切换兼容 bpfland。三次负载的两个程序均退出 0，测试期间调度器持续 enabled，主动卸载后退出 0 并恢复 disabled。
- 复用了 Finegraintest 的 `scheduler_preflight()`，依次加载 lavd、兼容 bpfland、rusty 并卸载，三种策略均通过，监督进程关闭且退出码 0。该次控制器检查由 root 发起，只验证加载与收尾。
- 这些记录用于故障验证，正式性能实验仍需通过普通用户的 cgroup 委派入口运行。性能数据需标明兼容版本提交，与故障版本的 EDQ 实现区分。

启用默认路径后，已使用原 `mixtest.json` 再次通过现有 `scheduler_preflight()` 的三种 SCX 加载和卸载检查，监督进程退出码 0，最终 disabled。日志见 `active-default-preflight/`。

当前仓库的分组入口使用默认配置即可。

```sh
./Tests/Finegraintest.py --headless --group 1 --check-ready
./Tests/Finegraintest.py --headless --group 1
```

普通用户需有可写的委派 cgroup，启动方法见 [Tests 说明](../../Tests/README.md)。来宾若还使用旧版 Finegraintest 入口，需先同步分组入口后使用 `--group` 和 `--config`。这一兼容方案更换了 bpfland 的调度实现；后续比较和模型数据应记录版本区别。完整 48 次分组的稳定性由正式分组运行继续验证。

如需回退，在全部测试结束且 `sched_ext/state=disabled` 时，将备份安装回默认路径。

```sh
install -m 0755 /opt/wisp-schedulers/backups/scx_bpfland-c8ab7bd-original \
  /usr/local/bin/scx_bpfland
```
