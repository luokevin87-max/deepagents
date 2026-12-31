import { DEFAULT_API_BASE } from '../../api/workflow-api';
import { platformRequest } from '../api-client';

const GATEWAY_PREFIX = '/api/v1/agent-runtime/model-gateway';

export interface GatewayEffectiveStatus {
  configured: boolean;
  mode: string;
  label: string;
  default_model: string;
}

export interface GatewayConfig {
  source: string;
  stored: boolean;
  env_configured: boolean;
  base_url: string;
  default_model: string;
  models: string[];
  has_api_key: boolean;
  api_key_masked: string;
  updated_at: string | null;
  updated_by: string | null;
  effective: GatewayEffectiveStatus;
  can_manage: boolean;
}

export interface GatewayConfigUpdate {
  base_url: string;
  api_key?: string;
  default_model?: string;
  models?: string[];
}

export interface GatewayTestResult {
  ok: boolean;
  model: string;
  latency_ms: number;
  message: string;
  reply?: string;
}

/** Fetch non-sensitive model gateway configuration and caller edit permission. */
export async function getGatewayConfig(
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<GatewayConfig> {
  return platformRequest<GatewayConfig>(apiBase, `${GATEWAY_PREFIX}/config`, {}, authFetch);
}

/** Save frontend gateway settings; blank `api_key` keeps the previously saved key. */
export async function saveGatewayConfig(
  payload: GatewayConfigUpdate,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<GatewayConfig> {
  return platformRequest<GatewayConfig>(
    apiBase,
    `${GATEWAY_PREFIX}/config`,
    { method: 'PUT', body: payload },
    authFetch,
  );
}

/** Clear Store-backed gateway settings and fall back to env vars or offline demo. */
export async function resetGatewayConfig(
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<GatewayConfig> {
  return platformRequest<GatewayConfig>(
    apiBase,
    `${GATEWAY_PREFIX}/config`,
    { method: 'DELETE' },
    authFetch,
  );
}

/** Send a minimal completion through the effective gateway to verify connectivity. */
export async function testGatewayConnection(
  model: string | undefined,
  apiBase: string = DEFAULT_API_BASE,
  authFetch?: typeof fetch,
): Promise<GatewayTestResult> {
  return platformRequest<GatewayTestResult>(
    apiBase,
    `${GATEWAY_PREFIX}/test`,
    { method: 'POST', body: model ? { model } : {} },
    authFetch,
  );
}
