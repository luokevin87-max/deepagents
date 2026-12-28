# 13: 条件分支（condition）、变量作用域与防环端到端（自由布局）

**What to build:** 条件分支（condition）、变量作用域与防环端到端（自由布局）（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 12 (平台最小固定工作流)

**Status:** completed（已合入 `main`，PR #17）

- [x] 自由布局 condition 多端口路由节点：多分支 handle + 强制 default handle；编译器只用 add_conditional_edges，不混用静态边指向同一下游
- [x] FreeLayoutProps.canAddLine 拒绝成环、start 入边、end 出边、绕过路由端口与非法并行连接；isErrorLine/isDisabledPort 视觉标红；保存前后端校验器兜底并输出中文错误
- [x] 变量选择器与后端用支配上游（dominator）过滤/校验，只列合法上游字段；中文校验面板可点击定位到节点与字段
- [x] 试运行小额（default）与大额（条件分支）流程，画布只高亮实际走到路径；round-trip 拖动位置不改逻辑 hash；ir_sha256 规范化剔除 ui 并排序 nodes/edges
