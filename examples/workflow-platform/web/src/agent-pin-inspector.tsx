/** AI 助手节点「已发布智能体（版本 pin）」来源配置子面板。 */

import { useEffect, useMemo, useRef, useState } from 'react';
import { DEFAULT_API_BASE } from './api/workflow-api';
import { getSharedAuthFetch } from './identity';
import { InlineIssues } from './inline-issues';
import { setInspectorPinNodeError } from './pin-node-errors';
import { platformRequest } from './platform/api-client';
import type { IRNode, ValidationIssue } from './types/workflow-ir';
import { issuesForField } from './validation-helpers';
import './styles/canvas-agent-pin.css';

const INACTIVE_STATUSES = ['offline', 'deprecated', 'disabled', 'retired'];

export interface PublishedAgentOption {
  agent_id: string;
  title: string;
  latest_version: number | null;
}

export interface AgentVersionOption {
  version: number;
  status: string;
  deprecated?: boolean;
}

export interface AgentPinInspectorProps {
  node: IRNode;
  disabled?: boolean;
  onConfigChange: (patch: Record<string, unknown>) => void;
  apiBase?: string;
  authFetch?: typeof fetch;
  issues?: ValidationIssue[] | null;
  onLocateIssue?: (issue: ValidationIssue) => void;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

/** Whether a version row can be newly pinned (not deprecated/offline). */
export function isUsableAgentVersion(row: AgentVersionOption): boolean {
  return !row.deprecated && !INACTIVE_STATUSES.includes(String(row.status));
}

function normalizeUsableVersions(raw: unknown): AgentVersionOption[] {
  const list = isRecord(raw) && Array.isArray(raw.versions) ? raw.versions : [];
  return list
    .filter((item): item is Record<string, unknown> => isRecord(item))
    .map((item) => ({
      version: Number(item.version),
      status: String(item.status ?? ''),
      deprecated: item.deprecated === true,
    }))
    .filter((item) => Number.isInteger(item.version) && item.version >= 1 && isUsableAgentVersion(item))
    .sort((a, b) => b.version - a.version);
}

/** Fetch published platform agents eligible for version pinning. */
export async function fetchPublishedAgents(
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<PublishedAgentOption[]> {
  const data = await platformRequest<{ agents?: unknown }>(apiBase, '/api/v1/agents', {}, authFetch);
  const rows = data && Array.isArray(data.agents) ? data.agents : [];
  return rows
    .filter((item): item is Record<string, unknown> => isRecord(item))
    .filter((item) => typeof item.agent_id === 'string' && item.latest_version !== null && item.latest_version !== undefined)
    .map((item) => ({
      agent_id: String(item.agent_id),
      title: typeof item.title === 'string' && item.title ? item.title : String(item.agent_id),
      latest_version: Number(item.latest_version),
    }));
}

/** Fetch usable (non-deprecated, non-offline) published versions descending by number. */
export async function fetchUsableAgentVersions(
  agentId: string,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<AgentVersionOption[]> {
  const data = await platformRequest<{ versions?: unknown }>(
    apiBase,
    `/api/v1/agents/${encodeURIComponent(agentId)}/versions`,
    {},
    authFetch,
  );
  return normalizeUsableVersions(data);
}

/** Render pin agent + immutable version selectors, lock hint, offline warning, and jump link. */
export function AgentPinInspector({
  node,
  disabled = false,
  onConfigChange,
  apiBase = DEFAULT_API_BASE,
  authFetch,
  issues,
  onLocateIssue,
}: AgentPinInspectorProps) {
  const effectiveAuthFetch = useMemo(() => authFetch ?? getSharedAuthFetch(), [authFetch]);
  const versionSeqRef = useRef(0);
  const onChangeRef = useRef(onConfigChange);
  onChangeRef.current = onConfigChange;

  const config = node.config ?? {};
  const agentId = typeof config.agent_id === 'string' ? config.agent_id : '';
  const currentTitle = typeof config.agent_title === 'string' ? config.agent_title : '';
  const currentVersion =
    typeof config.agent_version === 'number' && Number.isInteger(config.agent_version) && config.agent_version >= 1
      ? config.agent_version
      : null;

  const [agents, setAgents] = useState<PublishedAgentOption[]>([]);
  const [versions, setVersions] = useState<AgentVersionOption[]>([]);
  const [versionsFor, setVersionsFor] = useState<string>('');
  const [errorZh, setErrorZh] = useState<string>('');

  useEffect(() => {
    let cancelled = false;
    fetchPublishedAgents(apiBase, effectiveAuthFetch)
      .then((list) => {
        if (!cancelled) {
          setAgents(list);
        }
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setErrorZh(err instanceof Error ? err.message : '加载已发布智能体列表失败');
        }
      });
    return () => {
      cancelled = true;
    };
  }, [apiBase, effectiveAuthFetch]);

  useEffect(() => {
    let cancelled = false;
    const seq = ++versionSeqRef.current;
    setVersions([]);
    setVersionsFor('');
    if (!agentId) {
      return () => {
        cancelled = true;
      };
    }
    fetchUsableAgentVersions(agentId, apiBase, effectiveAuthFetch)
      .then((list) => {
        if (!cancelled && seq === versionSeqRef.current) {
          setVersions(list);
          setVersionsFor(agentId);
        }
      })
      .catch((err: unknown) => {
        if (!cancelled && seq === versionSeqRef.current) {
          setVersions([]);
          setVersionsFor('');
          setErrorZh(err instanceof Error ? err.message : '加载智能体版本列表失败');
        }
      });
    return () => {
      cancelled = true;
    };
  }, [agentId, apiBase, effectiveAuthFetch]);

  const hasPinIssue = (issues ?? []).some(
    (item) =>
      item.node_id === node.id &&
      (item.code.startsWith('agent_pin_') ||
        item.field_path === 'config.agent_id' ||
        item.field_path === 'config.agent_version'),
  );
  useEffect(() => {
    setInspectorPinNodeError(node.id, hasPinIssue);
    return () => setInspectorPinNodeError(node.id, false);
  }, [node.id, hasPinIssue]);

  const handleSelectAgent = async (nextId: string) => {
    const seq = ++versionSeqRef.current;
    if (!nextId) {
      setVersions([]);
      setVersionsFor('');
      onChangeRef.current({ agent_id: '', agent_version: null });
      return;
    }
    setVersions([]);
    setVersionsFor('');
    setErrorZh('');
    const meta = agents.find((item) => item.agent_id === nextId);
    try {
      const list = await fetchUsableAgentVersions(nextId, apiBase, effectiveAuthFetch);
      if (seq !== versionSeqRef.current) {
        return;
      }
      const firstVer = list.length > 0 ? list[0].version : null;
      onChangeRef.current({
        agent_id: nextId,
        agent_title: meta?.title ?? nextId,
        agent_version: firstVer,
      });
    } catch (err) {
      if (seq !== versionSeqRef.current) {
        return;
      }
      setVersions([]);
      setVersionsFor('');
      setErrorZh(err instanceof Error ? err.message : '加载版本失败');
      onChangeRef.current({ agent_id: nextId, agent_title: meta?.title ?? nextId });
    }
  };

  const selectedAgent = agents.find((item) => item.agent_id === agentId);
  const versionsReady = agentId !== '' && versionsFor === agentId;
  const versionInactive = currentVersion !== null && versionsReady && !versions.some((v) => v.version === currentVersion);
  const agentIssues = issuesForField(issues, node.id, 'config.agent_id');
  const versionIssues = issuesForField(issues, node.id, 'config.agent_version');

  return (
    <div className="pa-cpin-box" data-testid={`pa.cpin.panel.${node.id}`}>
      <label className={`wf-field${agentIssues.length > 0 ? ' wf-field-invalid' : ''}`}>
        <span>已发布智能体</span>
        <select
          aria-label="已发布智能体"
          data-testid={`pa.cpin.agent-select.${node.id}`}
          value={agentId}
          disabled={disabled}
          onChange={(event) => void handleSelectAgent(event.target.value)}
        >
          <option value="">请选择已发布智能体</option>
          {agentId && !selectedAgent ? <option value={agentId}>{currentTitle || agentId}（当前 pin）</option> : null}
          {agents.map((item) => (
            <option key={item.agent_id} value={item.agent_id}>
              {item.latest_version !== null
                ? `${item.title} (${item.agent_id}) · 最新 v${item.latest_version}`
                : `${item.title} (${item.agent_id})`}
            </option>
          ))}
        </select>
      </label>
      {selectedAgent && selectedAgent.latest_version !== null ? (
        <div className="wf-scope-tip">当前最新版本: v{selectedAgent.latest_version}（仅作参考，本流程按下方固定版本运行）</div>
      ) : null}
      <InlineIssues issues={agentIssues} testIdPrefix={`wf.agent.pin-agent-error.${node.id}`} onLocateIssue={onLocateIssue} />

      <label className={`wf-field${versionIssues.length > 0 || versionInactive ? ' wf-field-invalid' : ''}`}>
        <span>固定版本</span>
        <select
          aria-label="固定版本"
          data-testid={`pa.cpin.version-select.${node.id}`}
          value={currentVersion ?? ''}
          disabled={disabled || !agentId}
          onChange={(event) => {
            const num = Number(event.target.value);
            onConfigChange({ agent_version: Number.isInteger(num) && num >= 1 ? num : null });
          }}
        >
          <option value="">请选择固定版本</option>
          {versionInactive ? <option value={currentVersion ?? ''}>{`v${currentVersion}（已下线/不可用）`}</option> : null}
          {versions.map((item) => (
            <option key={item.version} value={item.version}>
              {`v${item.version}（${item.status}）`}
            </option>
          ))}
        </select>
      </label>
      <InlineIssues issues={versionIssues} testIdPrefix={`wf.agent.pin-version-error.${node.id}`} onLocateIssue={onLocateIssue} />

      {versionInactive ? (
        <div className="pa-cpin-warn" data-testid={`pa.cpin.offline.${node.id}`}>
          当前 pin 的 v{currentVersion} 已下线，请改选可用版本
        </div>
      ) : null}
      <div className="pa-cpin-lock-hint" data-testid={`pa.cpin.lock-hint.${node.id}`}>
        {currentVersion !== null
          ? `已锁定版本 v${currentVersion}，源智能体发新版不影响本流程`
          : '请选择已发布智能体并固定一个可用版本'}
      </div>
      {agentId ? (
        <a className="pa-cpin-goto" data-testid={`pa.cpin.goto-agent.${node.id}`} href={`#/agents/${encodeURIComponent(agentId)}`}>
          查看智能体详情页（返回画布草稿不丢失）
        </a>
      ) : null}
      {errorZh ? (
        <div className="pa-cpin-error" data-testid={`pa.cpin.error.${node.id}`}>
          {errorZh}
        </div>
      ) : null}
      <div className="wf-scope-tip" data-testid={`pa.cpin.outputs.${node.id}`}>
        输出字段: text, response（智能体最终文本，供下游引用）
      </div>
    </div>
  );
}
