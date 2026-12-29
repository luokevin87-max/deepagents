/** 子流程节点右侧配置面板：选择已发布子流程、固定 pin 版本与 input_mapping 映射。 */

import { BindingEditor } from './binding-editor';
import { InlineIssues } from './inline-issues';
import { subgraphInputMappingDefaults } from './node-library';
import type { FieldSpec, JsonSchema } from './registry-catalog';
import { fieldsFromSchema } from './registry-catalog';
import type { IFlowValue, IRNode, ModuleItem, ValidationIssue, VariableOption, WorkflowVersion } from './types/workflow-ir';
import { fieldPathsOverlap, issuesForField } from './validation-helpers';
import { getNodeBindings } from './workflow-adapter/adapter';

export interface SubgraphInspectorProps {
  node: IRNode;
  modules: ModuleItem[];
  targetVersions: WorkflowVersion[];
  currentWorkflowId?: string;
  upstreamOptions: VariableOption[];
  highlightedFieldPath?: string | null;
  issues?: ValidationIssue[] | null;
  disabled?: boolean;
  onConfigChange: (patch: Record<string, unknown>) => void;
  onMappingChange: (key: string, value: IFlowValue) => void;
  onOutputSchemaChange?: (schema: Record<string, unknown> | undefined) => void;
  onLocateIssue?: (issue: ValidationIssue) => void;
}

export function SubgraphInspector({
  node,
  modules,
  targetVersions,
  currentWorkflowId,
  upstreamOptions,
  highlightedFieldPath,
  issues,
  disabled = false,
  onConfigChange,
  onMappingChange,
  onOutputSchemaChange,
  onLocateIssue,
}: SubgraphInspectorProps) {
  const targetId = typeof node.config.target_workflow_id === 'string' ? node.config.target_workflow_id : '';
  const rawPin = node.config.target_version;
  const pin = typeof rawPin === 'number' ? rawPin : undefined;
  const pinText = pin !== undefined && Number.isFinite(pin) ? String(pin) : '';
  const module = modules.find((item) => item.workflow_id === targetId);
  const activeVersions = targetVersions
    .filter((item) => !item.deprecated)
    .slice()
    .sort((a, b) => Number(b.version) - Number(a.version));
  const latest = activeVersions.length > 0 ? Math.max(...activeVersions.map((item) => Number(item.version))) : (module?.version ?? null);
  const pinnedItem = targetVersions.find((item) => Number(item.version) === pin);
  const targetInputSchema =
    (pinnedItem?.ir_snapshot?.input_schema as Record<string, unknown> | undefined) ?? module?.input_schema;
  const bindings = getNodeBindings(node);
  const fields: FieldSpec[] = fieldsFromSchema(targetInputSchema as JsonSchema | undefined, Object.keys(bindings));

  const targetIssues = issuesForField(issues, node.id, 'config.target_workflow_id');
  const pinIssues = issuesForField(issues, node.id, 'config.target_version');
  const mappingIssues = issuesForField(issues, node.id, 'config.input_mapping');
  const hasTargetIssue = targetIssues.length > 0 || fieldPathsOverlap(highlightedFieldPath, 'config.target_workflow_id');
  const hasPinIssue = pinIssues.length > 0 || fieldPathsOverlap(highlightedFieldPath, 'config.target_version');

  const handleTargetChange = (nextTargetId: string) => {
    const nextModule = modules.find((item) => item.workflow_id === nextTargetId);
    const defaultPin = nextModule && Number.isInteger(nextModule.version) && nextModule.version >= 1 ? nextModule.version : 1;
    const nextMapping = nextModule ? subgraphInputMappingDefaults(nextModule.input_schema, upstreamOptions) : {};
    onConfigChange({
      target_workflow_id: nextTargetId,
      ...(nextModule ? { target_version: defaultPin, input_mapping: nextMapping } : {}),
    });
    onOutputSchemaChange?.(undefined);
  };

  const hasVersionOption = pin !== undefined && activeVersions.some((item) => Number(item.version) === pin);

  return (
    <div className="wf-node-form" data-testid={`wf.subgraph.editor.${node.id}`}>
      <div className="wf-subsection-title">子流程配置（固定版本引用）</div>
      <label className={`wf-field${hasTargetIssue ? ' wf-field-invalid' : ''}`}>
        <span>目标子流程</span>
        <select
          aria-label="目标子流程"
          data-testid={`wf.subgraph.target.${node.id}`}
          value={targetId}
          disabled={disabled}
          onChange={(event) => handleTargetChange(event.target.value)}
        >
          <option value="">请选择已发布子流程</option>
          {targetId && !module ? <option value={targetId}>{targetId}（当前目标）</option> : null}
          {modules.map((item) => (
            <option
              key={item.workflow_id}
              value={item.workflow_id}
              disabled={item.workflow_id === currentWorkflowId}
            >
              {item.title} ({item.workflow_id}) · 最新 {item.version_label || `v${item.version}`}
            </option>
          ))}
        </select>
      </label>
      <InlineIssues issues={targetIssues} testIdPrefix={`wf.subgraph.target-error.${node.id}`} onLocateIssue={onLocateIssue} />

      <label className={`wf-field${hasPinIssue ? ' wf-field-invalid' : ''}`}>
        <span>固定版本号 (pin)</span>
        <select
          aria-label="固定版本号"
          data-testid={`wf.subgraph.version.${node.id}`}
          value={pinText}
          disabled={disabled}
          onChange={(event) => {
            const parsed = Number(event.target.value);
            const validPin = Number.isInteger(parsed) && parsed >= 1 ? parsed : undefined;
            onConfigChange({ target_version: validPin });
            const chosen = validPin !== undefined ? targetVersions.find((item) => Number(item.version) === validPin) : undefined;
            if (chosen) {
              onOutputSchemaChange?.(chosen.ir_snapshot?.output_schema);
            }
          }}
        >
          <option value="">请选择固定版本（不支持 latest）</option>
          {pin !== undefined && !hasVersionOption && targetId ? (
            <option value={pin}>v{pin}{pinnedItem?.deprecated ? '（已废弃）' : '（当前 pin）'}</option>
          ) : null}
          {activeVersions.map((item) => (
            <option key={item.version} value={item.version}>
              v{item.version}（版本号 {item.version}）
            </option>
          ))}
        </select>
      </label>
      <InlineIssues issues={pinIssues} testIdPrefix={`wf.subgraph.pin-error.${node.id}`} onLocateIssue={onLocateIssue} />
      {pin !== undefined ? (
        <div className="wf-scope-tip" data-testid={`wf.subgraph.pin-tip.${node.id}`}>
          已固定版本 v{pin}
          {latest !== null ? ` · 最新版是 v${latest}（本节点固定 v${pin}）` : ''}
        </div>
      ) : null}

      <div className="wf-subsection-title">输入参数映射（按目标 input_schema）</div>
      {mappingIssues.length > 0 ? (
        <InlineIssues issues={mappingIssues} testIdPrefix={`wf.subgraph.mapping-error.${node.id}`} onLocateIssue={onLocateIssue} />
      ) : null}
      <BindingEditor
        nodeId={node.id}
        group="input_mapping"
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
