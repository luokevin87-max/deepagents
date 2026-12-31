import type { MemoryUsageData } from '../types';

export interface MemoryInspectorPanelProps {
  usage: MemoryUsageData | null;
}

export function MemoryInspectorPanel({ usage }: MemoryInspectorPanelProps) {
  const totalTokens = usage?.total_tokens ?? 0;
  const costUsd = usage?.cost_usd ?? 0;
  const modelUsed = usage?.model_calls_used ?? 0;
  const toolUsed = usage?.tool_calls_used ?? 0;
  const modelLimit = usage?.model_call_run_limit;
  const toolLimit = usage?.tool_call_run_limit;
  const tokenBudget = usage?.max_total_tokens;
  const budgetRemaining = tokenBudget !== undefined ? Math.max(0, tokenBudget - totalTokens) : null;

  return (
    <aside className="pa-chat-inspector" data-testid="pa.chat.inspector" aria-label="本轮透视">
      <h3 className="pa-inspector-title">本轮透视</h3>

      <section className="pa-inspector-card">
        <h4 className="pa-inspector-card-title">Token 与成本</h4>
        <div className="pa-kv-row"><span>累计 Token</span><strong data-testid="pa.inspector.tokens">{totalTokens}</strong></div>
        <div className="pa-kv-row"><span>估算成本 (USD)</span><strong data-testid="pa.inspector.cost">{costUsd.toFixed(6)}</strong></div>
      </section>

      <section className="pa-inspector-card">
        <h4 className="pa-inspector-card-title">护栏限额与余量</h4>
        <div className="pa-kv-row">
          <span>模型调用</span>
          <strong>{modelLimit !== undefined ? `${modelUsed} / ${modelLimit} (余 ${Math.max(0, modelLimit - modelUsed)})` : `${modelUsed} 次 (未设置上限)`}</strong>
        </div>
        <div className="pa-kv-row">
          <span>工具调用</span>
          <strong>{toolLimit !== undefined ? `${toolUsed} / ${toolLimit} (余 ${Math.max(0, toolLimit - toolUsed)})` : `${toolUsed} 次 (未设置上限)`}</strong>
        </div>
        <div className="pa-inspector-budget" data-testid="pa.inspector.budget">
          {tokenBudget !== undefined && budgetRemaining !== null
            ? `Token 预算余量: ${budgetRemaining} / ${tokenBudget}`
            : 'Token 预算余量: 未设置 max_total_tokens'}
        </div>
      </section>

      <section className="pa-inspector-card" data-testid="pa.inspector.loaded-skills">
        <h4 className="pa-inspector-card-title">上下文已加载技能索引（注入）</h4>
        {usage && usage.loaded_skills.length > 0 ? (
          <ul className="pa-chip-list">
            {usage.loaded_skills.map((name) => (
              <li key={name} className="pa-skill-chip">{name}</li>
            ))}
          </ul>
        ) : (
          <p className="pa-inspector-empty">本轮暂无已加载技能</p>
        )}
        <p className="pa-inspector-note">索引注入字节数: {usage?.injected_bytes ?? 0} bytes</p>
      </section>

      <section className="pa-inspector-card" data-testid="pa.inspector.read-memory">
        <h4 className="pa-inspector-card-title">模型本轮实际读取的记忆文件（read_file）</h4>
        {usage && usage.read_memory_paths.length > 0 ? (
          <ul className="pa-path-list">
            {usage.read_memory_paths.map((path) => (
              <li key={path} className="pa-mono">{path}</li>
            ))}
          </ul>
        ) : (
          <p className="pa-inspector-empty">本轮未通过 read_file 读取记忆文件</p>
        )}
      </section>
    </aside>
  );
}
