export interface ChatWorkbenchPageProps {
  agentId?: string;
  onNavigate?: (path: string) => void;
}

export function ChatWorkbenchPage({ agentId, onNavigate }: ChatWorkbenchPageProps) {
  return (
    <div className="pa-chat-page" data-testid="pa.view.chat">
      <header className="pa-page-head">
        <div>
          <h2 className="pa-page-title">对话工作台</h2>
          <p className="pa-page-subtitle">基于已保存草稿或已发布版本与平台智能体交互，支持工具审批与记忆追踪。</p>
        </div>
      </header>
      <div className="pa-info-card pa-chat-placeholder">
        <h3>对话工作台运行时已就绪接口底座</h3>
        <p>流式模型对话将在下一批接入；草稿创建、保存与版本乐观锁保护现已可用。</p>
        {agentId ? <p className="pa-chat-preselect">当前预选智能体：<span className="pa-mono" data-testid="pa.chat.preselected-agent">{agentId}</span></p> : null}
        <div className="pa-form-actions">
          <button type="button" className="wf-btn wf-btn-primary" data-testid="pa.chat.go-agents" onClick={() => onNavigate?.('/agents')}>
            前往智能体管理选择智能体
          </button>
          {agentId ? (
            <button type="button" className="wf-btn" data-testid="pa.chat.back-agent" onClick={() => onNavigate?.(`/agents/${encodeURIComponent(agentId)}`)}>
              查看该智能体配置
            </button>
          ) : null}
        </div>
      </div>
    </div>
  );
}
