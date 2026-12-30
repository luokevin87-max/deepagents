import { FreeLayoutEditor } from '@flowgram.ai/free-layout-editor';
import { toCanvasJSON } from '../workflow-adapter/adapter';
import { ApprovalEditor } from '../approval-editor';
import { ApprovalTodoPanel } from '../approval-todo-panel';
import { ConditionEditor } from '../condition-editor';
import { freeLayoutIsDisabledPort, freeLayoutIsErrorLine } from '../cycle-guard';
import { appNodeRegistries, RenderDefaultNode } from '../nodes';
import { NodeStatusContext } from '../node-status-context';
import { ADDABLE_NODE_TYPES } from '../node-library';
import { AgentInspector, MappingInspector, ParallelInspector, StartInspector, ToolInspector } from '../node-forms';
import { roleOptionsFromCatalog } from '../registry-catalog';
import type { JsonSchema } from '../registry-catalog';
import { SubgraphInspector } from '../subgraph-editor';
import { nodeTitleInIr, PALETTE_ICONS, PALETTE_SHORT_DESC, PALETTE_SHORT_LABEL } from './designer-constants';
import type { WorkflowDesignerController } from './use-workflow-designer-controller';

export function DesignerBody({ c }: { c: WorkflowDesignerController }) {
  const {
    libraryType, setLibraryType, readonly, handleAddNode, publishedModules, subgraphModuleChoice,
    setSubgraphModuleChoice, subgraphInsertPin, setSubgraphInsertPin, insertVersions,
    handleInsertSubgraphFromModule, canUndo, performUndo, canRedo, performRedo, statusContextValue,
    canvasKey, ctxRef, canAddLine, handleCanvasContentChange, todos, handleResumeTodo,
    runError, runOutput, ir, selectedNode, setSelectedNodeId, setHighlightedFieldPath,
    setHighlightedIssueKey, handleDuplicateNode, handleDeleteNode, canDeleteSelected, upstreamOptions,
    highlightedFieldPath, inspectorIssues, handleLocateIssueFromField, catalog, handleBranchesChange,
    handleApprovalConfigChange, handleNodeConfigPatch, handleMappingChange, handleNodeOutputSchemaChange,
    subgraphTargetVersions, selectedNodeState, validationSummary, highlightedIssueKey, validationIssues,
    handleIssueLocate,
  } = c;
  return (
      <div className="wf-body">
        <aside className="wf-palette" aria-label="节点库面板" data-testid="wf.palette">
          <div className="wf-panel-title">节点库</div>
          <p className="wf-palette-desc">点击卡片添加节点到画布</p>
          <div className="wf-palette-quick">
            <select
              aria-label="选择要添加的节点类型"
              data-testid="wf.node.library.select"
              value={libraryType}
              disabled={readonly}
              onChange={(e) => setLibraryType(e.target.value)}
            >
              {ADDABLE_NODE_TYPES.map((item) => (
                <option key={item.type} value={item.type}>
                  {item.label}
                </option>
              ))}
            </select>
            <button
              type="button"
              className="wf-btn wf-btn-small"
              data-testid="wf.node.library.add"
              disabled={readonly}
              onClick={() => handleAddNode(libraryType)}
            >
              添加节点
            </button>
          </div>
          <div className="wf-palette-grid">
            {ADDABLE_NODE_TYPES.map((item) => {
              const testId =
                item.type === 'parallel_fork'
                  ? 'wf.parallel.add-fork'
                  : item.type === 'parallel_join'
                    ? 'wf.parallel.add-join'
                    : item.type === 'approval'
                      ? 'wf.approval.add-node'
                      : `wf.palette.add.${item.type}`;
              return (
                <button
                  key={item.type}
                  type="button"
                  className={`wf-palette-card wf-palette-card--${item.type}`}
                  data-testid={testId}
                  data-node-type={item.type}
                  title={item.description}
                  disabled={readonly}
                  onClick={() => handleAddNode(item.type)}
                >
                  <span className="wf-palette-icon" aria-hidden="true">
                    <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
                      <path d={PALETTE_ICONS[item.type] ?? PALETTE_ICONS.assign} />
                    </svg>
                  </span>
                  <span className="wf-palette-card-title">
                    {PALETTE_SHORT_LABEL[item.type] ?? item.label}
                  </span>
                  <span className="wf-palette-card-sub">{PALETTE_SHORT_DESC[item.type] ?? ''}</span>
                </button>
              );
            })}
          </div>

          <div className="wf-palette-subflow">
            <div className="wf-subsection-title">引用已发布子流程</div>
            <label className="wf-field">
              <span>已发布子流程</span>
              <select
                aria-label="选择要插入的已发布子流程"
                data-testid="wf.subgraph.module-select"
                value={subgraphModuleChoice}
                disabled={readonly}
                onChange={(event) => setSubgraphModuleChoice(event.target.value)}
              >
                <option value="">请选择已发布子流程</option>
                {publishedModules.map((item) => (
                  <option key={item.workflow_id} value={item.workflow_id}>
                    {item.title} ({item.workflow_id}) · 最新 {item.version_label || `v${item.version}`}
                  </option>
                ))}
              </select>
            </label>
            <label className="wf-field">
              <span>固定版本</span>
              <select
                aria-label="选择插入子流程的固定版本"
                data-testid="wf.subgraph.insert-version"
                value={subgraphInsertPin}
                disabled={readonly || !subgraphModuleChoice}
                onChange={(event) => setSubgraphInsertPin(event.target.value)}
              >
                {!insertVersions.some((item) => !item.deprecated && String(item.version) === subgraphInsertPin) && subgraphInsertPin ? (
                  <option value={subgraphInsertPin}>v{subgraphInsertPin}</option>
                ) : null}
                {insertVersions
                  .filter((item) => !item.deprecated)
                  .map((item) => (
                    <option key={item.version} value={item.version}>
                      v{item.version}
                    </option>
                  ))}
              </select>
            </label>
            <button
              type="button"
              className="wf-btn wf-palette-insert-btn"
              data-testid="wf.subgraph.insert-button"
              disabled={readonly || !subgraphModuleChoice}
              onClick={() => void handleInsertSubgraphFromModule()}
            >
              从已发布子流程插入
            </button>
          </div>
        </aside>

        <div className="wf-main-column">
          <div className="wf-canvas">
            <div className="wf-canvas-top-tools">
              <button
                type="button"
                className="wf-btn wf-btn-small"
                data-testid="wf.undo.button"
                disabled={readonly || !canUndo}
                title="撤销 (Ctrl/Cmd+Z)"
                onClick={performUndo}
              >
                撤销
              </button>
              <button
                type="button"
                className="wf-btn wf-btn-small"
                data-testid="wf.redo.button"
                disabled={readonly || !canRedo}
                title="重做 (Shift+Ctrl/Cmd+Z)"
                onClick={performRedo}
              >
                重做
              </button>
            </div>
            <NodeStatusContext.Provider value={statusContextValue}>
              <FreeLayoutEditor
                key={canvasKey}
                ref={ctxRef}
                nodeRegistries={appNodeRegistries}
                materials={{ renderDefaultNode: RenderDefaultNode }}
                nodeEngine={{ enable: true }}
                readonly={readonly}
                canAddLine={canAddLine}
                isErrorLine={freeLayoutIsErrorLine}
                isDisabledPort={freeLayoutIsDisabledPort}
                onContentChange={handleCanvasContentChange}
                initialData={toCanvasJSON(ir)}
              />
            </NodeStatusContext.Provider>
            <div className="wf-canvas-hud">
              <span className="wf-canvas-tip">拖拽平移 · 滚轮缩放</span>
              <button
                type="button"
                className="wf-canvas-fit-btn"
                data-testid="wf.canvas.fit-view"
                onClick={() => {
                  void ctxRef.current?.tools.fitView();
                }}
              >
                适应视图
              </button>
            </div>
          </div>

          <ApprovalTodoPanel todos={todos} onAction={handleResumeTodo} />

          <div className="wf-output-strip" data-testid="wf.output.panel">
            <div className="wf-panel-title">试运行输出</div>
            {runError ? (
              <div className="wf-run-error" role="alert" data-testid="wf.run.error">
                {runError}
              </div>
            ) : null}
            <pre className="wf-output-pre" data-testid="wf.run.output">
              {runOutput !== undefined ? JSON.stringify(runOutput, null, 2) : ''}
            </pre>
          </div>
        </div>

        <aside className="wf-inspector" data-testid="wf.inspector">
          <div className="wf-panel-title">节点配置</div>
          <label className="wf-field">
            <span>选择节点</span>
            <select
              aria-label="选择要配置的节点"
              data-testid="wf.inspector.node-select"
              value={selectedNode?.id ?? ''}
              onChange={(event) => {
                setSelectedNodeId(event.target.value);
                setHighlightedFieldPath(null);
                setHighlightedIssueKey(null);
              }}
            >
              {ir.nodes.map((node) => (
                <option key={node.id} value={node.id}>
                  {nodeTitleInIr(node)} ({node.id})
                </option>
              ))}
            </select>
          </label>
          <div className="wf-node-actions">
            <button
              type="button"
              className="wf-btn wf-btn-small"
              data-testid="wf.node.duplicate"
              disabled={readonly || !selectedNode}
              onClick={handleDuplicateNode}
            >
              复制节点
            </button>
            <button
              type="button"
              className="wf-btn wf-btn-small"
              data-testid="wf.node.delete"
              disabled={readonly || !canDeleteSelected}
              onClick={handleDeleteNode}
            >
              删除节点
            </button>
          </div>

          {selectedNode ? (
            <>
              {selectedNode.type === 'condition' ? (
                <ConditionEditor
                  node={selectedNode}
                  upstreamOptions={upstreamOptions}
                  highlightedFieldPath={highlightedFieldPath}
                  issues={inspectorIssues}
                  disabled={readonly}
                  onLocateIssue={handleLocateIssueFromField}
                  onChange={handleBranchesChange}
                />
              ) : selectedNode.type === 'approval' ? (
                <ApprovalEditor
                  node={selectedNode}
                  upstreamOptions={upstreamOptions}
                  highlightedFieldPath={highlightedFieldPath}
                  issues={inspectorIssues}
                  disabled={readonly}
                  roleOptions={roleOptionsFromCatalog(catalog)}
                  onLocateIssue={handleLocateIssueFromField}
                  onChange={handleApprovalConfigChange}
                />
              ) : selectedNode.type === 'parallel_fork' || selectedNode.type === 'parallel_join' ? (
                <ParallelInspector kind={selectedNode.type} />
              ) : selectedNode.type === 'start' ? (
                <StartInspector schema={ir.input_schema as JsonSchema} />
              ) : selectedNode.type === 'agent' ? (
                <AgentInspector
                  node={selectedNode}
                  catalog={catalog}
                  upstreamOptions={upstreamOptions}
                  highlightedFieldPath={highlightedFieldPath}
                  issues={inspectorIssues}
                  disabled={readonly}
                  onConfigChange={handleNodeConfigPatch}
                  onMappingChange={handleMappingChange}
                  onLocateIssue={handleLocateIssueFromField}
                />
              ) : selectedNode.type === 'tool' ? (
                <ToolInspector
                  node={selectedNode}
                  catalog={catalog}
                  upstreamOptions={upstreamOptions}
                  highlightedFieldPath={highlightedFieldPath}
                  issues={inspectorIssues}
                  disabled={readonly}
                  onConfigChange={handleNodeConfigPatch}
                  onMappingChange={handleMappingChange}
                  onLocateIssue={handleLocateIssueFromField}
                />
              ) : selectedNode.type === 'subgraph' ? (
                <SubgraphInspector
                  node={selectedNode}
                  modules={publishedModules}
                  targetVersions={subgraphTargetVersions}
                  currentWorkflowId={ir.workflow_id}
                  upstreamOptions={upstreamOptions}
                  highlightedFieldPath={highlightedFieldPath}
                  issues={inspectorIssues}
                  disabled={readonly}
                  onConfigChange={handleNodeConfigPatch}
                  onMappingChange={handleMappingChange}
                  onOutputSchemaChange={handleNodeOutputSchemaChange}
                  onLocateIssue={handleLocateIssueFromField}
                />
              ) : (
                <MappingInspector
                  node={selectedNode}
                  group={selectedNode.type === 'end' ? 'outputs' : 'values'}
                  upstreamOptions={upstreamOptions}
                  highlightedFieldPath={highlightedFieldPath}
                  issues={inspectorIssues}
                  disabled={readonly}
                  onMappingChange={handleMappingChange}
                  onLocateIssue={handleLocateIssueFromField}
                />
              )}
              {selectedNode.type === 'agent' ||
              selectedNode.type === 'tool' ||
              selectedNode.type === 'assign' ||
              selectedNode.type === 'end' ||
              selectedNode.type === 'condition' ? (
                <div className="wf-scope-tip" data-testid="wf.scope.tip">
                  变量选择器仅列支配上游（所有路径必经的上游）字段，并按目标字段类型过滤；互斥分支内字段不可直接引用。
                </div>
              ) : null}
              <div className="wf-subsection-title">节点运行详情</div>
              <div className="wf-detail-text">
                状态：{selectedNodeState?.status ?? '未运行'}
              </div>
              <pre className="wf-output-pre" data-testid="wf.selected-node.output">
                {selectedNodeState?.output !== undefined
                  ? JSON.stringify(selectedNodeState.output, null, 2)
                  : ''}
              </pre>
            </>
          ) : null}

          <div className="wf-subsection-title">流程检查结果</div>
          <div className="wf-validation-summary" data-testid="wf.validation.summary">
            {validationSummary}
          </div>
          <div className="wf-validation-list" data-testid="wf.validation.panel">
            {(validationIssues ?? []).map((issue, index) => {
              const active = highlightedIssueKey === String(index);
              return (
                <button
                  key={`${issue.code}-${index}`}
                  type="button"
                  className={`wf-validation-item${active ? ' wf-validation-item--active' : ''}`}
                  data-testid={`wf.validation.issue.${index}`}
                  data-node-id={issue.node_id ?? ''}
                  data-field-path={issue.field_path ?? ''}
                  data-highlighted={active ? 'true' : 'false'}
                  onClick={() => handleIssueLocate(issue)}
                >
                  <div className="wf-validation-msg">{issue.message_zh}</div>
                  {issue.field_path ? (
                    <div className="wf-validation-field">字段位置：{issue.field_path}</div>
                  ) : null}
                  {issue.suggestion_zh ? (
                    <div className="wf-validation-suggestion">{issue.suggestion_zh}</div>
                  ) : null}
                </button>
              );
            })}
          </div>
        </aside>
      </div>
  );
}
