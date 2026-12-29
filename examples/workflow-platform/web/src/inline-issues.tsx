/** 属性面板内联错误：标红展示中文问题，点击可定位到"检查流程"报告条目。 */

import type { ValidationIssue } from './types/workflow-ir';

export interface InlineIssuesProps {
  issues: ValidationIssue[];
  testIdPrefix?: string;
  onLocateIssue?: (issue: ValidationIssue) => void;
}

export function InlineIssues({ issues, testIdPrefix, onLocateIssue }: InlineIssuesProps) {
  if (issues.length === 0) {
    return null;
  }
  return (
    <div className="wf-inline-errors">
      {issues.map((issue, index) => (
        <button
          key={`${issue.code}-${index}`}
          type="button"
          className="wf-inline-error"
          data-testid={testIdPrefix ? `${testIdPrefix}.${index}` : undefined}
          data-field-path={issue.field_path ?? ''}
          onClick={() => onLocateIssue?.(issue)}
        >
          {issue.message_zh}
        </button>
      ))}
    </div>
  );
}
