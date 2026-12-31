import type { WorkflowEdgeJSON, WorkflowJSON } from '@flowgram.ai/free-layout-editor';
import { computeParallelMergedUpstream } from '../parallel-topology';
import { AGENT_PIN_OUTPUT_SCHEMA, isAgentPinConfig } from '../pin-output-schema';
import type {
  ConditionBranch,
  ConditionRule,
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
    if (isAgentPinConfig(node.config)) {
      data.output_schema = cloneJson(AGENT_PIN_OUTPUT_SCHEMA);
    } else if (node.output_schema !== undefined) {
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
    if (edge.target_handle !== undefined) {
      item.targetPortID = edge.target_handle;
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
    if (isAgentPinConfig(item.config)) {
      item.output_schema = cloneJson(AGENT_PIN_OUTPUT_SCHEMA);
    } else if (outputSchema !== undefined) {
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
    if (edge.targetPortID !== undefined && edge.targetPortID !== '') {
      const targetType = (doc.nodes ?? []).find((n) => n.id === edge.targetNodeID)?.type;
      if (targetType === 'parallel_join') {
        item.target_handle = String(edge.targetPortID);
      }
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
  if (nodeType === 'subgraph') {
    return 'input_mapping';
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

function buildAdjacency(ir: WorkflowIR): { outgoing: Map<string, string[]>; incoming: Map<string, string[]> } {
  const outgoing = new Map<string, string[]>();
  const incoming = new Map<string, string[]>();
  for (const node of ir.nodes) {
    outgoing.set(node.id, []);
    incoming.set(node.id, []);
  }
  for (const edge of ir.edges) {
    if (!outgoing.has(edge.source) || !incoming.has(edge.target)) {
      continue;
    }
    outgoing.get(edge.source)!.push(edge.target);
    incoming.get(edge.target)!.push(edge.source);
  }
  return { outgoing, incoming };
}

function reachableFrom(startId: string, outgoing: Map<string, string[]>): Set<string> {
  const reachable = new Set<string>();
  if (!startId) {
    return reachable;
  }
  const stack = [startId];
  while (stack.length > 0) {
    const current = stack.pop()!;
    if (reachable.has(current)) {
      continue;
    }
    reachable.add(current);
    stack.push(...(outgoing.get(current) ?? []));
  }
  return reachable;
}

function sameSet(a: Set<string>, b: Set<string>): boolean {
  if (a.size !== b.size) {
    return false;
  }
  for (const item of a) {
    if (!b.has(item)) {
      return false;
    }
  }
  return true;
}

/**
 * 计算每个节点严格支配上游（dominator upstream）节点集合，与后端 `compute_dominators` 一致：
 * 从 start 到该节点的所有路径都必须经过支配节点，互斥兄弟分支上的祖先节点不算。
 */
export function computeDominatorUpstream(ir: WorkflowIR): Map<string, Set<string>> {
  const { outgoing, incoming } = buildAdjacency(ir);
  const nodeIds = ir.nodes.map((node) => node.id);
  const startId = ir.nodes.find((node) => node.type === 'start')?.id ?? '';
  const reachable = reachableFrom(startId, outgoing);
  const dom = new Map<string, Set<string>>();
  for (const id of nodeIds) {
    dom.set(id, id === startId ? new Set([startId]) : new Set(reachable));
  }
  if (!startId) {
    for (const id of nodeIds) {
      dom.set(id, new Set());
    }
    return dom;
  }

  let changed = true;
  let guard = 0;
  const maxRounds = nodeIds.length * nodeIds.length + 4;
  while (changed && guard < maxRounds) {
    changed = false;
    guard += 1;
    for (const id of nodeIds) {
      if (id === startId || !reachable.has(id)) {
        continue;
      }
      const preds = (incoming.get(id) ?? []).filter((p) => reachable.has(p));
      const next = new Set<string>();
      if (preds.length > 0) {
        for (const candidate of dom.get(preds[0]) ?? []) {
          if (preds.every((p) => dom.get(p)?.has(candidate))) {
            next.add(candidate);
          }
        }
      }
      next.add(id);
      if (!sameSet(next, dom.get(id) ?? new Set())) {
        dom.set(id, next);
        changed = true;
      }
    }
  }

  const upstream = new Map<string, Set<string>>();
  for (const id of nodeIds) {
    const strict = new Set([...(dom.get(id) ?? [])].filter((item) => item !== id));
    upstream.set(id, strict);
  }
  return upstream;
}

/** Return only dominator-upstream declared fields for one node (与后端变量目录口径一致). */
export function computeUpstreamOptions(ir: WorkflowIR, targetNodeId: string): VariableOption[] {
  const dominatorUpstream = computeDominatorUpstream(ir);
  const strictUp = dominatorUpstream.get(targetNodeId) ?? new Set<string>();
  const mergedBranchUp = computeParallelMergedUpstream(ir, targetNodeId, (joinId) => strictUp.has(joinId));
  const allowed = new Set<string>([...strictUp, ...mergedBranchUp]);

  const options: VariableOption[] = [];
  for (const node of ir.nodes) {
    if (!allowed.has(node.id)) {
      continue;
    }
    const schema = isAgentPinConfig(node.config)
      ? (AGENT_PIN_OUTPUT_SCHEMA as { properties?: Record<string, Record<string, unknown>> })
      : node.type === 'start'
        ? ir.input_schema
        : node.output_schema;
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

function normalizeConditionRule(raw: unknown): ConditionRule | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const record = raw as Record<string, unknown>;
  const left = (record.left && typeof record.left === 'object' ? record.left : { type: 'constant', content: '' }) as IFlowValue;
  const op = typeof record.op === 'string' ? record.op : 'eq';
  const rule: ConditionRule = { left, op };
  if (op !== 'is_empty' && op !== 'not_empty') {
    rule.right = (record.right && typeof record.right === 'object' ? record.right : { type: 'constant', content: '' }) as IFlowValue;
  }
  return rule;
}

/** Read normalized `config.branches` from a condition node. */
export function getConditionBranches(node: IRNode): ConditionBranch[] {
  const raw = node.config.branches;
  if (!Array.isArray(raw)) {
    return [];
  }
  const out: ConditionBranch[] = [];
  for (const item of raw) {
    if (!item || typeof item !== 'object') {
      continue;
    }
    const record = item as Record<string, unknown>;
    const rawConds = Array.isArray(record.conditions) ? record.conditions : [];
    const conditions = rawConds.map(normalizeConditionRule).filter((r): r is ConditionRule => r !== null);
    out.push({
      handle: typeof record.handle === 'string' ? record.handle : '',
      ...(typeof record.label === 'string' ? { label: record.label } : {}),
      combinator: record.combinator === 'or' ? 'or' : 'and',
      conditions,
    });
  }
  return out;
}

/** Immutably update `config.branches` of one condition node. */
export function updateConditionBranchesInIR(ir: WorkflowIR, nodeId: string, branches: ConditionBranch[]): WorkflowIR {
  return {
    ...ir,
    nodes: ir.nodes.map((node) =>
      node.id === nodeId
        ? {
            ...node,
            config: { ...node.config, branches: cloneJson(branches) },
          }
        : node,
    ),
  };
}

/** Immutable update of `approval` node config fields (`title`, `approver_role`, `payload_fields`, ...). */
export function updateApprovalConfigInIR(ir: WorkflowIR, nodeId: string, patch: Record<string, unknown>): WorkflowIR {
  return {
    ...ir,
    nodes: ir.nodes.map((node) =>
      node.id === nodeId && node.type === 'approval'
        ? { ...node, config: { ...node.config, ...cloneJson(patch) } }
        : node,
    ),
  };
}

/** Immutable update of any node's config fields (agent/tool/approval/...). */
export function updateNodeConfigInIR(ir: WorkflowIR, nodeId: string, patch: Record<string, unknown>): WorkflowIR {
  return {
    ...ir,
    nodes: ir.nodes.map((node) =>
      node.id === nodeId
        ? { ...node, config: { ...node.config, ...cloneJson(patch) } }
        : node,
    ),
  };
}

/** Remove one config key from a node (e.g. clearing an optional limit). */
export function removeNodeConfigKeyInIR(ir: WorkflowIR, nodeId: string, key: string): WorkflowIR {
  return {
    ...ir,
    nodes: ir.nodes.map((node) => {
      if (node.id !== nodeId) {
        return node;
      }
      const nextConfig: Record<string, unknown> = { ...node.config };
      delete nextConfig[key];
      return { ...node, config: nextConfig };
    }),
  };
}

/** 只比较 `ui.positions`（坐标仅影响画布展示，不参与逻辑 hash）。 */
export function samePositions(a: WorkflowIR, b: WorkflowIR): boolean {
  const pa = a.ui?.positions ?? {};
  const pb = b.ui?.positions ?? {};
  const keys = new Set([...Object.keys(pa), ...Object.keys(pb)]);
  for (const key of keys) {
    if ((pa[key]?.x ?? null) !== (pb[key]?.x ?? null) || (pa[key]?.y ?? null) !== (pb[key]?.y ?? null)) {
      return false;
    }
  }
  return true;
}

/** 快照是否等价：逻辑 IR 一致且节点坐标一致（用于撤销/重做去重与历史记录）。 */
export function sameIrSnapshot(a: WorkflowIR, b: WorkflowIR): boolean {
  return canonicalLogicalIR(a) === canonicalLogicalIR(b) && samePositions(a, b);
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
    `${a.source}|${a.target}|${a.source_handle ?? ''}|${a.target_handle ?? ''}`.localeCompare(
      `${b.source}|${b.target}|${b.source_handle ?? ''}|${b.target_handle ?? ''}`,
    ),
  );
  return JSON.stringify(sortKeysDeep(copy));
}
