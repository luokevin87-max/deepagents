# 19: 子流程（subgraph）固定版本引用端到端

**What to build:** 子流程（subgraph）固定版本引用端到端（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 18 (审批中心与权限)

**Status:** completed（已合入 `main`，PR #38）

- [x] IR 加 subgraph 节点（target_workflow_id + target_version 必须 pin 具体已发布版本 + input_mapping）；自由布局画布支持从已发布子流程列表插入并显示 pin 版本号
- [x] 子图作为 LangGraph 子图节点原生挂载（共享外层 checkpointer：实测 LangGraph 1.3.6 中 `checkpointer=None` 继承外层 saver 且恢复前序次数=1，`checkpointer=False` 会被解释为非继承，编译公开参数兼容 `False` 并内部归一），子图内 approval 中断冒泡到外层统一待办并可恢复
- [x] 编译期校验引用深度 ≤ 3、无循环引用、目标版本存在；单测覆盖中断冒泡与版本 pin
