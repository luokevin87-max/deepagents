export function MemoryCenterPage() {
  return (
    <div className="pa-module-page" data-testid="pa.view.memory">
      <header className="pa-page-head">
        <div>
          <h2 className="pa-page-title">记忆中心</h2>
          <p className="pa-page-subtitle">分层查看与管理会话级、个人级与场景共享记忆，追踪记忆写入与修订审计。</p>
        </div>
      </header>
      <div className="pa-memory-tiers">
        <div className="pa-info-card">
          <div className="pa-domain-tag">第 1 层</div>
          <h3>会话记忆</h3>
          <p>按会话查看消息上下文、待办计划与未决审批项，定位单次对话的执行轨迹。</p>
        </div>
        <div className="pa-info-card">
          <div className="pa-domain-tag">第 2 层</div>
          <h3>个人记忆</h3>
          <p>查看当前用户命名空间下的长期记忆文件，区分不同用户的偏好与历史经验。</p>
        </div>
        <div className="pa-info-card">
          <div className="pa-domain-tag">第 3 层</div>
          <h3>场景记忆</h3>
          <p>管理场景共享 Playbook 与记忆条目，跟踪生效、存疑与过期三类状态及人工修订。</p>
        </div>
      </div>
    </div>
  );
}
