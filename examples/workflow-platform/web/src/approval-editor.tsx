import { fieldPathMatches } from './condition-editor';
import type { IRNode, VariableOption } from './types/workflow-ir';

export const APPROVER_ROLE_OPTIONS: Array<{ value: string; label: string }> = [
  { value: 'finance_lead', label: '财务主管 (finance_lead)' },
  { value: 'dept_manager', label: '部门经理 (dept_manager)' },
  { value: 'general_manager', label: '总经理 (general_manager)' },
];

/** Checkbox key for one upstream option: bare field name matching backend `payload_fields`. */
export function approvalPayloadFieldKey(option: VariableOption): string {
  return option.field;
}

/** Deduplicate upstream fields by field name (last = nearest dominator upstream provider). */
function uniqueFieldOptions(upstreamOptions: VariableOption[]): VariableOption[] {
  const byField = new Map<string, VariableOption>();
  for (const option of upstreamOptions) {
    byField.set(option.field, option);
  }
  return Array.from(byField.values());
}

export interface ApprovalEditorProps {
  node: IRNode;
  upstreamOptions: VariableOption[];
  highlightedFieldPath?: string | null;
  onChange: (configKey: string, value: unknown) => void;
}

function asStringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];
}

/** 右侧人工审批编辑器：标题、审批角色、仅支配上游的展示字段勾选。 */
export function ApprovalEditor({ node, upstreamOptions, highlightedFieldPath, onChange }: ApprovalEditorProps) {
  const title = typeof node.config.title === 'string' ? node.config.title : '';
  const role = typeof node.config.approver_role === 'string' ? node.config.approver_role : '';
  const selectedFields = asStringList(node.config.payload_fields);
  const roles = APPROVER_ROLE_OPTIONS.some((o) => o.value === role)
    ? APPROVER_ROLE_OPTIONS
    : [{ value: role, label: `${role} (未注册角色)` }, ...APPROVER_ROLE_OPTIONS].filter((o) => o.value);

  const toggleField = (key: string, checked: boolean) => {
    const next = checked
      ? Array.from(new Set([...selectedFields, key]))
      : selectedFields.filter((item) => item !== key);
    onChange('payload_fields', next);
  };

  return (
    <div className="wf-approval-editor" data-testid={`wf.approval.editor.${node.id}`}>
      <div className="wf-subsection-title">人工审批配置</div>
      <label className={`wf-field${fieldPathMatches(highlightedFieldPath, 'config.title') ? ' wf-field-highlight' : ''}`}>
        <span>审批标题</span>
        <input
          aria-label="审批标题"
          data-testid={`wf.approval.title.${node.id}`}
          value={title}
          onChange={(event) => onChange('title', event.target.value)}
        />
      </label>
      <label
        className={`wf-field${fieldPathMatches(highlightedFieldPath, 'config.approver_role') ? ' wf-field-highlight' : ''}`}
      >
        <span>审批角色</span>
        <select
          aria-label="审批角色"
          data-testid={`wf.approval.role.${node.id}`}
          value={role}
          onChange={(event) => onChange('approver_role', event.target.value)}
        >
          {roles.map((option) => (
            <option key={option.value} value={option.value}>
              {option.label}
            </option>
          ))}
        </select>
      </label>

      <div
        className={`wf-approval-fields${fieldPathMatches(highlightedFieldPath, 'config.payload_fields') ? ' wf-field-highlight' : ''}`}
        data-testid={`wf.approval.fields.${node.id}`}
        data-field-path="config.payload_fields"
        data-highlighted={fieldPathMatches(highlightedFieldPath, 'config.payload_fields') ? 'true' : 'false'}
      >
        <div className="wf-subsection-title">展示给审批人的字段 (仅支配上游)</div>
        {upstreamOptions.length === 0 ? <div className="wf-scope-tip">暂无可选的支配上游变量</div> : null}
        {uniqueFieldOptions(upstreamOptions).map((option) => {
          const key = approvalPayloadFieldKey(option);
          return (
            <label key={`${option.node_id}.${option.field}`} className="wf-approval-field-option">
              <input
                type="checkbox"
                aria-label={`展示字段 ${option.label}`}
                data-testid={`wf.approval.field.${node.id}.${key}`}
                checked={selectedFields.includes(key)}
                onChange={(event) => toggleField(key, event.target.checked)}
              />
              <span>{option.label}</span>
            </label>
          );
        })}
      </div>
      <div className="wf-scope-tip">
        通过 (approve) 与驳回 (reject) 两个端口各连一条下游分支；驳回后由申请人重新发起新 run，禁止驳回线连回上游。
      </div>
    </div>
  );
}
