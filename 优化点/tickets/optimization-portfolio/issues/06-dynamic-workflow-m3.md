# 06: 02 M3 阶段声明、phase() 校验、面板分组与运行前批准

**What to build:** 02 M3 阶段声明、phase() 校验、面板分组与运行前批准（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 05 (02 M2 后台 run 与事件成本桥)

**Status:** ready-for-agent（第 2 项已随票 04 在 PR #6 提前完成）

- [ ] meta.phases 展示与运行前一次批准：启动前展示 phases + 子代理名册，批准后才运行；未批准不派发
- [x] phase(title) 必须命中 meta.phases 且只能前进不能回退；越界/回退立即报错终止；重复进入视为续跑不重复计数（已随 M1 内核在 PR #6 实现并有单测覆盖）
- [ ] 面板按 workflow 分组显示阶段进度（含"已声明未开始"）；续跑以阶段为粒度，已完成阶段的 task 派发次数为 0；子代理级中断/checkpoint 重放直接复用最新 `langchain-quickjs 0.4.3` 的 `test_subagent_replay.py` 能力（`_derive_dispatch_id` 稳定 id，已完成工作不重启），不自行实现子代理重放
- [ ] 验收：阶段事件完整率 100%，阶段序列一致率 100%，失败可定位到 stage+subagent；单测与集成测试覆盖
