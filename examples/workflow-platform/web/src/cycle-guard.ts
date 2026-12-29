import { FlowNodeFormData } from '@flowgram.ai/free-layout-editor';
import type {
  FreeLayoutProps,
  WorkflowLineEntity,
  WorkflowLinesManager,
  WorkflowNodeEntity,
  WorkflowPortEntity,
} from '@flowgram.ai/free-layout-editor';
import { parallelRejectReason } from './parallel-guards';
import type { ParallelGuardContext, ParallelGuardLine } from './parallel-guards';

/** `FreeLayoutProps.canAddLine` 的真实签名（见 free-layout-editor dist/index.d.ts）。 */
export type CanAddLineFn = NonNullable<FreeLayoutProps['canAddLine']>;
export type IsErrorLineFn = NonNullable<FreeLayoutProps['isErrorLine']>;
export type IsDisabledPortFn = NonNullable<FreeLayoutProps['isDisabledPort']>;

/** 连线拒绝结果：canAddLine 只能返回 boolean，中文原因通过回调带出。 */
export interface LineRejectInfo {
  fromNodeId: string;
  toNodeId: string;
  reason: string;
}

const ROUTE_NODE_TYPES = new Set(['condition', 'approval']);

function nodeLabel(node: WorkflowNodeEntity): string {
  try {
    const values = node.getData(FlowNodeFormData).formModel.toJSON() as Record<string, unknown>;
    if (typeof values.title === 'string' && values.title.trim()) {
      return values.title;
    }
  } catch {
    // fall back to registry meta title
  }
  const title = node.getNodeMeta<Record<string, unknown>>().title;
  return typeof title === 'string' && title.length > 0 ? title : node.id;
}

function hasNamedPort(port: WorkflowPortEntity): boolean {
  return port.portID !== undefined && port.portID !== null && String(port.portID) !== '';
}

function isRouteNode(node: WorkflowNodeEntity): boolean {
  return ROUTE_NODE_TYPES.has(String(node.flowNodeType));
}

function buildParallelGuardContext(
  rawLines: WorkflowLineEntity[],
  extraNodes: WorkflowNodeEntity[],
): ParallelGuardContext {
  const nodes = new Map<string, WorkflowNodeEntity>();
  for (const node of extraNodes) {
    nodes.set(node.id, node);
  }
  const lines: ParallelGuardLine[] = rawLines.map((line, index) => {
    const fromEntity = line.fromPort?.node ?? (line.from as WorkflowNodeEntity | undefined);
    const toEntity = line.toPort?.node ?? (line.to as WorkflowNodeEntity | undefined);
    if (fromEntity) {
      nodes.set(fromEntity.id, fromEntity);
    }
    if (toEntity) {
      nodes.set(toEntity.id, toEntity);
    }
    const rawPortId = line.fromPort?.portID;
    const sourceHandle =
      rawPortId !== undefined && rawPortId !== null && String(rawPortId) !== ''
        ? String(rawPortId)
        : undefined;
    return {
      id: line.id || `guard_line_${index}`,
      source: fromEntity?.id ?? '',
      target: toEntity?.id ?? '',
      ...(sourceHandle !== undefined ? { sourceHandle } : {}),
    };
  });
  const nodeTypes = new Map<string, string>();
  const nodeLabels = new Map<string, string>();
  for (const [id, entity] of nodes) {
    nodeTypes.set(id, String(entity.flowNodeType));
    nodeLabels.set(id, nodeLabel(entity));
  }
  return { lines, nodeTypes, nodeLabels };
}

/** 在现有线条构成的有向图上做 BFS，返回 fromId → toId 的路径（含两端）。 */
function findNodePath(
  lines: WorkflowLineEntity[],
  fromId: string,
  toId: string,
): string[] | undefined {
  const adjacency = new Map<string, string[]>();
  for (const line of lines) {
    const from = line.fromPort?.node.id ?? line.from?.id;
    const to = line.toPort?.node.id ?? line.to?.id;
    if (from === undefined || to === undefined) {
      continue;
    }
    const targets = adjacency.get(from);
    if (targets) {
      targets.push(to);
    } else {
      adjacency.set(from, [to]);
    }
  }
  const queue: string[][] = [[fromId]];
  const visited = new Set<string>([fromId]);
  while (queue.length > 0) {
    const path = queue.shift() as string[];
    const current = path[path.length - 1] as string;
    if (current === toId) {
      return path;
    }
    for (const next of adjacency.get(current) ?? []) {
      if (!visited.has(next)) {
        visited.add(next);
        queue.push([...path, next]);
      }
    }
  }
  return undefined;
}

function pathLabels(
  document: { getNodeById(id: string): WorkflowNodeEntity | undefined },
  path: string[],
): string {
  return path
    .map((id) => {
      const node = document.getNodeById(id);
      return node ? nodeLabel(node) : id;
    })
    .join(' → ');
}

function isConditionOrApprovalOccupied(
  linesManager: WorkflowLinesManager,
  fromNode: WorkflowNodeEntity,
  fromPort: WorkflowPortEntity,
): boolean {
  return linesManager.getAllLines().some((line) => {
    const existingFrom = line.fromPort;
    if (existingFrom?.id === fromPort.id) {
      return true;
    }
    return (
      (line.from?.id ?? line.fromPort?.node.id) === fromNode.id &&
      String(existingFrom?.portID ?? '') === String(fromPort.portID)
    );
  });
}

/**
 * 防环 + 端口/作用域守卫：返回中文拒绝原因；允许时返回 undefined。
 *
 * 规则：
 * 1. 自环、端口方向非法、start 入边、end 出边拒绝；
 * 2. 条件/审批/并行开始必须从命名输出端口出线，条件与审批分支端口只能连一条线；
 * 3. `parallel_fork` 出度分支端口不重复、不直连 end/join 绕过并行分支；`parallel_join` 不跨 fork 收边；
 *    开放并行分支内节点不得绕过汇合直接连 `end` 或汇合后的下游节点；
 * 4. 若目标节点沿现有出边已能到达源节点，则新增连线会成环，拒绝。
 */
export function checkCanAddLine(
  linesManager: WorkflowLinesManager,
  getNodeById: (id: string) => WorkflowNodeEntity | undefined,
  fromPort: WorkflowPortEntity,
  toPort: WorkflowPortEntity,
): string | undefined {
  const fromNode = fromPort.node;
  const toNode = toPort.node;
  if (fromNode.id === toNode.id) {
    return `不允许把节点连到自身：「${nodeLabel(fromNode)}」`;
  }
  if (fromPort.portType !== 'output') {
    return `端口方向非法：连线起点必须是输出端口，不能从「${nodeLabel(fromNode)}」的输入端口拉线`;
  }
  if (toPort.portType !== 'input') {
    return `端口方向非法：连线终点必须是输入端口，不能连到「${nodeLabel(toNode)}」的输出端口`;
  }
  if (toNode.getNodeMeta().isStart === true) {
    return `开始节点「${nodeLabel(toNode)}」不能有入边`;
  }
  if (fromNode.getNodeMeta().isNodeEnd === true) {
    return `结束节点「${nodeLabel(fromNode)}」不能有出边`;
  }
  if (isRouteNode(fromNode) && !hasNamedPort(fromPort)) {
    return `条件/审批路由节点「${nodeLabel(fromNode)}」必须从命名输出端口（分支端口）出线，不能绕过端口直接连线`;
  }
  if (
    fromNode.flowNodeType === 'approval' &&
    String(fromPort.portID) !== 'approve' &&
    String(fromPort.portID) !== 'reject'
  ) {
    return `审批节点「${nodeLabel(fromNode)}」只能从通过 (approve) 或驳回 (reject) 两个端口出线`;
  }
  if ((fromNode.flowNodeType === 'condition' || fromNode.flowNodeType === 'approval') && hasNamedPort(fromPort)) {
    if (isConditionOrApprovalOccupied(linesManager, fromNode, fromPort)) {
      const kindLabel = fromNode.flowNodeType === 'approval' ? '审批节点' : '条件分支';
      return `${kindLabel}「${nodeLabel(fromNode)}」的端口「${String(fromPort.portID)}」已经连接了下游，每个端口只能连一条线，请换其他端口或先删除原连线`;
    }
  }
  const lines = linesManager.getAllLines();
  const path = findNodePath(lines, toNode.id, fromNode.id);
  if (path) {
    if (fromNode.flowNodeType === 'approval' && String(fromPort.portID) === 'reject') {
      return `审批驳回线不能连回上游形成死循环（会形成环）: ${pathLabels({ getNodeById }, path)} 之后再连「${nodeLabel(fromNode)}」→「${nodeLabel(toNode)}」将成环，请把驳回连到结束/通知节点`;
    }
    return `会形成环，已拒绝：${pathLabels({ getNodeById }, path)} 之后再连「${nodeLabel(fromNode)}」→「${nodeLabel(toNode)}」将成环`;
  }
  const portId = hasNamedPort(fromPort) ? String(fromPort.portID) : undefined;
  const guardCtx = buildParallelGuardContext(lines, [fromNode, toNode]);
  return parallelRejectReason(fromNode.id, toNode.id, portId, guardCtx);
}

/** 已存在连线是否属于非法/错误连线（用于 `isErrorLine` 标红，不会把自身误判为重复）。 */
export function isErrorLineEntity(
  line: WorkflowLineEntity,
  linesManager: WorkflowLinesManager,
): boolean {
  const fromPort = line.fromPort;
  const toPort = line.toPort;
  if (!fromPort || !toPort) {
    return true;
  }
  if (fromPort.portType !== 'output' || toPort.portType !== 'input') {
    return true;
  }
  const fromNode = fromPort.node;
  const toNode = toPort.node;
  if (fromNode.id === toNode.id) {
    return true;
  }
  if (toNode.getNodeMeta().isStart === true || fromNode.getNodeMeta().isNodeEnd === true) {
    return true;
  }
  if (isRouteNode(fromNode) && !hasNamedPort(fromPort)) {
    return true;
  }
  if (fromNode.flowNodeType === 'approval' && String(fromPort.portID) !== 'approve' && String(fromPort.portID) !== 'reject') {
    return true;
  }
  if ((fromNode.flowNodeType === 'condition' || fromNode.flowNodeType === 'approval') && hasNamedPort(fromPort)) {
    const sameHandleCount = linesManager
      .getAllLines()
      .filter((other) => other.id !== line.id && other.fromPort?.id === fromPort.id).length;
    if (sameHandleCount > 0) {
      return true;
    }
  }
  const others = linesManager.getAllLines().filter((other) => other.id !== line.id);
  if (findNodePath(others, toNode.id, fromNode.id) !== undefined) {
    return true;
  }
  const portId = hasNamedPort(fromPort) ? String(fromPort.portID) : undefined;
  const guardCtx = buildParallelGuardContext(linesManager.getAllLines(), [fromNode, toNode]);
  return parallelRejectReason(fromNode.id, toNode.id, portId, guardCtx, line.id) !== undefined;
}

/** `FreeLayoutProps.isErrorLine` 实现：把非法端口绕过、错误方向、非法并行连线与回边标红。 */
export const freeLayoutIsErrorLine: IsErrorLineFn = (_ctx, fromPort, toPort, lines) => {
  if (fromPort.portType !== 'output') {
    return true;
  }
  if (!toPort) {
    return false;
  }
  const matched = lines.getLine({
    from: fromPort.node.id,
    to: toPort.node.id,
    fromPort: fromPort.portID,
    toPort: toPort.portID,
  });
  if (matched) {
    return isErrorLineEntity(matched, lines);
  }
  if (toPort.portType !== 'input') {
    return true;
  }
  const fromNode = fromPort.node;
  const toNode = toPort.node;
  if (
    toNode.getNodeMeta().isStart === true ||
    fromNode.getNodeMeta().isNodeEnd === true ||
    (isRouteNode(fromNode) && !hasNamedPort(fromPort))
  ) {
    return true;
  }
  const portId = hasNamedPort(fromPort) ? String(fromPort.portID) : undefined;
  const guardCtx = buildParallelGuardContext(lines.getAllLines(), [fromNode, toNode]);
  return parallelRejectReason(fromNode.id, toNode.id, portId, guardCtx) !== undefined;
};

/** `FreeLayoutProps.isDisabledPort` 实现：禁用首尾不可用端口与路由未命名输出端口（并行命名端口开放）。 */
export const freeLayoutIsDisabledPort: IsDisabledPortFn = (_ctx, port) => {
  const meta = port.node.getNodeMeta();
  if (port.portType === 'input' && meta.isStart === true) {
    return true;
  }
  if (port.portType === 'output' && meta.isNodeEnd === true) {
    return true;
  }
  if (port.portType === 'output' && isRouteNode(port.node) && !hasNamedPort(port)) {
    return true;
  }
  if (port.portType === 'output' && port.node.flowNodeType === 'parallel_fork' && !hasNamedPort(port)) {
    return true;
  }
  return false;
};

/**
 * 生成 `FreeLayoutProps.canAddLine` 实现：防环与端口守卫，拒绝时把中文原因交给
 * onReject（canAddLine 返回值只有 boolean，无法携带原因文本）。
 */
export function createCycleGuardCanAddLine(
  onReject: (info: LineRejectInfo) => void,
): CanAddLineFn {
  return (ctx, fromPort, toPort) => {
    const reason = checkCanAddLine(
      ctx.document.linesManager,
      (id) => ctx.document.getNode(id),
      fromPort,
      toPort,
    );
    if (reason === undefined) {
      return true;
    }
    onReject({ fromNodeId: fromPort.node.id, toNodeId: toPort.node.id, reason });
    return false;
  };
}
