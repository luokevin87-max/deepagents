# 10: 01 OP-01.12 收尾蒸馏（轻/重）+ OP-01.11 场景 playbook 与匹配

**What to build:** 01 OP-01.12 收尾蒸馏（轻/重）+ OP-01.11 场景 playbook 与匹配（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 08 (scene_id 与回执), 09 (提示词与预算)

**Status:** completed（已合入 `main`，PR #23）

- [x] OP-01.12 轻档：PreCompact 前把即将被摘要掉的细节追加进 /memory/inbox/（append-only，不判断不整理）；重档：SessionEnd/run 结束读 archive+todos+回执，归并到对应 scene_id 的 playbook
- [x] OP-01.11：/memory/scenes/<scene_id>/ 下 playbook.md（触发条件/前置检查/步骤序列/已知坑/验证方式/适用边界/最近 N 次结果摘要）+ cases/<run_id>.md；按 scene_id+标签匹配，不做主题链接图遍历
- [x] 验收：inbox 条目 ≥ 50% 被后续归并；同场景后续 run 相对无记忆基线在成功率或步数上有改善；跨场景误用率低于阈值

**后续演进（2026-12-29，PR #25）**：`SceneMemoryMiddleware` 默认改为 Claude 式 `playbook_format="index"`（`MEMORY.md` 短索引 + `notes/` 自由 Markdown 主题笔记 + `read_scene_note` 按需读取并把实际读过的笔记计入引用回执），原七栏模式保留为 `playbook_format="sections"`；关闭 `enable_distill`/`enable_playbook` 时行为不变。
