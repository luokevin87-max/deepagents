import { OUTPUT_PORT_LABELS } from './nodes';
import type { ConditionBranch, ConditionRule, IFlowValue, IRNode, VariableOption } from './types/workflow-ir';
import { getConditionBranches, parseConstantInput } from './workflow-adapter/adapter';

export const CONDITION_OP_OPTIONS: Array<{ value: string; label: string }> = [
  { value: 'gte', label: '大于等于 (gte)' },
  { value: 'gt', label: '大于 (gt)' },
  { value: 'lte', label: '小于等于 (lte)' },
  { value: 'lt', label: '小于 (lt)' },
  { value: 'eq', label: '等于 (eq)' },
  { value: 'neq', label: '不等于 (neq)' },
  { value: 'in', label: '在列表/文本中 (in)' },
  { value: 'contains', label: '包含 (contains)' },
  { value: 'is_empty', label: '为空 (is_empty)' },
  { value: 'not_empty', label: '非空 (not_empty)' },
];

const UNARY_OPS = new Set(['is_empty', 'not_empty']);
const BASE_BRANCH_HANDLES = ['high', 'low'];

function isUnary(op: string): boolean {
  return UNARY_OPS.has(op);
}

export function fieldPathMatches(highlighted: string | null | undefined, path: string): boolean {
  if (!highlighted) {
    return false;
  }
  return highlighted === path || highlighted.startsWith(`${path}.`) || path.startsWith(`${highlighted}.`);
}

function defaultLeft(upstreamOptions: VariableOption[]): IFlowValue {
  const preferred = upstreamOptions.find((o) => o.field === 'amount') ?? upstreamOptions[0];
  return preferred
    ? { type: 'ref', content: [preferred.node_id, preferred.field] }
    : { type: 'constant', content: 0 };
}

function refSelectValue(value: IFlowValue | undefined): string {
  if (value?.type === 'ref' && Array.isArray(value.content)) {
    return JSON.stringify(value.content);
  }
  return '';
}

function constantDisplay(value: IFlowValue | undefined): string {
  if (value?.content === undefined || value.content === null) {
    return '';
  }
  return typeof value.content === 'string' ? value.content : JSON.stringify(value.content);
}

function handleOptionText(handle: string): string {
  if (handle === 'high') {
    return `大额分支 (${handle})`;
  }
  if (handle === 'low') {
    return `小额分支 (${handle})`;
  }
  return OUTPUT_PORT_LABELS[handle] ?? handle;
}

export interface ConditionEditorProps {
  node: IRNode;
  upstreamOptions: VariableOption[];
  highlightedFieldPath?: string | null;
  onChange: (branches: ConditionBranch[]) => void;
}

/** 条件分支右侧编辑面板：handle、支配上游变量、运算符、常量阈值与增删分支。 */
export function ConditionEditor({ node, upstreamOptions, highlightedFieldPath, onChange }: ConditionEditorProps) {
  const branches = getConditionBranches(node);
  const usedHandles = new Set(branches.map((b) => b.handle));

  const updateBranch = (index: number, nextBranch: ConditionBranch) => {
    onChange(branches.map((b, i) => (i === index ? nextBranch : b)));
  };

  const updateRule = (branchIndex: number, ruleIndex: number, nextRule: ConditionRule) => {
    const branch = branches[branchIndex];
    if (!branch) {
      return;
    }
    updateBranch(branchIndex, {
      ...branch,
      conditions: branch.conditions.map((c, i) => (i === ruleIndex ? nextRule : c)),
    });
  };

  const handleHandleChange = (index: number, nextHandle: string) => {
    const branch = branches[index];
    if (branch) {
      updateBranch(index, { ...branch, handle: nextHandle });
    }
  };

  const handleAddBranch = () => {
    const nextHandle = BASE_BRANCH_HANDLES.find((h) => !usedHandles.has(h)) ?? `branch_${branches.length + 1}`;
    const branch: ConditionBranch = {
      handle: nextHandle,
      combinator: 'and',
      conditions: [
        { left: defaultLeft(upstreamOptions), op: 'gte', right: { type: 'constant', content: 50000 } },
      ],
    };
    onChange([...branches, branch]);
  };

  return (
    <div className="wf-condition-editor" data-testid={`wf.condition.editor.${node.id}`}>
      <div className="wf-subsection-title">条件分支规则</div>
      {branches.map((branch, bIndex) => {
        const branchPath = `config.branches[${bIndex}]`;
        const branchHighlighted = fieldPathMatches(highlightedFieldPath, branchPath);
        const handleChoices = Array.from(
          new Set([
            ...BASE_BRANCH_HANDLES,
            ...(branch.handle && branch.handle !== 'default' ? [branch.handle] : []),
          ]),
        ).filter((h) => h !== 'default' && (h === branch.handle || !usedHandles.has(h)));
        return (
          <div
            key={`${branch.handle}-${bIndex}`}
            className={`wf-condition-branch${branchHighlighted ? ' wf-field-highlight' : ''}`}
            data-testid={`wf.condition.branch.${node.id}.${bIndex}`}
            data-field-path={branchPath}
            data-highlighted={branchHighlighted ? 'true' : 'false'}
          >
            <div className="wf-condition-branch-head">
              <span className="wf-condition-branch-title">分支 {bIndex + 1}</span>
              <select
                aria-label={`分支${bIndex}端口handle`}
                data-testid={`wf.condition.handle.${node.id}.${bIndex}`}
                value={branch.handle}
                onChange={(e) => handleHandleChange(bIndex, e.target.value)}
              >
                {branch.handle === 'default' ? <option value="default">default</option> : null}
                {handleChoices.map((h) => (
                  <option key={h} value={h}>
                    {handleOptionText(h)}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="wf-btn wf-btn-small"
                data-testid={`wf.condition.remove-branch.${node.id}.${bIndex}`}
                disabled={branches.length <= 1}
                onClick={() => onChange(branches.filter((_b, i) => i !== bIndex))}
              >
                删除分支
              </button>
            </div>
            <label className="wf-field-inline">
              多条件关系
              <select
                aria-label={`分支${bIndex}条件组合方式`}
                data-testid={`wf.condition.combinator.${node.id}.${bIndex}`}
                value={branch.combinator ?? 'and'}
                onChange={(e) =>
                  updateBranch(bIndex, { ...branch, combinator: e.target.value === 'or' ? 'or' : 'and' })
                }
              >
                <option value="and">同时满足 (and)</option>
                <option value="or">任一满足 (or)</option>
              </select>
            </label>
            {branch.conditions.map((rule, rIndex) => {
              const rowPath = `${branchPath}.conditions[${rIndex}]`;
              const rowHighlighted = fieldPathMatches(highlightedFieldPath, rowPath);
              const currentRef = refSelectValue(rule.left);
              return (
                <div
                  key={rowPath}
                  className={`wf-condition-row${rowHighlighted ? ' wf-field-highlight' : ''}`}
                  data-testid={`wf.condition.row.${node.id}.${bIndex}.${rIndex}`}
                  data-field-path={rowPath}
                  data-highlighted={rowHighlighted ? 'true' : 'false'}
                >
                  <select
                    aria-label={`条件左值变量`}
                    data-testid={`wf.condition.left.${node.id}.${bIndex}.${rIndex}`}
                    value={currentRef}
                    onChange={(e) => {
                      const next: IFlowValue = e.target.value
                        ? { type: 'ref', content: JSON.parse(e.target.value) as string[] }
                        : { type: 'constant', content: 0 };
                      updateRule(bIndex, rIndex, { ...rule, left: next });
                    }}
                  >
                    {!upstreamOptions.length ? <option value="">暂无可选支配上游变量</option> : null}
                    {currentRef &&
                    !upstreamOptions.some((o) => JSON.stringify([o.node_id, o.field]) === currentRef) ? (
                      <option value={currentRef}>{currentRef}（非支配上游，需修改）</option>
                    ) : null}
                    {upstreamOptions.map((option) => (
                      <option
                        key={`${option.node_id}.${option.field}`}
                        value={JSON.stringify([option.node_id, option.field])}
                      >
                        {option.label}
                      </option>
                    ))}
                  </select>
                  <div className="wf-condition-row-sub">
                    <select
                      aria-label={`条件运算符`}
                      data-testid={`wf.condition.op.${node.id}.${bIndex}.${rIndex}`}
                      value={rule.op}
                      onChange={(e) => {
                        const op = e.target.value;
                        const next: ConditionRule = isUnary(op)
                          ? { left: rule.left, op }
                          : { left: rule.left, op, right: rule.right ?? { type: 'constant', content: '' } };
                        updateRule(bIndex, rIndex, next);
                      }}
                    >
                      {CONDITION_OP_OPTIONS.map((opt) => (
                        <option key={opt.value} value={opt.value}>
                          {opt.label}
                        </option>
                      ))}
                    </select>
                    {!isUnary(rule.op) ? (
                      <input
                        aria-label={`条件阈值`}
                        data-testid={`wf.condition.right.${node.id}.${bIndex}.${rIndex}`}
                        value={constantDisplay(rule.right)}
                        onChange={(e) =>
                          updateRule(bIndex, rIndex, {
                            ...rule,
                            right: { type: 'constant', content: parseConstantInput(e.target.value) },
                          })
                        }
                      />
                    ) : null}
                    {branch.conditions.length > 1 ? (
                      <button
                        type="button"
                        className="wf-btn wf-btn-small"
                        data-testid={`wf.condition.remove-row.${node.id}.${bIndex}.${rIndex}`}
                        onClick={() =>
                          updateBranch(bIndex, {
                            ...branch,
                            conditions: branch.conditions.filter((_c, i) => i !== rIndex),
                          })
                        }
                      >
                        删条件
                      </button>
                    ) : null}
                  </div>
                </div>
              );
            })}
            <button
              type="button"
              className="wf-btn wf-btn-small"
              data-testid={`wf.condition.add-row.${node.id}.${bIndex}`}
              onClick={() =>
                updateBranch(bIndex, {
                  ...branch,
                  conditions: [
                    ...branch.conditions,
                    { left: defaultLeft(upstreamOptions), op: 'eq', right: { type: 'constant', content: '' } },
                  ],
                })
              }
            >
              添加条件行
            </button>
          </div>
        );
      })}
      <button
        type="button"
        className="wf-btn wf-btn-small"
        data-testid={`wf.condition.add-branch.${node.id}`}
        onClick={handleAddBranch}
      >
        添加分支
      </button>
      <div
        className="wf-condition-default-tip"
        data-testid={`wf.condition.default-tip.${node.id}`}
      >
        其他情况 ({OUTPUT_PORT_LABELS.default} / default)：不满足以上分支时自动走 default 端口，请把该端口连到常规处理节点。
      </div>
    </div>
  );
}
