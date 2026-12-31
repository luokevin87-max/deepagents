/** Canonical output fields shared by pinned AI agent nodes and downstream selectors. */

export const AGENT_PIN_OUTPUT_SCHEMA: Record<string, unknown> = {
  type: 'object',
  properties: {
    text: { type: 'string' },
    response: { type: 'string' },
  },
};

export function isAgentPinConfig(config: Record<string, unknown> | undefined): boolean {
  return config?.agent_source === 'agent_pin';
}
