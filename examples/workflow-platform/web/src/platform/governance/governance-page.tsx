import { ApprovalCenter } from '../../approval-center';
import { DEFAULT_API_BASE } from '../../api/workflow-api';

export interface GovernancePageProps {
  authFetch: typeof fetch;
  permissions: string[];
}

export function GovernancePage({ authFetch, permissions }: GovernancePageProps) {
  return (
    <div className="pa-governance-page" data-testid="pa.view.governance">
      <ApprovalCenter apiBase={DEFAULT_API_BASE} fetchImpl={authFetch} permissions={permissions} />
    </div>
  );
}
