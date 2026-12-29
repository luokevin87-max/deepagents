# 16: 发布不可变版本 pin、草稿乐观锁与模块接口端到端

**What to build:** 发布不可变版本 pin、草稿乐观锁与模块接口端到端（端到端可独立演示/验收的垂直切片；范围与边界以总体计划 §4 为准）。

**Blocked by:** 15 (并行与 SSE/取消)

**Status:** completed（已合入 `main`，PR #27）

- [x] workflows/drafts（revision 乐观锁 409）/versions（不可变快照、剔除 ui 的规范 ir_sha256）/publish/modules/modules/{id}/runs API 落地
- [x] 画布顶栏加保存草稿（冲突提示）、检查流程（校验报告弹窗）、发布上线与版本下拉框；试运行钉住发起时草稿快照
- [x] 第三方脚本只调 GET /modules → POST /modules/{id}/runs → SSE → resume 完成全流程；改草稿不影响已发布运行；旧版本审批 run 跨新版本发布仍按旧图恢复
- [x] A6/C3/C4/C5/C6 验收通过
