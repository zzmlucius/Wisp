# Finegraintest

- [Finegraintest.py](Finegraintest.py) 是运行入口，生成前台线程、后台线程和 RPS 的测试矩阵，配置 Collector 并启动测试。从 Wisp 根目录运行 `./Tests/Finegraintest.py`，加 `--check` 可先预检。
- [finegrain_queue.py](finegrain_queue.py) 是入口调用的队列模块，负责预检、sudo 授权、防熄屏和休眠、逐批运行 Mixbench、批间休息和保存进度。


在无 GNOME 的虚拟机中用 `--headless`。此模式使用 logind 防止来宾休眠，要求 cgroup v2、CPU 与 I/O PSI，以及可写的委派 cgroup。未配置且无法自动找到 CPU 温度传感器时，温度记为空，仍执行原定冷却时间。

- `./Tests/Finegraintest.py --headless --check` 检查配置和采集依赖。
- `./Tests/Finegraintest.py --headless --check-ready` 短跑一次验证 eBPF 采集与卸载，并逐个核验调度器加载和恢复默认策略。
- `./Tests/Finegraintest.py --headless` 启动完整矩阵。
