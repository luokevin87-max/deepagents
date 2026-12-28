import { createContext, useContext } from 'react';
import type { NodeRunState } from './types/workflow-ir';

export interface NodeStatusContextValue {
  statuses: Record<string, NodeRunState>;
  selectedNodeId: string | null;
  onSelectNode?: (nodeId: string) => void;
}

export const NodeStatusContext = createContext<NodeStatusContextValue>({
  statuses: {},
  selectedNodeId: null,
});

export function useNodeStatusContext(): NodeStatusContextValue {
  return useContext(NodeStatusContext);
}
