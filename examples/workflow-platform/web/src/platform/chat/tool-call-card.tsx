import type { ToolCallItem } from './chat-events';

export interface ToolCallCardProps {
  tool: ToolCallItem;
}

export function ToolCallCard({ tool }: ToolCallCardProps) {
  const argsText = JSON.stringify(tool.argsRedacted ?? {}, null, 2);
  const ownerLabel = tool.agentName && tool.agentName !== 'main' ? tool.agentName : '主管';
  return (
    <details className="pa-tool-card" data-testid={`pa.chat.tool.${tool.toolCallId}`}>
      <summary className="pa-tool-card-summary">
        <span className="pa-tool-name">{tool.name || '工具调用'}</span>
        <span className="pa-tool-owner">{ownerLabel}</span>
        <span className="pa-tool-status">状态: {tool.status}</span>
        <span className="pa-tool-duration">{tool.durationMs} ms</span>
      </summary>
      <div className="pa-tool-card-body">
        <div className="pa-tool-section-title">参数 (脱敏)</div>
        <pre className="pa-tool-pre">{argsText}</pre>
        <div className="pa-tool-section-title">结果摘要</div>
        <pre className="pa-tool-pre">{tool.summaryRedacted || '暂无输出摘要'}</pre>
      </div>
    </details>
  );
}
