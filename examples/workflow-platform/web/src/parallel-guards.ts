export interface ParallelGuardLine {
  id: string;
  source: string;
  target: string;
  sourceHandle?: string;
}

export interface ParallelGuardContext {
  lines: ParallelGuardLine[];
  nodeTypes: Map<string, string>;
  nodeLabels: Map<string, string>;
}

function labelOf(ctx: ParallelGuardContext, nodeId: string): string {
  return ctx.nodeLabels.get(nodeId) ?? nodeId;
}

/** Nearest upstream nodes of `stopType` (does not traverse through another node of `stopType`). */
export function nearestUpstreamOfType(
  nodeId: string,
  stopType: string,
  ctx: ParallelGuardContext,
): Set<string> {
  const result = new Set<string>();
  const visited = new Set<string>([nodeId]);
  const queue: string[] = [];
  for (const line of ctx.lines) {
    if (line.target === nodeId && !visited.has(line.source)) {
      visited.add(line.source);
      queue.push(line.source);
    }
  }
  while (queue.length > 0) {
    const current = queue.shift()!;
    if (ctx.nodeTypes.get(current) === stopType) {
      result.add(current);
      continue;
    }
    for (const line of ctx.lines) {
      if (line.target === current && !visited.has(line.source)) {
        visited.add(line.source);
        queue.push(line.source);
      }
    }
  }
  return result;
}

/** All upstream nodes of `stopType` (traverses through joins/forks). */
function allUpstreamOfType(nodeId: string, stopType: string, ctx: ParallelGuardContext): Set<string> {
  const result = new Set<string>();
  const visited = new Set<string>([nodeId]);
  const queue = [nodeId];
  while (queue.length > 0) {
    const current = queue.shift()!;
    for (const line of ctx.lines) {
      if (line.target !== current || visited.has(line.source)) {
        continue;
      }
      visited.add(line.source);
      queue.push(line.source);
      if (ctx.nodeTypes.get(line.source) === stopType) {
        result.add(line.source);
      }
    }
  }
  return result;
}

function intersects(a: Set<string>, b: Set<string>): boolean {
  for (const item of a) {
    if (b.has(item)) {
      return true;
    }
  }
  return false;
}

function isOpenBranchNode(nodeId: string, ctx: ParallelGuardContext): Set<string> {
  const type = ctx.nodeTypes.get(nodeId) ?? '';
  if (type === 'parallel_fork' || type === 'parallel_join') {
    return new Set();
  }
  if (nearestUpstreamOfType(nodeId, 'parallel_join', ctx).size > 0) {
    return new Set();
  }
  return nearestUpstreamOfType(nodeId, 'parallel_fork', ctx);
}

function forkOutgoingReason(
  fromId: string,
  toId: string,
  sourceHandle: string | undefined,
  ctx: ParallelGuardContext,
  excludeLineId?: string,
): string | undefined {
  const fromLabel = labelOf(ctx, fromId);
  if (!sourceHandle) {
    return `并行开始节点「${fromLabel}」必须从命名分支端口(branch_1、branch_2 等)出线,不能绕过端口直接连线`;
  }
  const targetType = ctx.nodeTypes.get(toId) ?? '';
  if (targetType === 'end') {
    return `并行开始「${fromLabel}」的分支不能直接连到结束节点「${labelOf(ctx, toId)}」绕过并行汇合,请先连到分支内部节点再汇入 parallel_join`;
  }
  if (targetType === 'parallel_join') {
    return `并行开始「${fromLabel}」不能直接连到并行汇合「${labelOf(ctx, toId)}」绕过并行分支,请经分支节点执行后再连入汇合`;
  }
  if (targetType === 'parallel_fork') {
    return `并行开始「${fromLabel}」的分支不能直接连到另一个并行开始节点形成嵌套/交叉并行,请拆分为独立并行区域`;
  }
  const occupied = ctx.lines.some(
    (line) =>
      line.id !== excludeLineId &&
      line.source === fromId &&
      line.sourceHandle === sourceHandle,
  );
  if (occupied) {
    return `并行开始「${fromLabel}」的分支端口「${sourceHandle}」已经连接了下游,每个端口只能连一条线,请换其他分支端口或先删除原连线`;
  }
  return undefined;
}

function joinIncomingReason(
  fromId: string,
  toId: string,
  ctx: ParallelGuardContext,
  excludeLineId?: string,
): string | undefined {
  const fromType = ctx.nodeTypes.get(fromId) ?? '';
  const fromLabel = labelOf(ctx, fromId);
  if (fromType === 'parallel_fork' || fromType === 'parallel_join' || fromType === 'start') {
    return `并行汇合「${labelOf(ctx, toId)}」的入边必须来自同一并行开始的分支内部节点,不能从「${fromLabel}」直接连入`;
  }
  const fromForks = nearestUpstreamOfType(fromId, 'parallel_fork', ctx);
  const existingForks = new Set<string>();
  for (const line of ctx.lines) {
    if (line.target === toId && line.id !== excludeLineId) {
      for (const forkId of nearestUpstreamOfType(line.source, 'parallel_fork', ctx)) {
        existingForks.add(forkId);
      }
    }
  }
  if (fromForks.size > 0 && existingForks.size > 0 && !intersects(fromForks, existingForks)) {
    return `并行汇合「${labelOf(ctx, toId)}」只能接收同一个并行开始的分支入边,不能混入其他并行区域节点「${fromLabel}」的连线`;
  }
  return undefined;
}

/** Chinese reason rejecting an invalid parallel connection, or `undefined` when allowed. */
export function parallelRejectReason(
  fromId: string,
  toId: string,
  sourceHandle: string | undefined,
  ctx: ParallelGuardContext,
  excludeLineId?: string,
): string | undefined {
  const fromType = ctx.nodeTypes.get(fromId) ?? '';
  const toType = ctx.nodeTypes.get(toId) ?? '';
  if (fromType === 'parallel_fork') {
    const reason = forkOutgoingReason(fromId, toId, sourceHandle, ctx, excludeLineId);
    if (reason !== undefined) {
      return reason;
    }
  }
  if (toType === 'parallel_join') {
    const reason = joinIncomingReason(fromId, toId, ctx, excludeLineId);
    if (reason !== undefined) {
      return reason;
    }
  }
  const openForks = isOpenBranchNode(fromId, ctx);
  if (openForks.size === 0 || toId === fromId) {
    return undefined;
  }
  if (toType === 'end' || toType === 'parallel_fork') {
    return `并行分支内的节点「${labelOf(ctx, fromId)}」不能绕过并行汇合直接连到「${labelOf(ctx, toId)}」,请先连入同一 parallel_join`;
  }
  for (const joinId of allUpstreamOfType(toId, 'parallel_join', ctx)) {
    const joinForks = nearestUpstreamOfType(joinId, 'parallel_fork', ctx);
    if (intersects(openForks, joinForks)) {
      return `并行分支内的节点「${labelOf(ctx, fromId)}」不能绕过并行汇合「${labelOf(ctx, joinId)}」直接连到汇合后的下游「${labelOf(ctx, toId)}」,请先汇入 parallel_join`;
    }
  }
  return undefined;
}
