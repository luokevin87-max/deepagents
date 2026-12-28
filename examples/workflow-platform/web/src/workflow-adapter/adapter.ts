import type { WorkflowEdgeJSON, WorkflowJSON } from '@flowgram.ai/free-layout-editor';
import type {
  IFlowValue,
  IREdge,
  IRNode,
  VariableOption,
  WorkflowIR,
} from '../types/workflow-ir';

const FALLBACK_POSITIONS: Record<string, { x: number; y: number }> = {
  start: { x: 40, y: 200 },
  extract_invoice: { x: 300, y: 200 },
  verify_invoice: { x: 580, y: 200 },
  summary: { x: 860, y: 200 },
  end: { x: 1140, y: 200 },
};

export function cloneJson<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

export function defaultPosition(nodeId: string, index: number): { x: number; y: number } {
  const known = FALLBACK_POSITIONS[nodeId];
  if (known) {
    return { ...known };
  }
  return { x: 60 + index * 260, y: 200 };
}

function positionFor(ir: WorkflowIR, nodeId: string, index: number): { x: number; y: number } {
  const fromUi = ir.ui?.positions?.[nodeId];
  if (fromUi && typeof fromUi.x === 'number' && typeof fromUi.y === 'number') {
    return { x: fromUi.x, y: fromUi.y };
  }
  return defaultPosition(nodeId, index);
}

/** Convert semantic Workflow IR into FlowGram free-layout `WorkflowJSON`. */
export function toCanvasJSON(ir: WorkflowIR): WorkflowJSON {
  const nodes = ir.nodes.map((node, index) => {
    const data: Record<string, unknown> = cloneJson(node.config ?? {});
    if (node.output_schema !== undefined) {
      data.output_schema = cloneJson(node.output_schema);
    }
    return {
      id: node.id,
      type: node.type,
      meta: { position: positionFor(ir, node.id, index) },
      data,
    };
  });
  const edges: WorkflowEdgeJSON[] = ir.edges.map((edge) => {
    const item: WorkflowEdgeJSON = {
      sourceNodeID: edge.source,
      targetNodeID: edge.target,
      data: { irEdgeId: edge.id },
    };
    if (edge.source_handle !== undefined) {
      item.sourcePortID = edge.source_handle;
    }
    return item;
  });
  return { nodes, edges };
}

/** Rebuild semantic Workflow IR from FlowGram JSON, keeping metadata from `base`. */
export function fromCanvasJSON(doc: WorkflowJSON, base: WorkflowIR): WorkflowIR {
  const nodes: IRNode[] = (doc.nodes ?? []).map((node) => {
    const rawData: Record<string, unknown> = { ...((node.data as Record<string, unknown>) ?? {}) };
    const outputSchema = rawData.output_schema;
    delete rawData.output_schema;
    const item: IRNode = {
      id: node.id,
      type: String(node.type),
      config: cloneJson(rawData),
    };
    if (outputSchema !== undefined) {
      item.output_schema = cloneJson(outputSchema) as Record<string, unknown>;
    }
    return item;
  });

  const positions: Record<string, { x: number; y: number }> = {};
  for (const node of doc.nodes ?? []) {
    positions[node.id] = {
      x: node.meta?.position?.x ?? 0,
      y: node.meta?.position?.y ?? 0,
    };
  }

  const edges: IREdge[] = (doc.edges ?? []).map((edge, index) => {
    const edgeData = (edge.data ?? {}) as Record<string, unknown>;
    const rawId = edgeData.irEdgeId;
    const item: IREdge = {
      id: typeof rawId === 'string' && rawId ? rawId : `edge_${index + 1}`,
      source: edge.sourceNodeID,
      target: edge.targetNodeID,
    };
    if (edge.sourcePortID !== undefined && edge.sourcePortID !== '') {
      item.source_handle = String(edge.sourcePortID);
    }
    return item;
  });

  return {
    schema_version: base.schema_version,
    workflow_id: base.workflow_id,
    title: base.title,
    ...(base.description !== undefined ? { description: base.description } : {}),
    input_schema: cloneJson(base.input_schema),
    output_schema: cloneJson(base.output_schema),
    ...(base.limits !== undefined ? { limits: cloneJson(base.limits) } : {}),
    nodes,
    edges,
    ui: {
      ...(base.ui ?? {}),
      positions,
    },
  };
}

export const irToCanvas = toCanvasJSON;

export function fromCanvas(doc: WorkflowJSON, base: WorkflowIR): WorkflowIR {
  return fromCanvasJSON(doc, base);
}

export function bindingGroupForType(nodeType: string): string | null {
  if (nodeType === 'agent' || nodeType === 'tool') {
    return 'inputs';
  }
  if (nodeType === 'assign') {
    return 'values';
  }
  if (nodeType === 'end') {
    return 'outputs';
  }
  return null;
}

export function getNodeBindings(node: IRNode): Record<string, IFlowValue> {
  const group = bindingGroupForType(node.type);
  if (!group) {
    return {};
  }
  const raw = node.config[group];
  return raw && typeof raw === 'object' ? (raw as Record<string, IFlowValue>) : {};
}

/** Immutably update one input/value/output binding in a workflow IR. */
export function updateBindingInIR(
  ir: WorkflowIR,
  nodeId: string,
  key: string,
  nextValue: IFlowValue,
): WorkflowIR {
  return {
    ...ir,
    nodes: ir.nodes.map((node) => {
      if (node.id !== nodeId) {
        return node;
      }
      const group = bindingGroupForType(node.type);
      if (!group) {
        return node;
      }
      const prevGroup = getNodeBindings(node);
      return {
        ...node,
        config: {
          ...node.config,
          [group]: { ...prevGroup, [key]: cloneJson(nextValue) },
        },
      };
    }),
  };
}

export function parseConstantInput(raw: string): unknown {
  const trimmed = raw.trim();
  if (trimmed === '') {
    return '';
  }
  if (/^(true|false|null|-?\d+(\.\d+)?$|\{|\[|")/.test(trimmed)) {
    try {
      return JSON.parse(trimmed) as unknown;
    } catch {
      return raw;
    }
  }
  return raw;
}

/** Return only upstream-ancestor declared fields for one node. */
export function computeUpstreamOptions(ir: WorkflowIR, targetNodeId: string): VariableOption[] {
  const incoming = new Map<string, string[]>();
  for (const edge of ir.edges) {
    const list = incoming.get(edge.target) ?? [];
    list.push(edge.source);
    incoming.set(edge.target, list);
  }
  const ancestors = new Set<string>();
  const stack = [...(incoming.get(targetNodeId) ?? [])];
  while (stack.length > 0) {
    const current = stack.pop() as string;
    if (ancestors.has(current)) {
      continue;
    }
    ancestors.add(current);
    stack.push(...(incoming.get(current) ?? []));
  }

  const options: VariableOption[] = [];
  for (const node of ir.nodes) {
    if (!ancestors.has(node.id)) {
      continue;
    }
    const schema = node.type === 'start' ? ir.input_schema : node.output_schema;
    const props = (schema?.properties ?? {}) as Record<string, Record<string, unknown>>;
    const nodeTitle = String(node.config.title ?? node.id);
    for (const [field, prop] of Object.entries(props)) {
      const rawType = prop?.type;
      const typeText = typeof rawType === 'string' ? rawType : 'any';
      options.push({
        node_id: node.id,
        node_title: nodeTitle,
        field,
        type: typeText,
        label: `${nodeTitle}.${field} (${typeText})`,
      });
    }
  }
  return options;
}

function sortKeysDeep(value: unknown): unknown {
  if (Array.isArray(value)) {
    return value.map(sortKeysDeep);
  }
  if (value && typeof value === 'object') {
    const out: Record<string, unknown> = {};
    for (const key of Object.keys(value as Record<string, unknown>).sort()) {
      out[key] = sortKeysDeep((value as Record<string, unknown>)[key]);
    }
    return out;
  }
  return value;
}

/** Canonical logical IR string (ignores UI coordinates and node/edge array order). */
export function canonicalLogicalIR(ir: WorkflowIR): string {
  const copy = cloneJson(ir) as WorkflowIR;
  delete copy.ui;
  copy.nodes = copy.nodes
    .map((node) => {
      const n = { ...node };
      delete n.ui;
      return n;
    })
    .sort((a, b) => a.id.localeCompare(b.id));
  copy.edges = [...copy.edges].sort((a, b) =>
    `${a.source}|${a.target}|${a.source_handle ?? ''}`.localeCompare(
      `${b.source}|${b.target}|${b.source_handle ?? ''}`,
    ),
  );
  return JSON.stringify(sortKeysDeep(copy));
}
