/** 右侧节点中文配置表单：AI 助手模板选择/补充要求/限额、业务工具 JSON Schema 入参、汇总/结束/开始节点。 */

import { AgentPinInspector } from './agent-pin-inspector';
import { BindingEditor } from './binding-editor';
import { InlineIssues } from './inline-issues';
import type { FieldSpec, JsonSchema, RegistryCatalog } from './registry-catalog';
import { fieldsFromSchema, findAgentTemplate, findToolDefinition } from './registry-catalog';
import type { IFlowValue, IRNode, ValidationIssue, VariableOption } from './types/workflow-ir';
import { issuesForField } from './validation-helpers';
import { getNodeBindings } from './workflow-adapter/adapter';

export interface NodeInspectorProps {
  node: IRNode;
  catalog: RegistryCatalog;
  upstreamOptions: VariableOption[];
  highlightedFieldPath?: string | null;
  issues?: ValidationIssue[] | null;
  disabled?: boolean;
  onConfigChange: (patch: Record<string, unknown>) => void;
  onRemoveConfigKey?: (key: string) => void;
  onMappingChange: (key: string, value: IFlowValue) => void;
  onLocateIssue?: (issue: ValidationIssue) => void;
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : {};
}

function numberOrRaw(raw: string): number | string | undefined {
  const trimmed = raw.trim();
  if (trimmed === '') {
    return undefined;
  }
  const parsed = Number(trimmed);
  return Number.isFinite(parsed) ? parsed : raw;
}

function numberValueText(value: unknown): string {
  return typeof value === 'number' || typeof value === 'string' ? String(value) : '';
}

/** AI 助手节点：下拉选预注册模板 + 补充要求 + 调用限额 + 按模板 input_schema 渲染输入映射。 */
export function AgentInspector({
  node,
  catalog,
  upstreamOptions,
  highlightedFieldPath,
  issues,
  disabled = false,
  onConfigChange,
  onMappingChange,
  onLocateIssue,
}: NodeInspectorProps) {
  const agentRef = typeof node.config.agent_ref === 'string' ? node.config.agent_ref : '';
  const template = findAgentTemplate(catalog, agentRef);
  const agentSource = node.config.agent_source === 'agent_pin' ? 'agent_pin' : 'template';
  const limits = asRecord(node.config.limits);
  const instructions = typeof node.config.instructions === 'string' ? node.config.instructions : '';
  const bindings = getNodeBindings(node);
  const pinKeys = Array.from(new Set(['text', ...Object.keys(bindings)]));
  const fields: FieldSpec[] =
    agentSource === 'template'
      ? fieldsFromSchema(template?.input_schema as JsonSchema | undefined, Object.keys(bindings))
      : fieldsFromSchema(undefined, pinKeys);
  const templateIssues = issuesForField(issues, node.id, 'config.agent_ref');
  const instructionIssues = issuesForField(issues, node.id, 'config.instructions');
  const limitIssues = issuesForField(issues, node.id, 'config.limits');
  const timeoutIssues = issuesForField(issues, node.id, 'config.timeout_seconds');
  const hasTemplateOption = catalog.agents.some((item) => item.agent_ref === agentRef);

  const updateLimit = (key: 'model_call_run_limit' | 'tool_call_run_limit', raw: string) => {
    const next: Record<string, unknown> = { ...limits };
    const parsed = numberOrRaw(raw);
    if (parsed === undefined) {
      delete next[key];
    } else {
      next[key] = parsed;
    }
    onConfigChange({ limits: next });
  };

  return (
    <div className="wf-node-form" data-testid={`wf.agent.editor.${node.id}`}>
      <div className="wf-subsection-title">AI 助手配置</div>
      <label className="wf-field">
        <span>助手来源</span>
        <select
          aria-label="助手来源"
          data-testid={`wf.agent.source.${node.id}`}
          value={agentSource}
          disabled={disabled}
          onChange={(event) => {
            if (event.target.value === 'agent_pin') {
              onConfigChange({ agent_source: 'agent_pin', agent_ref: '' });
            } else {
              onConfigChange({
                agent_source: 'template',
                agent_ref: agentRef || catalog.agents[0]?.agent_ref || '',
              });
            }
          }}
        >
          <option value="template">内置助手模板</option>
          <option value="agent_pin">已发布智能体（版本 pin）</option>
        </select>
      </label>
      {agentSource === 'template' ? (
        <>
          <label className={`wf-field${templateIssues.length > 0 ? ' wf-field-invalid' : ''}`}>
            <span>AI 助手模板（预注册）</span>
            <select
              aria-label="AI 助手模板"
              data-testid={`wf.agent.template.${node.id}`}
              value={agentRef}
              disabled={disabled}
              onChange={(event) => onConfigChange({ agent_ref: event.target.value })}
            >
              {!agentRef ? <option value="">请选择预注册模板</option> : null}
              {agentRef && !hasTemplateOption ? <option value={agentRef}>{agentRef}（未注册模板）</option> : null}
              {catalog.agents.map((item) => (
                <option key={item.agent_ref} value={item.agent_ref}>
                  {item.title} ({item.agent_ref})
                </option>
              ))}
            </select>
          </label>
          <InlineIssues issues={templateIssues} testIdPrefix={`wf.agent.template-error.${node.id}`} onLocateIssue={onLocateIssue} />
          {template ? (
            <div className="wf-scope-tip" data-testid={`wf.agent.template-meta.${node.id}`}>
              模板：{template.title} · 默认超时 {template.timeout_seconds ?? 120} 秒
            </div>
          ) : null}
        </>
      ) : (
        <AgentPinInspector
          node={node}
          disabled={disabled}
          onConfigChange={onConfigChange}
          issues={issues}
          onLocateIssue={onLocateIssue}
        />
      )}
      <label className={`wf-field${instructionIssues.length > 0 ? ' wf-field-invalid' : ''}`}>
        <span>补充要求（可选）</span>
        <textarea
          aria-label="补充要求"
          data-testid={`wf.agent.instructions.${node.id}`}
          rows={2}
          placeholder="填写对该模板的补充要求，例如输出口径或注意事项"
          value={instructions}
          disabled={disabled}
          onChange={(event) => onConfigChange({ instructions: event.target.value })}
        />
      </label>
      <InlineIssues issues={instructionIssues} testIdPrefix={`wf.agent.instructions-error.${node.id}`} onLocateIssue={onLocateIssue} />
      <div className="wf-subsection-title">
        {agentSource === 'agent_pin' ? '调用限额（使用已锁定智能体版本的护栏限额）' : '调用限额'}
      </div>
      {agentSource === 'agent_pin' ? (
        <div className="wf-scope-tip">节点级限额对版本 pin 不生效，运行按已冻结版本护栏限额执行</div>
      ) : null}
      <div className={`wf-limit-grid${limitIssues.length > 0 ? ' wf-field-invalid' : ''}`}>
        <label className="wf-field">
          <span>模型调用次数上限</span>
          <input
            aria-label="模型调用次数上限"
            data-testid={`wf.agent.model-limit.${node.id}`}
            type="number"
            min={1}
            value={numberValueText(limits.model_call_run_limit)}
            disabled={disabled || agentSource === 'agent_pin'}
            onChange={(event) => updateLimit('model_call_run_limit', event.target.value)}
          />
        </label>
        <label className="wf-field">
          <span>工具调用次数上限</span>
          <input
            aria-label="工具调用次数上限"
            data-testid={`wf.agent.tool-limit.${node.id}`}
            type="number"
            min={1}
            value={numberValueText(limits.tool_call_run_limit)}
            disabled={disabled || agentSource === 'agent_pin'}
            onChange={(event) => updateLimit('tool_call_run_limit', event.target.value)}
          />
        </label>
      </div>
      <InlineIssues issues={limitIssues} testIdPrefix={`wf.agent.limits-error.${node.id}`} onLocateIssue={onLocateIssue} />
      <label className={`wf-field${timeoutIssues.length > 0 ? ' wf-field-invalid' : ''}`}>
        <span>节点超时（秒）</span>
        <input
          aria-label="节点超时"
          data-testid={`wf.agent.timeout.${node.id}`}
          type="number"
          min={1}
          value={numberValueText(node.config.timeout_seconds)}
          disabled={disabled}
          onChange={(event) => {
            const parsed = numberOrRaw(event.target.value);
            if (parsed === undefined) {
              onConfigChange({ timeout_seconds: undefined });
            } else {
              onConfigChange({ timeout_seconds: parsed });
            }
          }}
        />
      </label>
      <InlineIssues issues={timeoutIssues} testIdPrefix={`wf.agent.timeout-error.${node.id}`} onLocateIssue={onLocateIssue} />
      <div className="wf-subsection-title">{agentSource === 'template' ? '输入数据映射（按模板 Schema）' : '输入数据映射'}</div>
      <BindingEditor
        nodeId={node.id}
        group="inputs"
        fields={fields}
        bindings={bindings}
        upstreamOptions={upstreamOptions}
        disabled={disabled}
        highlightedFieldPath={highlightedFieldPath}
        issues={issues}
        onMappingChange={onMappingChange}
        onLocateIssue={onLocateIssue}
      />
    </div>
  );
}

/** 业务工具节点：下拉选白名单工具 + 按工具 JSON Schema 渲染入参表单。 */
export function ToolInspector({
  node,
  catalog,
  upstreamOptions,
  highlightedFieldPath,
  issues,
  disabled = false,
  onConfigChange,
  onMappingChange,
  onLocateIssue,
}: NodeInspectorProps) {
  const toolId = typeof node.config.tool_id === 'string' ? node.config.tool_id : '';
  const tool = findToolDefinition(catalog, toolId);
  const bindings = getNodeBindings(node);
  const fields: FieldSpec[] = fieldsFromSchema(tool?.input_schema as JsonSchema | undefined, Object.keys(bindings));
  const toolIssues = issuesForField(issues, node.id, 'config.tool_id');
  const versionIssues = issuesForField(issues, node.id, 'config.tool_version');
  const timeoutIssues = issuesForField(issues, node.id, 'config.timeout_seconds');
  const hasToolOption = catalog.tools.some((item) => item.tool_id === toolId);

  return (
    <div className="wf-node-form" data-testid={`wf.tool.editor.${node.id}`}>
      <div className="wf-subsection-title">业务工具配置</div>
      <label className={`wf-field${toolIssues.length > 0 ? ' wf-field-invalid' : ''}`}>
        <span>业务工具（白名单注册）</span>
        <select
          aria-label="业务工具"
          data-testid={`wf.tool.select.${node.id}`}
          value={toolId}
          disabled={disabled}
          onChange={(event) => {
            const nextTool = findToolDefinition(catalog, event.target.value);
            onConfigChange({
              tool_id: event.target.value,
              ...(nextTool ? { tool_version: nextTool.version } : {}),
            });
          }}
        >
          {!toolId ? <option value="">请选择已注册工具</option> : null}
          {toolId && !hasToolOption ? <option value={toolId}>{toolId}（未注册工具）</option> : null}
          {catalog.tools.map((item) => (
            <option key={item.tool_id} value={item.tool_id}>
              {item.title} ({item.tool_id})
            </option>
          ))}
        </select>
      </label>
      <InlineIssues issues={toolIssues} testIdPrefix={`wf.tool.select-error.${node.id}`} onLocateIssue={onLocateIssue} />
      {tool ? (
        <div className="wf-scope-tip" data-testid={`wf.tool.meta.${node.id}`}>
          版本 {tool.version} · {tool.side_effect === 'write' ? '写入操作（需审批或幂等）' : '只读操作'} · 默认超时 {tool.timeout_seconds ?? 30} 秒
        </div>
      ) : null}
      <InlineIssues issues={versionIssues} testIdPrefix={`wf.tool.version-error.${node.id}`} onLocateIssue={onLocateIssue} />
      <label className={`wf-field${timeoutIssues.length > 0 ? ' wf-field-invalid' : ''}`}>
        <span>节点超时（秒）</span>
        <input
          aria-label="节点超时"
          data-testid={`wf.tool.timeout.${node.id}`}
          type="number"
          min={1}
          value={numberValueText(node.config.timeout_seconds)}
          disabled={disabled}
          onChange={(event) => {
            const parsed = numberOrRaw(event.target.value);
            onConfigChange({ timeout_seconds: parsed === undefined ? undefined : parsed });
          }}
        />
      </label>
      <InlineIssues issues={timeoutIssues} testIdPrefix={`wf.tool.timeout-error.${node.id}`} onLocateIssue={onLocateIssue} />
      <div className="wf-subsection-title">入参表单（按工具 JSON Schema）</div>
      <BindingEditor
        nodeId={node.id}
        group="inputs"
        fields={fields}
        bindings={bindings}
        upstreamOptions={upstreamOptions}
        disabled={disabled}
        highlightedFieldPath={highlightedFieldPath}
        issues={issues}
        onMappingChange={onMappingChange}
        onLocateIssue={onLocateIssue}
      />
    </div>
  );
}

/** 结果汇总 / 结束节点：按现有绑定字段渲染中文表单，支持新增字段。 */
export function MappingInspector({
  node,
  group,
  upstreamOptions,
  highlightedFieldPath,
  issues,
  disabled = false,
  onMappingChange,
  onLocateIssue,
}: Omit<NodeInspectorProps, 'catalog' | 'onConfigChange' | 'onRemoveConfigKey'> & { group: 'values' | 'outputs' }) {
  const bindings = getNodeBindings(node);
  const fields: FieldSpec[] = fieldsFromSchema(undefined, Object.keys(bindings));
  return (
    <div className="wf-node-form" data-testid={`wf.mapping.editor.${node.id}`}>
      <div className="wf-subsection-title">{group === 'values' ? '结果汇总字段' : '最终输出字段'}</div>
      <BindingEditor
        nodeId={node.id}
        group={group}
        fields={fields}
        bindings={bindings}
        upstreamOptions={upstreamOptions}
        disabled={disabled}
        highlightedFieldPath={highlightedFieldPath}
        issues={issues}
        onMappingChange={onMappingChange}
        onLocateIssue={onLocateIssue}
        allowAddField
      />
    </div>
  );
}

export interface StartInspectorProps {
  schema: JsonSchema;
}

/** 开始节点：展示流程入口参数（来自 input_schema 的中文字段说明）。 */
export function StartInspector({ schema }: StartInspectorProps) {
  const fields = fieldsFromSchema(schema);
  return (
    <div className="wf-node-form" data-testid="wf.start.fields">
      <div className="wf-subsection-title">开始节点（参数来自流程入口表单）</div>
      {fields.length === 0 ? <div className="wf-scope-tip">当前流程未声明入口参数</div> : null}
      {fields.map((field) => (
        <div key={field.key} className="wf-start-field-row" data-testid={`wf.start.field.${field.key}`}>
          <span>
            {field.label}
            {field.required ? <span className="wf-required">*</span> : null}
          </span>
          <span className="wf-type-tag">{field.type ?? 'any'}</span>
        </div>
      ))}
    </div>
  );
}

/** 并行节点：中文提示（并行开始/并行汇合）。 */
export function ParallelInspector({ kind }: { kind: 'parallel_fork' | 'parallel_join' }) {
  return (
    <div className="wf-parallel-hint" data-testid="wf.parallel.hint">
      {kind === 'parallel_fork'
        ? '并行开始：从 branch_1、branch_2 分支端口连出至少 2 条分支，每条分支最终汇入同一个并行汇合节点。'
        : '并行汇合：接收同一并行开始的全部支路入边，待所有分支完成后执行一次，下游可引用各分支产出。'}
    </div>
  );
}
