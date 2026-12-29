import type { IREdge, IRNode, WorkflowIR } from './types/workflow-ir';

export interface ParallelRegionInfo {
  forkId: string;
  joinId: string;
  entries: string[];
  regionNodes: Set<string>;
  guaranteed: Set<string>;
}

function buildMaps(nodes: IRNode[], edges: IREdge[]): {
  byId: Map<string, IRNode>;
  outgoing: Map<string, string[]>;
  incoming: Map<string, string[]>;
} {
  const byId = new Map<string, IRNode>();
  const outgoing = new Map<string, string[]>();
  const incoming = new Map<string, string[]>();
  for (const node of nodes) {
    byId.set(node.id, node);
    outgoing.set(node.id, []);
    incoming.set(node.id, []);
  }
  for (const edge of edges) {
    if (byId.has(edge.source) && byId.has(edge.target)) {
      outgoing.get(edge.source)!.push(edge.target);
      incoming.get(edge.target)!.push(edge.source);
    }
  }
  return { byId, outgoing, incoming };
}

/** BFS from `startId` to `targetId`, never visiting `blockedId`. */
export function canReachAvoiding(
  outgoing: Map<string, string[]>,
  startId: string,
  targetId: string,
  blockedId?: string,
): boolean {
  if (startId === targetId) {
    return blockedId !== startId;
  }
  if (startId === blockedId) {
    return false;
  }
  const queue = [startId];
  const seen = new Set<string>([startId]);
  while (queue.length > 0) {
    const current = queue.shift()!;
    for (const child of outgoing.get(current) ?? []) {
      if (child === blockedId || seen.has(child)) {
        continue;
      }
      if (child === targetId) {
        return true;
      }
      seen.add(child);
      queue.push(child);
    }
  }
  return false;
}

function reachableAvoiding(outgoing: Map<string, string[]>, startId: string, blockedId: string): Set<string> {
  const reached = new Set<string>([startId]);
  const queue = [startId];
  while (queue.length > 0) {
    const current = queue.shift()!;
    for (const child of outgoing.get(current) ?? []) {
      if (child !== blockedId && !reached.has(child)) {
        reached.add(child);
        queue.push(child);
      }
    }
  }
  return reached;
}

function postDominates(
  outgoing: Map<string, string[]>,
  exitIds: Set<string>,
  src: string,
  cand: string,
): boolean {
  if (src === cand) {
    return true;
  }
  const avoided = reachableAvoiding(outgoing, src, cand);
  for (const exit of exitIds) {
    if (avoided.has(exit)) {
      return false;
    }
  }
  return canReachAvoiding(outgoing, src, cand);
}

/** Immediate post-dominator of `nodeId` (closest post-dominator on a DAG). */
export function immediatePostDominator(
  outgoing: Map<string, string[]>,
  exitIds: Set<string>,
  nodeId: string,
): string | null {
  if (exitIds.has(nodeId)) {
    return null;
  }
  const strict = [...outgoing.keys()]
    .filter((id) => id !== nodeId && postDominates(outgoing, exitIds, nodeId, id))
    .sort();
  for (const candidate of strict) {
    if (strict.every((other) => other === candidate || canReachAvoiding(outgoing, candidate, other))) {
      return candidate;
    }
  }
  return strict[0] ?? null;
}

function branchRegion(
  outgoing: Map<string, string[]>,
  forkId: string,
  joinId: string,
  entries: string[],
): Set<string> {
  const region = new Set<string>();
  const queue = entries.filter((id) => id !== forkId && id !== joinId);
  while (queue.length > 0) {
    const current = queue.shift()!;
    if (region.has(current) || current === forkId || current === joinId) {
      continue;
    }
    region.add(current);
    queue.push(...(outgoing.get(current) ?? []));
  }
  return region;
}

function guaranteedNodes(
  outgoing: Map<string, string[]>,
  joinId: string,
  entries: string[],
  region: Set<string>,
): Set<string> {
  const guaranteed = new Set<string>();
  for (const nodeId of region) {
    const reaching = entries.filter((entry) => entry === nodeId || canReachAvoiding(outgoing, entry, nodeId));
    if (
      reaching.length > 0 &&
      reaching.every((entry) => !canReachAvoiding(outgoing, entry, joinId, nodeId))
    ) {
      guaranteed.add(nodeId);
    }
  }
  return guaranteed;
}

/** Discover fork -> immediate post-dominator join branch regions (mirrors backend). */
export function discoverParallelRegionsFromIR(ir: WorkflowIR): ParallelRegionInfo[] {
  const { byId, outgoing } = buildMaps(ir.nodes, ir.edges);
  const exitIds = new Set<string>();
  for (const node of ir.nodes) {
    if (node.type === 'end' || (outgoing.get(node.id) ?? []).length === 0) {
      exitIds.add(node.id);
    }
  }
  const regions: ParallelRegionInfo[] = [];
  for (const node of ir.nodes) {
    if (node.type !== 'parallel_fork') {
      continue;
    }
    const joinId = immediatePostDominator(outgoing, exitIds, node.id);
    if (!joinId || byId.get(joinId)?.type !== 'parallel_join') {
      continue;
    }
    const entries = Array.from(
      new Set(ir.edges.filter((e) => e.source === node.id && byId.has(e.target)).map((e) => e.target)),
    );
    const regionNodes = branchRegion(outgoing, node.id, joinId, entries);
    regions.push({
      forkId: node.id,
      joinId,
      entries,
      regionNodes,
      guaranteed: guaranteedNodes(outgoing, joinId, entries, regionNodes),
    });
  }
  return regions;
}

/** Extra branch outputs allowed for a node downstream of a parallel join (B3). */
export function computeParallelMergedUpstream(
  ir: WorkflowIR,
  targetNodeId: string,
  joinDominatesTarget: (joinId: string) => boolean,
): Set<string> {
  const extra = new Set<string>();
  for (const region of discoverParallelRegionsFromIR(ir)) {
    if (region.forkId === targetNodeId || region.joinId === targetNodeId || region.regionNodes.has(targetNodeId)) {
      continue;
    }
    if (joinDominatesTarget(region.joinId)) {
      for (const id of region.guaranteed) {
        if (id !== targetNodeId) {
          extra.add(id);
        }
      }
    }
  }
  return extra;
}
