# Day-0 报告 1：不引 Semi UI 的 FlowGram 自由布局验证（骨架 + 测试证据）

- 工单：01-WEB 前端骨架 FlowGram 1.0.16 与 Day-0 报告 1
- Worktree：`/Users/mac/orca/workspaces/deepagents/wf-t01-web`
- 分支：`luokevin87-max/examples/workflow-platform-web`（基线 `fad3f748b`）
- 范围：仅 `examples/workflow-platform/web/**` 与本报告文档
- 结论：**全部 4 项验证通过**（多端口节点无 Semi 渲染、中文表单校验、JSON 往返、canAddLine 防环），15 个 vitest 用例全绿，typecheck 与 build 通过。

## 1. 环境与版本

| 组件 | 版本 | 说明 |
| --- | --- | --- |
| Node | v25.6.1 | 本机（奇数非 LTS 版） |
| npm | 11.9.0 | |
| react / react-dom | 18.3.1 | 精确锁定，避开 React 19 兼容告警 |
| @flowgram.ai/free-layout-editor | 1.0.16 | **精确 pin，无 `^`** |
| vite | 7.3.8 | |
| @vitejs/plugin-react | 5.2.0 | peer 支持 vite 4–8 |
| vitest | 4.1.12 | engines `^20 \|\| ^22 \|\| >=24`，官方支持 Node 25 |
| jsdom | 29.1.1 | engines `^20.19 \|\| ^22.13 \|\| >=24`，官方支持 Node 25 |
| @testing-library/react | 16.3.3 | peer react 18/19 |
| @testing-library/jest-dom | 7.0.1 | peerOptional vitest `>= 0.32` |
| @testing-library/dom | 10.4.2 | RTL 16 / jest-dom 的 peer |
| typescript | 5.9.3 | `tsc --noEmit` 全量检查 `src` + `vite.config.ts` |
| @types/node | 24.19.5 | 依赖扫描测试用 `node:fs` 等 |
| @types/react / @types/react-dom | 18.3.33 / 18.3.7 | |

版本选择依据（实测）：

- `vitest@5.1.2`、`jsdom@30+` 的 `engines` 为 `^22.22.2 || ^24.15.0 || >=26.0.0`，**不含 Node 25**，安装产生 EBADENGINE 警告，故回退到官方支持 Node 25 的 vitest 4.1.12 + jsdom 29.1.1。
- `@testing-library/jest-dom@8.0.0` 的 peerOptional 要求 `vitest >=5 <6`，与 vitest 4 冲突（npm ERESOLVE 实测报错），故用 jest-dom 7.0.1。
- TypeScript 最新稳定为 7.1.2（原生编译器线），骨架阶段取成熟的 5.9.3，降低 FlowGram `.d.ts` 兼容风险。
- 最终 `npm install` 无任何 engine/peer 警告。

## 2. 依赖清单与禁用依赖证据

在 `examples/workflow-platform/web/` 下实测：

```text
$ npm ls @douyinfe/semi-ui @flowgram.ai/form-materials @flowgram.ai/fixed-layout-editor
workflow-platform-web@0.1.0 /…/examples/workflow-platform/web
└── (empty)
（退出码 1：未安装）

$ ls node_modules/@douyinfe
ls: node_modules/@douyinfe: No such file or directory

$ npm ls @flowgram.ai/runtime
└── (empty)

$ ls node_modules/@flowgram.ai | grep -c runtime
0
```

- FlowGram 自身产物也不引用 Semi：`grep -rl "@douyinfe" node_modules/@flowgram.ai/*/dist/` 与全部 `package.json` 均无匹配。
- 顶层依赖（`npm ls --depth=0`）：`@flowgram.ai/free-layout-editor@1.0.16`、`react@18.3.1`、`react-dom@18.3.1` + 11 个 devDependencies（见上表），无其它直接依赖。
- `node_modules/@flowgram.ai/` 下 29 个传递包全部为 `@flowgram.ai/*@1.0.16`（core、document、editor、form、form-core、node、renderer、reactive、free-layout-core、free-lines-plugin、materials-plugin、playground-react 等），另有 `clsx`、`inversify`、`reflect-metadata`、`lodash-es`、`nanoid`。
- **内部 UI 实现说明**：FlowGram 内部经 `free-auto-layout-plugin` 引入 `styled-components@6.7.0`（`free-lines-plugin` 声明 peer `styled-components >=5`），端口 DOM 上有 `sc-*` 类名。这是 FlowGram 自带实现细节，不是直接依赖、不是 Semi UI，渲染路径无 `@douyinfe` 引用。`@emotion/is-prop-valid`、`@emotion/memoize` 是 styled-components 的工具依赖。
- `package-lock.json` 已提交；`node_modules/`、`dist/` 被根 `.gitignore` 忽略（`git check-ignore` 验证，见 §10）。

## 3. 前端骨架结构

```text
examples/workflow-platform/web/
├── index.html                 # lang="zh-CN"
├── package.json               # private、type=module、精确脚本名
├── package-lock.json
├── tsconfig.json              # strict；include src + vite.config.ts（tsc 真检查）
├── vite.config.ts             # vitest: environment jsdom + setupFiles
└── src/
    ├── main.tsx               # createRoot 入口
    ├── App.tsx                # 自由布局最小入口 + rejectReason 提示条
    ├── nodes.tsx              # nodeRegistries、中文 formMeta、默认节点渲染
    ├── cycle-guard.ts         # canAddLine 防环守卫（中文原因）
    ├── styles.css
    ├── vitest-setup.ts        # jest-dom + jsdom polyfill + cleanup
    └── __tests__/
        ├── harness.tsx        # mountEditor / reloadJSON 测试夹具
        ├── multi-port-node.test.tsx
        ├── form-validate.test.tsx
        ├── json-roundtrip.test.tsx
        ├── can-add-line.test.tsx
        └── deps-scan.test.ts
```

要点：

- `scripts` 精确为 `"typecheck": "tsc --noEmit"`、`"test:unit": "vitest run"`、`"build": "vite build"`（另有 dev/preview）。
- `tsconfig.json` 用 `include: ["src", "vite.config.ts"]` 直接检查全部源文件，未用空 `files` + references 的零检查写法；`strict: true`。
- App 的 `canAddLine` 拒绝原因经 React state 暴露在 `data-testid="wf.reject-reason"` 元素中（API 限制见 §6.5）。

## 4. 测试证据（15 用例全绿）

运行：`npm run test:unit`（vitest 4.1.12，jsdom 环境），5 个测试文件全部通过。

### 4.1 多端口节点渲染（`src/__tests__/multi-port-node.test.tsx`，4 用例）

- jsdom 中真实挂载 `FreeLayoutEditor`（`@testing-library/react` render），`ctx.operation`/`initialData` 加载数据后断言：
  - 中文节点标题真实渲染：`wf.node.title.approval-1` = 「审批节点」、`wf.node.title.task-1` = 「任务节点」。
  - 审批节点 2 个命名输出端口真实渲染：`[data-port-entity-id="port_output_approval-1_approve"]`、`…_reject`，均带 `data-port-entity-type="output"`、`data-testid="sdk.workflow.canvas.node.port"`。
  - 端口中文标签「通过」「驳回」渲染（标签由节点组件自绘，见 §6.1）。
  - DOM 中无 `semi-` 类名。
- 节点注册只用 `WorkflowNodeRegistry`（`type` + `meta.defaultPorts` + `formMeta`），渲染只用 `WorkflowNodeRenderer` + `useNodeRender` + 原生 DOM，零 UI 库。

### 4.2 中文表单校验（`src/__tests__/form-validate.test.tsx`，2 用例）

- `formMeta.render` 用原生 `<select>`/`<input>`（经 headless `Field` 组件绑定表单数据），断言 `getByLabelText('审批角色')` 为 SELECT、「审批意见」为 INPUT。
- 非法值（`role: ''`）实测 `FormModelV2.validateWithFeedbacks()` 返回 `feedbackText === '审批角色不能为空'`、`validate()` 返回 `false`；错误文案真实渲染进 DOM（`role="alert"`）。
- `setValueIn('role', 'manager')` 后再校验：`validate()` 返回 `true`，role 无错误 feedback，DOM 错误文案消失。
- 校验 API 获取路径：`node.getData(FlowNodeFormData).formModel` + `isFormModelV2()` 收窄（`.d.ts` 实测，见 §6.3）。

### 4.3 JSON 往返（`src/__tests__/json-roundtrip.test.tsx`，2 用例）

- 含 `sourcePortID` 的多端口边（审批节点 approve/reject 各连一条边到任务节点）加载后 `ctx.document.toJSON()`：边的 `sourceNodeID`/`targetNodeID`/`sourcePortID` 完整保留。
- `toJSON()` → `ctx.operation.fromJSON(json)` → 再 `toJSON()`：3 个节点 `id`/`type`/`data`（含 `role`、`comment`）不变；2 条边的 `sourceNodeID`/`targetNodeID`/`sourcePortID` 一一对应不丢。

### 4.4 canAddLine 防环（`src/__tests__/can-add-line.test.tsx`，3 用例）

- A→B 已连时 `linesManager.canAddLine(B出, C入)` 返回 `true` 且无拒绝记录（链式扩展允许）；随后 `linesManager.createLine({ from: 'B', to: 'C' })` 真实连成 A→B→C。
- C→A、B→A 均被 `linesManager.canAddLine` 拒绝（返回 `false`），守卫回调收到中文原因，包含「会形成环」及路径节点名（节点甲/乙/丙）。
- A→A 自环被拒：SDK 在业务回调前短路返回 `false`（`fromPort.node === toPort.node` 直接判否，回调不触发，`rejects` 为空）；守卫函数 `checkCanAddLine` 直接调用时对自环产出中文原因「不允许把节点连到自身：『节点甲』」。此 API 限制已写入 §6.5 与 §7。

### 4.5 依赖扫描（`src/__tests__/deps-scan.test.ts`，4 用例）

- `package.json` 中 FlowGram 精确 pin `1.0.16`（无 `^`）。
- `package.json` 全部依赖不含 4 个禁用包，且无以 `@flowgram.ai/runtime` 为前缀的包。
- `node_modules` 中不存在 `@douyinfe` 目录、4 个禁用包目录、任何 `runtime*` 目录。
- `src` 渲染路径源码（排除测试文件）不含禁用包字符串。

### 4.6 门禁命令结果

```text
$ npm run typecheck        # tsc --noEmit，退出码 0
$ npm run test:unit        # Test Files 5 passed (5) / Tests 15 passed (15)
$ npm run build            # vite build 退出码 0
                           # dist/assets/index-*.js 909.89 kB（gzip 279.78 kB）
                           # 仅 chunk >500kB 警告（骨架阶段可接受，见 §7）
```

## 5. jsdom 所需 mock 清单（`src/vitest-setup.ts`）

| Mock | 原因（源码依据） |
| --- | --- |
| `ResizeObserver` 桩类（observe/unobserve/disconnect 空实现） | `@flowgram.ai/renderer` 的 `FlowRendererResizeObserver.observe` 无条件 `new ResizeObserver(...)`；jsdom 未实现 |
| `Element.prototype.scrollIntoView` 空实现 | jsdom 未实现，FlowGram 滚动定位会调用 |
| `afterEach(cleanup)`（RTL 卸载） | vitest 未开 `globals`，RTL 自动 cleanup 不生效；不注册则多编辑器 DOM 跨用例累积导致 `getByTestId` 多匹配 |
| 校验后在 `act` 内等一个 `setTimeout(0..20ms)` 宏任务 | FlowGram `Tracker` 的 ReactiveState 刷新经 `setTimeout` 调度（`@flowgram.ai/reactive` 源码），不等则 Field 错误文案不渲染进 DOM |

环境事实（非 mock，但测试依赖）：

- vitest 下 `process.env.NODE_ENV === 'test'`，`PipelineRenderer.updateLayer` 走**同步** `onFlushRequest`（浏览器里才走 MessageLoop 异步），这是画布层在 jsdom 中能即时断言的关键。
- jsdom 无布局（`clientWidth/Height` 为 0），节点/端口仍渲染进 DOM（绝对定位样式为 0/NaN 不影响存在性断言）。

## 6. 关键 API 结论（全部经 `node_modules` 内 `.d.ts` 与产物源码核实）

### 6.1 节点注册与多输出端口

- `WorkflowNodeRegistry extends FlowNodeRegistry<WorkflowNodeMeta>`：`{ type, meta?: Partial<WorkflowNodeMeta>, formMeta?: WorkflowNodeFormMeta, canAddLine?, dataRegistries?, onCreate?, … }`（`free-layout-core/dist/typings/workflow-registry.d.ts`）。
- 端口来自 `meta.defaultPorts: WorkflowPort[]`；未配置时默认 1 入 1 出（`free-layout-core` 产物：`meta.defaultPorts?.slice() || [{ type: 'input' }, { type: 'output' }]`）。
- `WorkflowPort` 真实字段：`portID?: string | number`、`type: 'input' | 'output'`、`location?`、`locationConfig?`、`offset?`、`size?`、`disabled?`、`targetElement?`。**没有 title/label 字段**——命名端口的中文标签必须由节点渲染组件自绘（本骨架在 `PortLabels` 中按 `portID` 映射渲染）。
- 端口实体 id 规则：`port_<type>_<nodeId>_<portID>`（`getPortEntityIdByNodeId`，`free-layout-core` 公开导出）。端口 DOM：`data-testid="sdk.workflow.canvas.node.port"`、`data-port-entity-id`、`data-port-entity-type`（`free-lines-plugin` 的 `WorkflowPortRender`）。
- `FlowNodeMeta` 无 `title` 声明字段，但有 `[key: string]: any` 索引签名；`title` 是社区约定键，本骨架按约定读写并在渲染组件中兜底为 `flowNodeType`。

### 6.2 节点渲染管线

- 每个节点的 React 组件 = 渲染器注册表中 `meta.renderKey || 'node-render'` 对应的组件（`@flowgram.ai/renderer` `getPortalRenderer`）；`materials.renderDefaultNode` 即注册到 `'node-render'` 键（`@flowgram.ai/materials-plugin`）。**不传 `materials.renderDefaultNode` 时默认节点渲染为 `() => null`（空白）**。
- `materials.renderNodes: Record<string, comp>` + `meta.renderKey` 可做按类型分流的渲染器注册。
- `FreeLayoutEditor` = `FreeLayoutEditorProvider` + `EditorRenderer`（`@flowgram.ai/core` 的 `PlaygroundReactRenderer`）；ref 类型为 `FreeLayoutPluginContext`。
- 节点内容经 `FlowNodesContentLayer` 以 React portal 渲染；自定义节点组件内部用 `useNodeRender(node)` hook（返回 `ports`、`data`、`form`、`nodeRef` 等）+ `WorkflowNodeRenderer` 组件（渲染节点容器与端口）。
- 节点引擎（表单/校验）需显式 `nodeEngine: { enable: true }`（`createDefaultPreset` 中 `opts.nodeEngine && opts.nodeEngine.enable !== false` 才注册 node-core 插件）。

### 6.3 表单与校验

- 1.0.16 的节点表单是 V2 引擎：`FormMeta`（`@flowgram.ai/node`）`{ render(props: FormRenderProps), validate?: Record<FieldName, Validate> | ((values, ctx) => Record<FieldName, Validate>), validateTrigger?, defaultValues?, formatOnInit?, formatOnSubmit?, plugins? }`；`render` 必填，`<Form>` 已内置无需自包。
- `Validate`（`@flowgram.ai/form`）签名 `(props: { value, formValues, name, context }) => MaybePromise<string | FormErrorOptions | FormWarningOptions | undefined>`；**返回字符串即错误消息**（中文校验直接返回中文字符串即可）。
- 校验 API（实测可用）：
  - `node.getData(FlowNodeFormData).formModel` 取 `FormModelV2`（用 `isFormModelV2()` 收窄）；
  - `formModel.validate(): Promise<boolean>`；
  - `formModel.validateWithFeedbacks(): Promise<FormFeedback[]>`，`FormFeedback { path, feedbackText?, feedbackStatus? }`（form-core 类型；注意 editor 包未重导出 `FormFeedback` 类型名，可用 `Awaited<ReturnType<FormModelV2['validateWithFeedbacks']>>[number]` 推导）；
  - `getNodeForm(node)`（已废弃标注）返回 `NodeFormProps`，含 `validate(): Promise<boolean>`、`values`、`setValueIn` 等。
- `Field` 组件是 headless 渲染模型（`render` prop 提供 `field`/`fieldState`/`formState`），配合原生 `<input>`/`<select>` 完全够用；**`FieldState.errors` 是 `Record<FieldName, FieldError[]>`，不是数组**（`errors[0]` 恒为 undefined，需 `Object.values(errors).flat()`）。
- `formMeta.render` 输出经 `formModel.render()` 由 `NodeRender`（form-core）在节点内渲染；节点错误态（`FlowNodeErrorData`）存在时 `toNodeJSON` 会抛错（见 §7）。

### 6.4 JSON 往返

- `WorkflowJSON = { nodes: WorkflowNodeJSON[], edges: WorkflowEdgeJSON[] }`；`WorkflowEdgeJSON = { sourceNodeID, targetNodeID, sourcePortID?, targetPortID?, data? }`。
- 导出：`ctx.document.toJSON(): WorkflowJSON`（边经 `WorkflowLineEntity.toJSON()`，空 `portID` 会被删除字段）。
- 加载：`ctx.operation.fromJSON(json: WorkflowJSON): void`（`WorkflowOperationService.fromJSON`，内部 `document.batchAddFromJSON`，同步）；`document.fromJSON` 已标 `@deprecated`。
- 边加载时 `sourcePortID` 直接作为端口 key 解析（`createWorkflowLine` → `linesManager.createLine`），命名端口边往返无损。
- 节点 `data` 经表单引擎保存：`fromNodeJSON` 时 `formData.createForm(formMeta, json.data)`，`toNodeJSON` 时 `data: formModel.toJSON()`。**节点注册若无 `formMeta`，`data` 不会进表单引擎，往返会丢**——所有节点类型都应配 `formMeta`（本骨架 task 节点也配了最小 formMeta）。
- `meta.position` 经 `TransformData` 保留。

### 6.5 canAddLine 与中文原因（票面重点）

- 精确签名（`free-layout-editor/dist/index.d.ts:207`）：
  `canAddLine?: (ctx: FreeLayoutPluginContext, fromPort: WorkflowPortEntity, toPort: WorkflowPortEntity, lines: WorkflowLinesManager, silent?: boolean) => boolean`
- **返回值只有 `boolean`，不支持携带 reason 文本**。中文原因通过回调暴露：`createCycleGuardCanAddLine(onReject)` 在拒绝时把 `{ fromNodeId, toNodeId, reason }` 交给回调，App 用 React state 渲染到 `data-testid="wf.reject-reason"` 提示条（测试中断言原因字符串）。
- SDK 内置短路（`free-layout-core` 产物 `WorkflowLinesManager.canAddLine`）：`fromPort === toPort`、**`fromPort.node === toPort.node`（自环）**、端口类型不是 output→input、端口 disabled 时直接返回 `false`，**业务 `options.canAddLine` 不会被调用**。因此自环场景 App 的 rejectReason 提示条拿不到原因；若产品要求自环也给中文提示，需在 `onDragLineEnd` 等交互入口补挂检查（本骨架的 `checkCanAddLine` 纯函数可直接复用，测试已验证其自环中文原因）。
- 每个节点注册还可用 `WorkflowNodeRegistry.canAddLine?(fromPort, toPort, lines, silent?) => boolean` 做按类型拦截（优先级在 options 级之前）。
- 防环实现（`src/cycle-guard.ts`）：自环检查 → start 节点入边检查（`meta.isStart`）→ end 节点出边检查（`meta.isNodeEnd`）→ 从目标节点沿现有出边 BFS，能到达源节点即成环，原因带完整中文路径（节点标题，缺省回退节点 id）。

## 7. 实测踩坑（后续票务必注意）

1. **`ctx.operation.fromJSON` 不清 `transformer.loading`**：内容层 `FlowNodesContentLayer.render()` 在 `documentTransformer.loading === true` 时直接返回空——节点/端口完全不渲染。只有 `document.fromJSON` 路径（即 `initialData` prop）会置 `loading = false`（全仓仅两处赋值，已 grep 核实）。**首次加载必须走 `initialData`；`operation.fromJSON` 只用于已加载后的重载**。测试夹具 `harness.tsx` 的注释已固化该结论。
2. 自环被 SDK 在业务回调前短路（§6.5），rejectReason 通道覆盖不到自环。
3. `FieldState.errors` 是 Record 不是数组（§6.3），按数组下标取值恒 undefined 且不报错。
4. FlowGram `Tracker` 的 ReactiveState 刷新经 `setTimeout(0)` 调度：测试中改值/校验后要在 `act` 内等一个宏任务再断言 DOM。
5. 节点处于错误态（`FlowNodeErrorData`）时 `document.toJSON()` 会**抛异常**（`toNodeJSON` 内 `throw nodeError`）：导出前应先 `validate()` 或清理错误态。
6. `npm ls @flowgram.ai` 这种写法 npm 会当包名解析报错（EINVALIDTAGNAME），需用完整包名或 `npm ls --depth=0`。
7. 构建产物单 chunk 909.89 kB（vite >500 kB 警告）：FlowGram 全家桶体积所致，骨架阶段可接受；后续可用 `manualChunks`/动态 import 优化。

## 8. 未验证项

- 真实浏览器中的拖拽连线交互：测试通过 `linesManager.canAddLine(...)` 直接调用验证布尔与中文原因；SDK 拖拽路径（`onDragLineEnd` 等）调用的是同一个 `canAddLine`（产物源码核实），但端到端拖拽行为未在 jsdom/真实浏览器验证。
- `useDynamicPort`（按 DOM `data-port-id` 动态计算端口）在 jsdom 无布局环境下未验证；本骨架全部用静态 `defaultPorts`。
- FlowGram i18n、变量引擎（`variableEngine`）、自动布局工具、history undo/redo 未纳入本次验证。
- 票 12/13 的具体内容在本 worktree 不可见，§9 建议基于本报告 API 结论给出，需派发方对照票面确认。

## 9. 对票 12/13 的建议

1. **版本与依赖红线回归**：升级 FlowGram 或增删依赖时，先跑 `deps-scan.test.ts` + `npm ls @douyinfe/semi-ui @flowgram.ai/form-materials @flowgram.ai/fixed-layout-editor`；若未来确有引入 Semi UI 的决策，需显式豁免并更新该测试与本报告结论。
2. **前后端契约用 `WorkflowJSON`**：前端禁引 FlowGram Runtime，执行编排只能在后端实现；后端保存/下发的画布数据建议直接采用 `WorkflowJSON`（`nodes[].id/type/meta.position/data` + `edges[].sourceNodeID/targetNodeID/sourcePortID/targetPortID`），边必须保留 `sourcePortID`（命名端口语义的唯一载体）。
3. **数据加载走 `initialData`**：后端拉取画布数据后作为 `initialData` 传入 `FreeLayoutEditor`（或 `document.fromJSON`），不要用 `operation.fromJSON` 做首次加载（§7.1 loading 陷阱）；`operation.fromJSON` 留给协同编辑/局部刷新。
4. **校验与防环以后端为准**：`canAddLine` 只返回 boolean，前端守卫仅是 UI 层提示（原因走回调侧通道）；成环、端口类型、start/end 约束应在后端提交时再校验一次，前端规则（`checkCanAddLine`）可作为共享逻辑移植到后端。
5. **测试基建复用**：`harness.tsx`（mountEditor/reloadJSON）+ `vitest-setup.ts`（ResizeObserver/scrollIntoView/cleanup/宏任务等待）可直接作为后续前端票的测试基座；vitest/jsdom/jest-dom 版本组合勿升到不支持 Node 25 的版本线（§1）。
6. **节点注册规范**：每种节点类型必须配 `formMeta`（否则 `data` 往返丢失），端口标签在节点渲染组件自绘（`WorkflowPort` 无 label 字段）；中文文案集中在 `nodes.tsx` 一类模块便于审查。

## 10. 附：验证命令与结果汇总

```text
$ cd /Users/mac/orca/workspaces/deepagents/wf-t01-web
$ git branch --show-current   # luokevin87-max/examples/workflow-platform-web
$ git rev-parse HEAD          # fad3f748bd8b5fab41c4a398170ddeb158998035（基线，提交前）

$ cd examples/workflow-platform/web
$ npm install                 # added 217+3 packages，无 engine/peer 警告
$ npm run typecheck           # 退出码 0
$ npm run test:unit           # Test Files 5 passed (5)，Tests 15 passed (15)
$ npm run build               # 退出码 0（chunk >500kB 警告）
$ npm ls @douyinfe/semi-ui @flowgram.ai/form-materials @flowgram.ai/fixed-layout-editor
                              # (empty)，退出码 1
$ ls node_modules/@douyinfe   # No such file or directory
$ npm ls @flowgram.ai/runtime # (empty)
$ git check-ignore -v examples/workflow-platform/web/node_modules examples/workflow-platform/web/dist
                              # 根 .gitignore 的 node_modules/ 与 dist/ 规则命中（提交前复核）
```
