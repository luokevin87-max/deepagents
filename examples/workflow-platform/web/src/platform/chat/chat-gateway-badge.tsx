import type { GatewayStatus } from '../api-runtime';

export interface ChatGatewayBadgeProps {
  gateway: GatewayStatus | null;
  onNavigate?: (path: string) => void;
}

/** Gateway status badge with a shortcut link to the model gateway settings page. */
export function ChatGatewayBadge({ gateway, onNavigate }: ChatGatewayBadgeProps) {
  return (
    <>
      <div className="pa-chat-gateway-badge" data-testid="pa.chat.gateway-badge">
        模型网关: {gateway ? gateway.label : '读取中…'}
      </div>
      {onNavigate ? (
        <button
          type="button"
          className="pa-chat-gateway-config-link"
          data-testid="pa.chat.gateway-config-link"
          onClick={() => onNavigate('/model-gateway')}
        >
          配置模型网关
        </button>
      ) : null}
    </>
  );
}
