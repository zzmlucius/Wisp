# Wisp 候选冻结与交付

当前候选为 `Agent/Model/results/night1.wXmuQLQn/dual-rc1`。2026-12-23 三轮闭环已完成，归档 `bench/overnight/showcase.n3Km3Qr6`。**保留 RC1 作为开发基线，暂缓最终定版和盲测。**

## 已核验

- [x] 14 vCPU、openEuler 24.03 LTS-SP3、`6.18.66-wisp618`。90 场均完成并恢复 default。采集日志可重放全部 18 次切换，宿主日志中电源模式均为 balanced，交流电在线。
- [x] 复核冻结协议和逐请求证据。评分为 `quality_stop`。B 下 default 8 段、Rusty 1 段前台退出超时，影响 8 个配对阶段。整段评分保留缺测。
- [x] 五方共同有效的 28 段中，Agent 达标 19 段，最佳固定策略 default 达标 22 段。相差 −10.71 个百分点。双方共同达标时，后台事件率变化中位数为 −0.37%。前 55 秒的达标窗合计为 Agent 1575 秒、default 1190 秒，不能用于替换 60 秒整段成绩。

## 下一轮优先项

- [ ] **B 的切入耗时。** 12 段都切到 LAVD，整段 P99 全部超限。建议和执行分别检查，发起至首次观测目标的中位耗时为 5.24 秒，73.4% 的慢请求在首次观测前已完成。优先拆解 LAVD 初始化、加载和挂接时间。单独缩短首次观测后的稳定确认期无法消除已有损失。A 的 6 次回切均达标，作为回归检查。
- [ ] **C 的前台吞吐。** Agent 6 段均保持 default，5 段 RPS 不足。固定 default 达标 4/6，LAVD 达标 6/6。以相同负载随机轮换纯 default、仅采集、只预测不执行和固定 LAVD，区分观测开销、负载波动与策略收益。保留 C，取消对其必然适合保持的假设。
- [ ] 使用独立输出目录验证新候选，继续按[闭环流程](Tests/CLOSED_LOOP.md)报告整段成绩、动态响应和技术缺测。正式实测由测试人员启动。
- [ ] 确定最终版本后，按[分阶段评测](Tests/STAGED.md#保存策略与逐窗评测)分别报告 holdout 和 transfer。闭环与盲测核对相同的 policy_id，盲测结果不用于调参。

## 复核入口

本机已有 `bench/overnight/showcase.n3Km3Qr6-review/review.md` 和 `requests_by_phase.csv`。以下命令使用新目录重算，不写回原始记录。

```bash
python3 -S -m Tests.review_candidate bench/overnight/showcase.n3Km3Qr6 \
  --candidate Agent/Model/results/night1.wXmuQLQn/dual-rc1 \
  --output bench/overnight/showcase.n3Km3Qr6-recheck
```

开发记录、模型、日志及本机配置留在忽略目录。保留 Tests 及 tests 源码。修改运行策略或评测规则时创建新候选，旧快照保持可复现。
