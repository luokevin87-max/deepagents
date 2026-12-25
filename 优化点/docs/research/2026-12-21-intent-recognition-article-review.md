# 意图识别教程评审：合理性、主流 harness 对照与 deepagents 落点

- 日期：2026-12-21
- 评审对象：`onceMisery/learning-hub` → `tracks/agent/tutorial/01-意图识别.md`（下称「原文」）
- 证据口径：原文全文精读；deepagents 本地仓库 `d3040ba`（0.7.46）源码；Claude Code / Roo Code / OpenHands 官方文档（2026-12 读取）；Codex 以原文所引 commit `44b857c`（2026-09-22）为主，另用 2026-12-21 的 `main` 做存活核对
- 关联上下文：`03-Agent Server架构设计.html` 的路由层（「两级分发：域 → agent；意图识别兜底」）；同日 `2026-12-21-agent-loop-guard-and-error-interception.md`；`受限解码与输出质量治理笔记.md`

## 顶层结论

1. **原文在「垂直业务型 Agent（封闭意图集、高流量 C 端）」这个设定内基本成立，工程成熟度高于多数同类文章。** 核心贡献是四件事：把意图从「标签」升级为「控制契约」；把意图写成数据、把模型输出当不可信输入；把多轮状态与硬约束当一等公民；把评估集与版本留痕前置。这些都能落到 deepagents 的 middleware / state 上。
2. **原文的普适化措辞过头。** 开篇「Agent 的第一道分诊台」「必须是一个独立步骤」只在意图集封闭、误判代价高、需要独立灰度时成立。Codex、Claude Code、Roo Code、OpenHands 以及 deepagents 本身，**默认路径都不做 LLM 意图分类**——它们把「意图空间」压成显式入口 / 封闭枚举 / 渐进披露，开放语义交给主模型。原文 §10 对 Codex 的拆解其实已经给出了正确边界，只是这个边界没有回写到开篇。
3. **对 deepagents 的正确结合方式不是「加一个意图分类器」，而是三件更窄的事：**
   - **约束/契约账本（最高 ROI）**：把用户硬约束、软偏好做成 state 字段，跨轮、抗压缩、首尾注入、传给隔离子 Agent；
   - **入口规则层 + 可选 IntentMiddleware**：规则层放 CLI `UserPromptSubmit` hook 或 SDK `before_agent`；分类器只作为业务型 Agent 的 opt-in middleware，单次结构化调用，不做三层级联与多识别器仲裁；
   - **先建评估集**：没有约束违反率 / 误路由率的基线，分类器 Top1 没有意义。
4. **分类器放哪**：业务型平台放 **Agent Server 路由层**（图调用之前，独立指标/灰度/回滚），SDK 放 **用户 middleware**，CLI 放 **hook 规则层**；**不进 deepagents 核心默认栈**。

## 一、原文核心主张逐条判定

| # | 原文主张 | 判定 | 依据 / 保留意见 |
|---|---|---|---|
| 1 | 意图识别是控制平面第一个决策，产出控制契约（意图+槽位+约束+置信度），不是标签（§1、§1.3） | **对封闭意图集成立；对通用 harness 有前提** | 契约化是对的：它决定 Spec、上下文、工具、风险与审批。但「必须独立成步」只在意图集封闭、误判代价高时成立；开放语义下主模型本身就是分诊器 |
| 2 | 意图是数据（IntentSpec），模型输出是不可信输入，校验层四件事 + 有界自纠错（§2.1–2.4） | **成立** | 与 `受限解码与输出质量治理笔记` 的「形/义分开」一致。deepagents 已有同构先例：`GraderResponse` 校验、auto-mode 的 `_ClassifierVerdict`（`extra=forbid`、deny 必须有 reason） |
| 3 | `reason` 排在结论字段之前，经验提升 10%–15%（§1.3） | **方向成立，数字缺证据** | 字段顺序即自回归生成顺序，先想后判有道理；10%–15% 无出处，不应写进验收口径 |
| 4 | 三层级联（规则→轻量→深度）+ 置信度闸门 0.85/0.60（§3） | **高流量 C 端合理；通用 Agent 过重** | 原文自己承认 confidence 未校准、仲裁「不建议先做」。每轮多一次调用对交互式编码 Agent 的 TTFT 与 prompt cache 不友好；深度推理层与主模型重复付费 |
| 5 | 候选收缩：向量 topN、>20 考虑层级化、30 硬门槛（§4） | **大目录合理；小目录无必要** | 数字是经验值。deepagents 的 `SkillsMiddleware` 已用「全量 name+description 进 prompt + 正文按需」解决几十个以内的渐进披露；到 30+ 再考虑检索/层级 |
| 6 | 多轮状态六条规则；约束带作用域与失效条件；首尾三明治（§5） | **最值得采纳，成立** | 与 deepagents 现状直接对应：摘要压缩会丢早期消息；隔离子 Agent 只看到 `task` 的 description（`subagents.py:548`）。状态字段天然抗压缩 |
| 7 | `unsupported` / `unclear` 双出口，澄清由 missingSlots 驱动（§6） | **成立，但澄清阈值要按场景收紧** | 交易型流程缺必填槽必须问；编码 Agent 的很多「槽位」应靠读仓库/工具补齐，过度澄清很烦人。只在不可逆操作或高风险歧义时强制问 |
| 8 | 多意图默认不支持，交给 Plan（§7） | **成立** | deepagents 有 todo 工具与 subagents；Claude Code 有 plan mode；与主流一致 |
| 9 | 五类测试样本、分意图指标、阈值帕累托调优、线上负样本、版本留痕（§8） | **成立且最被低估** | 需补端到端指标（任务成功率、轮数、成本、延迟），否则 Top1 提升不一定转化为任务收益 |
| 10 | 成本模型：规则层兜住「继续」等，轻量层扛 80% 流量（§3） | **偏乐观** | 未计多轮分类要带历史、自纠错最多 2 次、深度层、契约注入导致的主模型 prompt 膨胀；对高 QPS 可接受，对单用户交互式编码不划算 |
| 11 | Codex 没有 LLM 意图分类：`TaskKind {Regular, Review, Compact}` + if-else + 独立 Review 运行时（§10） | **取证扎实，结论成立；快照会漂移** | 原文明确钉在 commit `44b857c`（2026-09-22）。本轮核对 2026-12-21 `main`：`tasks/mod.rs` 仍有 `SessionTask` / `spawn_task`，`spawn_task` 首行仍是 `abort_all_tasks(Replaced)`；`TaskKind` 已移到 `state` 模块，行号不可复用 |
| 12 | 「变体 2（不识别，放进主循环）没有边界、没有指标、没有灰度、无法回滚」（§1） | **过头** | 主循环仍可度量任务成功率、工具选择、成本并做 prompt/skill 灰度；显式分类不是可观测性的唯一来源。主流 harness 正是靠结果指标 + hooks 灰度 |

**可行性结论**：所需构件在 deepagents 全部现成——Pydantic 结构化输出、`state_schema`、middleware hooks、checkpointer、`interrupt()` / HITL、`pinned_skills`、prompt caching。真正的成本不在代码，而在：意图表维护、评估集、多轮状态归并、置信度校准、以及分类器带来的关键路径延迟。骨架 1–2 天可搭，可信要按周计。

## 二、与主流 agent harness 对照

| Harness | 自然语言默认路径 | 显式入口 / 封闭枚举 | 命中后改变什么 | 有 LLM 意图分类吗 | 证据 |
|---|---|---|---|---|---|
| **Codex CLI** | 直接 `RegularTask`，一次判断都不做 | `TaskKind {Regular, Review, Compact}`；`/review`、`codex review`、app-server `review_start` 三入口汇到 `Op::Review`；clap `conflicts_with_all` 守正交 | Review 重建 `TurnContext`：换模型、裁工具、换 rubric、锁审批、起独立子会话；`Detached` 走技能引用 | **否** | 原文 §10（commit `44b857c`）；2026-12-21 `main` 存活核对 |
| **Claude Code** | 主模型 agentic loop（收集上下文→行动→验证），无意图分类层 | 斜杠命令；权限模式 manual / acceptEdits / plan / auto；`/plan` 或 Shift+Tab 进 plan mode | 权限模式决定审批；plan mode 先探索再出计划；skills 名称+描述常驻、正文按需；subagents 隔离上下文；hooks 在生命周期注入/阻断 | **否**（Auto 权限模式有后台安全分类器，判**风险**不判意图） | Claude Code 官方文档（how-it-works / features-overview / 速查表，2026-12 读取） |
| **Roo Code** | 当前 mode 的 roleDefinition + tool groups | 五种 mode（code / ask / architect / debug / orchestrator）；`/architect` 等或快捷键切换；模型可调 `switch_mode` 但**需用户批准** | 换 system prompt、工具组、文件限制、模型 | **否**（`switch_mode` 是模型工具调用 + 用户审批） | Roo 官方文档（using-modes / switch-mode） |
| **OpenHands** | CodeAct 主循环 | keyword-triggered microagents / skills：关键词**字符串匹配**；repo 级 always-on；task skills 带结构化输入 | 命中关键词注入知识、MCP 工具、流程 | **否**（确定性关键词匹配） | OpenHands 文档（microagents / skill trigger） |
| **deepagents / deepagents-code** | `create_deep_agent` 无路由，主模型循环 | 46 个内置斜杠命令（`command_registry.py:78`）；approval modes manual/auto/yolo；`/goal` + rubric；`UserPromptSubmit` hook | Skills 渐进披露 + `pinned_skills`；`task` 子 Agent；HITL；Auto 模式分类器判**审批风险** | **否**（意图）；**是**（auto_mode 风险分类器：封闭 allow/deny） | 本地源码 `d3040ba` |
| 对照：客服/对话平台（Dialogflow / Rasa / Lex 一类） | 不适用 | 意图目录 + 槽位 + 置信度阈值 + 澄清 | 按意图加载 flow / agent / 工具 | **是**（NLU 分类器） | 原文模式的来源；本轮未逐家回源 |

**一致性判断：方向一致，形态不同。**

- **一致的部分（原则层）**：封闭/确定性输入用规则或枚举；开放语义交给主模型；候选先收缩/渐进披露；结构化输出后仍要校验；拒识与澄清留出口；先有评估集再谈准确率。这些在 Codex、Claude Code、deepagents 里都能找到同构实现。
- **不一致的部分（形态层）**：原文的完整形态（独立分类步骤 + 三层级联 + 置信度闸门 + 40 类意图目录 + 槽位填充）是**客服/业务型 Agent** 的形态；主流 coding harness 用**显式 UI/CLI 入口 + 封闭枚举 + 渐进披露 + 主模型自行判断**，把「需要分类的意图」压到只剩个位数，甚至为零。
- **为什么 coding harness 不这么做**：意图空间开放（「帮我看看这个报错」没有有限枚举）；主模型本身就是最强分类器；额外调用伤 TTFT 与 prompt cache；显式入口已覆盖高价值确定性意图；误路由比不路由更贵。
- **反例边界**：Claude Code Auto 的安全分类器、deepagents-code `auto_mode.py` 的审批分类器，都是「封闭、高风险、低维决策」的独立分类器，且 fail-closed、结构化 verdict、绑定 `tool_call_id`。这恰好印证原文的原则——**能确定性算的别让模型猜；高风险才独立分类**——而不是支持「所有 Agent 都要先做意图分类」。

## 三、deepagents 现状：已有原语与缺口

| 能力 | 现状 | 代码锚点 | 对应原文概念 |
|---|---|---|---|
| 显式命令路由 | 46 个内置斜杠命令；`/goal` 建目标与验收标准；`/auto` `/manual` `/yolo` 切审批模式 | `libs/code/deepagents_code/command_registry.py:78`、`:163` | Codex 式「封闭枚举 + 代码判定」 |
| 用户 middleware 插入位 | 插在 core 栈之后、tail 栈之前；同名 `.name` 可原地覆盖内置 | `libs/deepagents/deepagents/graph.py:223`、`:1002`、`:1039` | IntentMiddleware / ConstraintMiddleware 的挂载位 |
| 状态与检查点 | `state_schema` 可扩展；`PrivateStateAttr` 藏内部字段；checkpointer 跨轮持久化 | `libs/deepagents/deepagents/graph.py:309`；`middleware/rubric.py:260-296` | 控制契约、多轮状态 |
| 渐进披露 / 技能路由 | skills 元数据进 prompt、正文按需；`pinned_skills` 可在下一模型调用前钉入 `SKILL.md` | `middleware/skills.py:354`、`:1158`、`:1251`、`:1306`；`_tool_disclosure.py:72` | 候选收缩、命中后装载 Spec |
| 子 Agent 委派 | `task` 工具按 name/description 选子 Agent；**默认隔离：子 Agent 只看到任务描述** | `middleware/subagents.py:541-556`、`:1036` | 识别即路由；也是约束丢失的根因 |
| 模型输出校验先例 | `RubricMiddleware`：`GraderResponse` 结构化 + 校验，`after_agent` 可 `jump_to="model"` 迭代 | `middleware/rubric.py:309`、`:491`、`:659` | 校验层、自纠错、评估 |
| 分类器先例 | auto-mode 审批分类器：`_ClassifierVerdict`（allow/deny/category/reason，`extra=forbid`，deny 必填 reason）、`AutoDecision` 绑定 `tool_call_id`、有界对话状态、fail-closed | `libs/code/deepagents_code/auto_mode.py:124`、`:249`、`:301`、`:318`、`:3127` | 「模型输出是不可信输入」的现成家风 |
| 入口 hook | `UserPromptSubmit`：stdin 收 prompt，可回注 context、抑制原 prompt、block；默认超时 30s | `hooks/models/domain.py:178`、`:381`；`hooks/capabilities.py:116-127`；`tui/textual_adapter.py:2125-2148` | 入口规范化 + 规则层 |
| 澄清 / 审批 | CLI `ask_user` 工具；SDK `interrupt_on` → `HumanInTheLoopMiddleware` | `libs/code/deepagents_code/ask_user.py:338`；`graph.py:1029` | 澄清、审批门 |
| 压缩与缓存 | `SummarizationMiddleware` 替换历史；tail 栈有 prompt caching | `middleware/summarization.py`；`graph.py:408-424` | 约束抗压缩、首尾三明治的约束条件 |

**缺口（grep 全仓 `intent` 仅命中 `_WriteIntent` 等无关符号）**：

1. 没有意图/契约模块，也没有「当前意图 + 槽位」的跨轮状态；
2. 没有约束账本：用户说的「不要改 A 接口」只存在于消息历史里——**会被摘要压缩掉，也传不到隔离子 Agent**（`subagents.py:548` 明确「agent sees only the prompt you give it」）；
3. SDK 没有入口 hook（只有 CLI 有 `UserPromptSubmit`），`create_deep_agent` 默认路径没有规则闸门；
4. 没有意图/约束相关的评估集与指标（`libs/evals` 是通用能力评估）。

## 四、三种挂载形态对比

| 形态 | 位置 | 适合 | 代价 / 边界 |
|---|---|---|---|
| **A. 平台路由层**（推荐给业务型平台） | Agent Server 在调用 graph 之前：两级「域 → agent」规则；意图识别兜底；契约经 `state_schema` 字段或前置 system message 传入 graph | 多业务域、多 Agent；需要独立指标、灰度、回滚 | 平台层要持有会话路由状态；03 文档路由层已规划，属于「本来就该在这」 |
| **B. SDK opt-in middleware** | `create_deep_agent(middleware=[IntentMiddleware(...)])` | 单个业务 Agent；意图集封闭（<30）；槽位/约束要贯穿主循环与子 Agent | 用户 middleware 在 `SkillsMiddleware` 之前：`before_agent` 看不到 `skills_metadata`，也改不了 skills 段；分类器在关键路径；需自建评估 |
| **C. CLI `UserPromptSubmit` hook** | deepagents-code hooks v2；只适合 L0 | 显式命令、关键词路由、约束提醒、阻断 | 子进程、默认 30s 超时、只有 prompt 没有历史/状态；**不要在这里做 LLM 分类** |
| **D. 进核心默认栈** | deepagents 默认 middleware | 不推荐 | 通用 harness 默认路径不应加分类器：延迟、缓存、误路由，且意图集不封闭 |

## 五、IntentMiddleware 设计草案（若立项 06）

### 5.1 契约与状态

```python
class Constraint(BaseModel):
    text: str
    kind: Literal["hard", "soft"]
    scope: Literal["thread", "task", "turn"]
    source_turn_id: str
    expires_after: int | None = None      # 轮数；None=不失效

class IntentRecord(BaseModel):
    reason: str                           # 先想后判：Pydantic 字段顺序即 schema/生成顺序
    intent: str                           # validate 时对照 IntentSpec 目录
    slots: dict[str, Any] = {}
    missing_slots: list[str] = []
    constraints: list[Constraint] = []
    preferences: list[str] = []
    confidence: float = 0.0
    need_clarification: bool = False
    layer: Literal["rule", "inherited", "model"] = "model"

class IntentState(AgentState):
    intent_record: NotRequired[Annotated[IntentRecord | None, PrivateStateAttr]]
    constraints: NotRequired[Annotated[list[Constraint], _merge_constraints]]  # 按 id 去重 + 失效
    _intent_turn_id: NotRequired[Annotated[str | None, PrivateStateAttr]]      # interrupt resume 去重
```

### 5.2 文章步骤 → deepagents 钩子映射

| 原文步骤 | deepagents 钩子 | 注意事项 |
|---|---|---|
| L0 规则（继续/取消/恢复/显式命令） | `before_agent`（SDK）/ `UserPromptSubmit` hook（CLI） | 只吃规范化后的输入；取消、恢复是状态流转，不是 unclear |
| L1 轻量分类（单次结构化调用） | `before_agent`：`model.with_structured_output(IntentResult)` | 每个用户轮一次；续写/命中上一意图时跳过；带**有界历史**（最近 N 条 + 上一轮契约），可复用 auto-mode 的有界对话状态思路；超时/异常降级为 `unclear`，不崩 |
| 校验层（枚举、槽位白名单、重算 missing、confidence 归一） | 纯 Python，在 `before_agent` 内完成 | 自纠错最多 1 次（交互场景）；校验失败 → `unclear` 或部分采纳 |
| 契约注入 + 工具裁剪 + 技能装载 | `wrap_model_call`：`append_to_system_message`；`request.override(tools=...)`（先例 `_tool_exclusion.py:61`、`_tool_disclosure.py:92`）；`pinned_skills`（`before_agent` 写，`SkillsMiddleware.before_model` 消费） | 静态意图目录放稳定前缀（保 prompt cache），动态契约放尾部；与 `SkillsMiddleware` 的顺序：用户 middleware 在前，看不到 `skills_metadata` |
| 澄清 / 拒识 | `wrap_model_call` 不调用 handler、直接返回含澄清问题的 `ModelResponse`（wrap 钩子允许零次调用）；或 `before_model` + `@hook_config(can_jump_to=["end"])`；交互场景优先让主模型调 `ask_user` | 只有 `missingSlots` 驱动；高风险/不可逆才强制问 |
| 约束贯穿 + 作用域 | state 字段 + 每次 `wrap_model_call` 从 state 重注入（抗摘要压缩） | 子 Agent 隔离：`task` 工具包一层 `wrap_tool_call`，把当前硬约束前置到任务描述；或改用 fork 子 Agent |
| 多轮归并（继承/保守切换/槽位合并/取消/恢复） | `before_agent` 读上一轮 `intent_record` 与 `constraints` | 用最后一条 `HumanMessage.id` 去重；interrupt 恢复可能重跑 `before_agent` |
| 留痕与版本 | trace / callback / stream event：每层候选、置信度、是否升级、最终采纳、prompt 与意图表版本 | 不记 trace，三个月后查不出准确率为何下降 |

### 5.3 骨架

```python
class IntentMiddleware(AgentMiddleware[IntentState, ContextT, ResponseT]):
    state_schema = IntentState

    def __init__(self, catalog, model, rules=(), max_history=6): ...

    def before_agent(self, state, runtime, config):
        msg = last_human(state["messages"])
        if state.get("_intent_turn_id") == msg.id:        # interrupt 恢复去重
            return None
        prev = state.get("intent_record")
        if (hit := self.rules.match(msg.text)):            # L0：继续/取消/恢复/显式命令
            rec = hit.to_record(prev)
        elif prev and is_continuation(msg.text, prev):     # 继承：只更新槽位
            rec = prev.merge_slots(msg.text)
        else:
            raw = self.classifier.invoke(bounded_history(state, self.max_history))
            rec = validate(raw, self.catalog, prev)        # 枚举/白名单/重算 missing/归一
        return {"intent_record": rec, "constraints": merge_constraints(state, rec),
                "_intent_turn_id": msg.id}

    def wrap_model_call(self, request, handler):
        rec = request.state.get("intent_record")
        if rec is None:
            return handler(request)
        if rec.need_clarification and self.strict_clarify:
            return ModelResponse(AIMessage(self.clarify_question(rec)))   # 短路，不问主模型
        req = request.override(
            system_message=append_to_system_message(
                request.system_message, render_contract(rec, request.state)),
            tools=prune_tools(request.tools, rec),
        )
        return handler(req)
```

### 5.4 必须先验证的 API 细节（本轮未实跑）

- `before_agent` 的 state 更新在同一 invocation 内对 `SkillsMiddleware.before_model` 是否可见（理论上可见，需单测）；
- `interrupt()` 恢复时 `before_agent` 是否重跑、`HumanMessage.id` 是否稳定；
- `wrap_model_call` 短路返回的 `ModelResponse` 构造方式与流式事件表现；
- 目标 provider 的 `with_structured_output` 走 ProviderStrategy 还是 ToolStrategy、是否支持 `extra=forbid` 语义；
- 动态契约放在 system 尾部是否影响现有 prompt caching 命中率。

## 六、评估与分阶段

### 6.1 评估集与指标

| 类别 | 样本来源 | 看什么 |
|---|---|---|
| 标准表达 / 口语化表达 | 原文 §8.1 五类 | Top1、TopK、分意图准确率 |
| 槽位缺失 | 同上 | 追问率、澄清后收敛率、乱猜率 |
| 拒识样本 | 同上 | 误拒率、漏拒率 |
| 易混淆样本 | 同上 | 边界对（推荐/查询/比较）混淆矩阵 |
| 跨轮补充 / 约束识别 / 意图切换 / 多意图 | 原文「有余力再补」四类 | 继承正确率、约束识别准确率、约束违反率 |
| 端到端 | `libs/evals` 跑真实任务 | 任务成功率、轮数、成本、延迟 p50/p95、**约束违反率** |

口径提醒：对 deepagents 这类执行型 Agent，真正的 KPI 是**约束违反率**与**任务成功率**；分类器 Top1 只是中间指标。README 的收录标准要求「可验证」，所以立项时评估集必须先于实现。

### 6.2 分阶段

- **M0（评估先行）**：60–100 条样本，覆盖上表；跑现有 deepagents 得基线（尤其约束违反 case）。
- **M1（约束账本，不碰分类器）**：`ConstraintMiddleware` + state + 每次模型调用重注入 + `task` 工具前置约束 + `/constraints` 可见；用评估集验证约束违反率下降。**这是最高 ROI、也最可能被上游接受的一块。**
- **M2（L1 分类器，opt-in）**：IntentSpec 目录 + 单次结构化分类 + 校验 + 澄清/拒识 + 留痕；跳过续写轮；测延迟增量与 Top1。
- **M3（多轮与路由）**：继承/合并/保守切换/取消恢复；`pinned_skills` / 工具裁剪；需要时在平台路由层做「域 → agent」两级分发。
- **M4（规模）**：目录 >20–30 才考虑检索收缩/层级；深度推理层只在评估显示「歧义样本 L1 确实搞不定」时加；多识别器仲裁基本不做。

### 6.3 立项切分（若拍板 06）

| 子项 | 内容 | 优先级 | 是否改核心 |
|---|---|---|---|
| OP-06.1 | 约束账本 middleware（state + 重注入 + 子 Agent 传播） | P1 | 否，用户 middleware |
| OP-06.2 | 入口规则层（SDK `before_agent` 规则 / CLI hook 示例） | P1 | 否 |
| OP-06.3 | 可选 `IntentMiddleware`（业务型 Agent opt-in）+ 评估集 | P2 | 否 |

## 七、口径风险与未核实

- **原文数字均未给出处**：10%–15%、20/30 门槛、99%/80%–90% Top1、schema 嵌套/枚举/字段上限——只能当经验值，需用自家评估集标定。
- **Codex 证据是快照**：原文钉在 `44b857c`（2026-09-22）；2026-12-21 `main` 的 `turn.rs` 已改，`TaskKind` 移到 `state` 模块；结论仍成立但行号不可复用。
- **Claude Code 文档为 2026-12 版本**：Auto 模式的后台分类器判的是操作风险/审批，不是意图；官方文档没有 LLM 意图路由层。
- **未实跑**：5.4 的 API 细节、分类器延迟与成本、prompt cache 影响均需原型验证。
- **定位差异**：原文默认读者是业务型/C 端 Agent 开发者；deepagents 是通用 harness + 编码 CLI。直接搬三层级联会过重，只搬「契约 + 约束 + 校验 + 评估」才对路。

## 八、建议下一步

1. **先拍板定位**：这是给业务型 Agent 平台（与 03 文档路由层配套）做，还是给 deepagents 上游做？前者建议立项 06（OP-06.1 先行）；后者只提约束账本 + 文档示例，`IntentMiddleware` 放 examples/社区包。
2. **若立项**：M0 评估集与 M1 约束账本先做，M2 分类器等 M1 的约束违反率基线出来再决定。
3. **需要确认的三个参数**：意图目录归谁维护、严格澄清的触发条件、约束作用域默认值（thread/task/turn）。
