# 07: 02 M4 模型起草主入口（/workflow draft + 名册注入 + 干跑 + 结构化回灌）

**What to build:** 02 M4 模型起草主入口（/workflow draft + 名册注入 + 干跑 + 结构化回灌）（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 06 (02 M3 阶段声明与运行前批准)

**Status:** completed（已合入 `main`，PR #16）

- [x] 用户无需手写脚本：用户发起 /workflow draft <目标> 后，模型起草 .deepagents/workflows/<name>.js 草稿（注入已注册子代理名册 + 可用原语签名）
- [x] 生成期闸门三步：静态校验（meta/phases/白名单/子代理名册）+ 干跑（dry_run=True，task 换 stub，不派发子代理、不产生模型成本）+ 结构化回灌（错误含行号/规则/期望值，最多重写 3 轮）
- [x] 仅三步全过后才把草稿呈现给人批准；批准后才写入 .deepagents/workflows/，未批准不落盘；编造 subagentType/越界 phase/白名单外调用均被拒
- [x] 验收以"模型起草→校验/干跑→人批准→运行"为主线；干跑与真跑共享同一控制流语义；单测覆盖 dry_run 与错误回灌，集成测试覆盖未批准不落盘
