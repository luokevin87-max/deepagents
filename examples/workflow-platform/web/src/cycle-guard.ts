import type {
  FreeLayoutProps,
  WorkflowLineEntity,
  WorkflowLinesManager,
  WorkflowNodeEntity,
  WorkflowPortEntity,
} from '@flowgram.ai/free-layout-editor';

/** `FreeLayoutProps.canAddLine` 的真实签名（见 free-layout-editor dist/index.d.ts）。 */
export type CanAddLineFn = NonNullable<FreeLayoutProps['canAddLine']>;

/** 连线拒绝结果：canAddLine 只能返回 boolean，中文原因通过回调带出。 */
export interface LineRejectInfo {
  fromNodeId: string;
  toNodeId: string;
  reason: string;
}

function nodeLabel(node: WorkflowNodeEntity): string {
  const title = node.getNodeMeta<Record<string, unknown>>().title;
  return typeof title === 'string' && title.length > 0 ? title : node.id;
}

/** 在现有线条构成的有向图上做 BFS，返回 fromId → toId 的路径（含两端）。 */
function findNodePath(
  lines: WorkflowLineEntity[],
  fromId: string,
  toId: string,
): string[] | undefined {
  const adjacency = new Map<string, string[]>();
  for (const line of lines) {
    const from = line.fromPort?.node.id;
    const to = line.toPort?.node.id;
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

/**
 * 防环 + 首尾节点约束检查，返回中文拒绝原因；允许时返回 undefined。
 *
 * 规则：
 * 1. 自环（源节点 === 目标节点）拒绝；
 * 2. 开始节点（meta.isStart）不能有入边；
 * 3. 结束节点（meta.isNodeEnd）不能有出边；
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
  if (toNode.getNodeMeta().isStart === true) {
    return `开始节点「${nodeLabel(toNode)}」不能有入边`;
  }
  if (fromNode.getNodeMeta().isNodeEnd === true) {
    return `结束节点「${nodeLabel(fromNode)}」不能有出边`;
  }
  const path = findNodePath(linesManager.getAllLines(), toNode.id, fromNode.id);
  if (path) {
    return `会形成环，已拒绝：${pathLabels({ getNodeById }, path)} 之后再连「${nodeLabel(fromNode)}」→「${nodeLabel(toNode)}」将成环`;
  }
  return undefined;
}

/**
 * 生成 `FreeLayoutProps.canAddLine` 实现：防环检查，拒绝时把中文原因交给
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
