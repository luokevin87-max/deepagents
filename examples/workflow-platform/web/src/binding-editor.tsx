/** 输入/赋值/输出映射表单：变量选择器类型+支配作用域过滤、内联错误标红与双向定位。 */

import { useState } from 'react';
import { fieldPathMatches } from './condition-editor';
import type { FieldSpec } from './registry-catalog';
import type { IFlowValue, ValidationIssue, VariableOption } from './types/workflow-ir';
import { parseConstantInput } from './workflow-adapter/adapter';
import {
  expressionIssue,
  filterOptionsByType,
  issuesForField,
  parseTypeList,
} from './validation-helpers';

export const MAPPING_LABELS: Record<string, string> = {
  invoice_no: '发票号码',
  amount: '发票金额',
  seller: '销售方名称',
  verified: '查验结果',
  risk_level: '风险等级',
  summary: '汇总说明',
  branch: '命中分支',
};

const VALID_VALUE_TYPES = ['ref', 'constant', 'template'];

export interface BindingEditorProps {
  nodeId: string;
  group: string;
  fields: FieldSpec[];
  bindings: Record<string, IFlowValue>;
  upstreamOptions: VariableOption[];
  disabled?: boolean;
  highlightedFieldPath?: string | null;
  issues?: ValidationIssue[] | null;
  onMappingChange: (key: string, value: IFlowValue) => void;
  onLocateIssue?: (issue: ValidationIssue) => void;
  labels?: Record<string, string>;
  allowAddField?: boolean;
}

function refTextOf(value: IFlowValue): string {
  return Array.isArray(value.content) ? JSON.stringify(value.content) : '';
}

function constantTextOf(value: IFlowValue): string {
  if (value.content === undefined || value.content === null) {
    return '';
  }
  return typeof value.content === 'object' ? JSON.stringify(value.content) : String(value.content);
}

function refMatches(option: VariableOption, refText: string): boolean {
  return JSON.stringify([option.node_id, option.field]) === refText;
}

/** 绑定行列表：每一行是一个中文输入映射表单（含类型过滤、内联错误与定位）。 */
export function BindingEditor({
  nodeId,
  group,
  fields,
  bindings,
  upstreamOptions,
  disabled = false,
  highlightedFieldPath,
  issues,
  onMappingChange,
  onLocateIssue,
  labels,
  allowAddField = false,
}: BindingEditorProps) {
  const [newFieldKey, setNewFieldKey] = useState('');
  const labelMap = { ...MAPPING_LABELS, ...(labels ?? {}) };

  const addField = () => {
    const key = newFieldKey.trim();
    if (!key || bindings[key] !== undefined) {
      return;
    }
    onMappingChange(key, { type: 'constant', content: '' });
    setNewFieldKey('');
  };

  return (
    <div className="wf-binding-editor" data-testid={`wf.binding.editor.${nodeId}.${group}`}>
      {fields.length === 0 ? (
        <div className="wf-scope-tip" data-testid={`wf.binding.empty.${nodeId}.${group}`}>
          暂无输入字段：请选择预注册模板或添加字段
        </div>
      ) : null}
      {fields.map((field) => {
        const key = field.key;
        const flowValue: IFlowValue = bindings[key] ?? { type: 'constant', content: '' };
        const fieldPath = `${group}.${key}`;
        const expectedTypes = parseTypeList(field.type);
        const compatibleOptions = filterOptionsByType(upstreamOptions, expectedTypes);
        const filteredCount = upstreamOptions.length - compatibleOptions.length;
        const refText = refTextOf(flowValue);
        const currentRefInUpstream = !!refText && upstreamOptions.some((o) => refMatches(o, refText));
        const currentRefInCompatible = !!refText && compatibleOptions.some((o) => refMatches(o, refText));
        const rowIssues = issuesForField(issues, nodeId, fieldPath);
        const extraIssues =
          flowValue.type === 'expression' && !rowIssues.some((item) => item.code === 'expression_forbidden')
            ? [expressionIssue(nodeId, `config.${fieldPath}`)]
            : [];
        const allIssues = [...rowIssues, ...extraIssues];
        const highlighted =
          fieldPathMatches(highlightedFieldPath, fieldPath) ||
          fieldPathMatches(highlightedFieldPath, `config.${fieldPath}`);
        const typeLabel = field.type && field.type !== 'any' ? field.type : undefined;
        const label = field.label || labelMap[key] || key;

        return (
          <div
            className={`wf-mapping-row${highlighted ? ' wf-field-highlight' : ''}${allIssues.length > 0 ? ' wf-field-invalid' : ''}`}
            key={key}
            data-testid={`wf.mapping.row.${nodeId}.${key}`}
            data-field-path={fieldPath}
            data-highlighted={highlighted ? 'true' : 'false'}
            data-has-error={allIssues.length > 0 ? 'true' : 'false'}
          >
            <div className="wf-mapping-label">
              <span>
                {label}
                {field.required ? <span className="wf-required">*</span> : null}
              </span>
              {typeLabel ? <span className="wf-type-tag">{typeLabel}</span> : null}
            </div>
            {field.description ? <div className="wf-field-description">{field.description}</div> : null}
            <select
              aria-label={`${key}绑定方式`}
              data-testid={`wf.mapping.mode.${nodeId}.${key}`}
              value={flowValue.type}
              disabled={disabled}
              onChange={(event) => {
                if (disabled) {
                  return;
                }
                const mode = event.target.value;
                if (mode === 'ref') {
                  const first = compatibleOptions[0] ?? upstreamOptions[0];
                  onMappingChange(
                    key,
                    first
                      ? { type: 'ref', content: [first.node_id, first.field] }
                      : { type: 'ref', content: [] },
                  );
                } else if (mode === 'constant') {
                  onMappingChange(key, { type: 'constant', content: '' });
                } else if (mode === 'template') {
                  onMappingChange(key, { type: 'template', content: '' });
                }
              }}
            >
              {!VALID_VALUE_TYPES.includes(flowValue.type) ? (
                <option value={flowValue.type}>非法类型：{flowValue.type}（请修改）</option>
              ) : null}
              <option value="ref">引用上游变量</option>
              <option value="constant">常量</option>
              <option value="template">文本模板</option>
            </select>
            {flowValue.type === 'ref' ? (
              <select
                aria-label={`${key}引用变量`}
                data-testid={`wf.mapping.value.${nodeId}.${key}`}
                value={refText}
                disabled={disabled}
                onChange={(event) => {
                  if (disabled || !event.target.value) {
                    return;
                  }
                  onMappingChange(key, {
                    type: 'ref',
                    content: JSON.parse(event.target.value) as string[],
                  });
                }}
              >
                {!compatibleOptions.length ? <option value="">暂无可选支配上游变量</option> : null}
                {refText && !currentRefInCompatible ? (
                  <option value={refText}>
                    {refText}
                    {currentRefInUpstream ? '（类型不匹配）' : '（非支配上游）'}
                  </option>
                ) : null}
                {compatibleOptions.map((option) => (
                  <option
                    key={`${option.node_id}.${option.field}`}
                    value={JSON.stringify([option.node_id, option.field])}
                  >
                    {option.label}
                  </option>
                ))}
              </select>
            ) : flowValue.type === 'constant' ? (
              <input
                aria-label={`${key}常量值`}
                data-testid={`wf.mapping.value.${nodeId}.${key}`}
                value={constantTextOf(flowValue)}
                disabled={disabled}
                onChange={(event) =>
                  onMappingChange(key, {
                    type: 'constant',
                    content: parseConstantInput(event.target.value),
                  })
                }
              />
            ) : flowValue.type === 'template' ? (
              <input
                aria-label={`${key}模板文本`}
                data-testid={`wf.mapping.value.${nodeId}.${key}`}
                value={String(flowValue.content ?? '')}
                disabled={disabled}
                onChange={(event) =>
                  onMappingChange(key, { type: 'template', content: event.target.value })
                }
              />
            ) : null}
            {filteredCount > 0 ? (
              <div className="wf-type-hint" data-testid={`wf.mapping.type-hint.${nodeId}.${key}`}>
                已按类型过滤 {filteredCount} 个不匹配的上游变量
              </div>
            ) : null}
            {allIssues.map((issue, index) => (
              <button
                key={`${issue.code}-${index}`}
                type="button"
                className="wf-inline-error"
                data-testid={`wf.mapping.error.${nodeId}.${key}`}
                data-field-path={issue.field_path ?? ''}
                onClick={() => onLocateIssue?.(issue)}
              >
                {issue.message_zh}
              </button>
            ))}
          </div>
        );
      })}
      {allowAddField ? (
        <div className="wf-add-field-row">
          <input
            aria-label="新增字段名"
            data-testid={`wf.binding.new-field.${nodeId}.${group}`}
            placeholder="新增字段名（如 result）"
            value={newFieldKey}
            disabled={disabled}
            onChange={(event) => setNewFieldKey(event.target.value)}
          />
          <button
            type="button"
            className="wf-btn wf-btn-small"
            data-testid={`wf.binding.add-field.${nodeId}.${group}`}
            disabled={disabled || !newFieldKey.trim()}
            onClick={addField}
          >
            添加字段
          </button>
        </div>
      ) : null}
    </div>
  );
}
