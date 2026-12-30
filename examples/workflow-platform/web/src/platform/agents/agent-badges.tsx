export function statusBadgeLabel(status: string): string {
  if (status === 'draft') return '草稿';
  if (status === 'staging') return '灰度';
  if (status === 'production') return '生产';
  if (status === 'offline' || status === 'deprecated') return '已下线';
  return status || '未知';
}

export function riskBadgeLabel(level?: string): string {
  if (level === 'high') return '高风险';
  if (level === 'medium') return '中风险';
  return '低风险';
}

export function AgentStatusBadges({
  status,
  latestVersion,
  draftRevision,
}: {
  status: string;
  latestVersion?: number | null;
  draftRevision?: number | null;
}) {
  return (
    <span className="pa-status-badges">
      <span className={`pa-status-badge pa-status-${status}`}>{statusBadgeLabel(status)}</span>
      {latestVersion != null ? <span className="pa-version-tag">v{latestVersion}</span> : null}
      {draftRevision != null && status !== 'draft' ? (
        <span className="pa-draft-tag">草稿 r{draftRevision}</span>
      ) : null}
      {draftRevision != null && status === 'draft' ? (
        <span className="pa-version-tag">r{draftRevision}</span>
      ) : null}
    </span>
  );
}

export function RiskBadge({ level }: { level?: string }) {
  const normalized = level === 'high' || level === 'medium' ? level : 'low';
  return <span className={`pa-risk-badge pa-risk-${normalized}`}>{riskBadgeLabel(level)}</span>;
}
