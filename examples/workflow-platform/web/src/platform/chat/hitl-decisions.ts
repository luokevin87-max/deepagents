export type DecisionType = 'approve' | 'edit' | 'reject' | 'respond';

export interface HitlActionRequest {
  name: string;
  args?: Record<string, unknown>;
  description?: string;
}

export interface HitlReviewConfig {
  action_name?: string;
  allowed_decisions?: DecisionType[];
}

export interface ApprovalFormChoice {
  selected: DecisionType | null;
  editedArgsText?: string;
  message?: string;
}

export const ALL_DECISION_TYPES: DecisionType[] = ['approve', 'edit', 'reject', 'respond'];

export const DECISION_LABELS_ZH: Record<DecisionType, string> = {
  approve: '通过',
  edit: '修改参数后通过',
  reject: '驳回',
  respond: '直接回复',
};

const DECISION_STATUS_ZH: Record<string, string> = {
  approved: '已通过',
  rejected: '已驳回',
  resolved: '已处理',
  cancelled: '已取消',
  failed: '处理失败',
  resuming: '恢复执行中',
  pending: '待处理',
};

export function approvalStatusLabelZh(status: string | undefined): string {
  return DECISION_STATUS_ZH[status ?? ''] ?? status ?? '未知';
}

export function isDecisionType(value: unknown): value is DecisionType {
  return typeof value === 'string' && (ALL_DECISION_TYPES as string[]).includes(value);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value);
}

export function resolveAllowedDecisions(reviewConfig: HitlReviewConfig | undefined, actionName: string): DecisionType[] {
  if (!reviewConfig || !Array.isArray(reviewConfig.allowed_decisions)) return [...ALL_DECISION_TYPES];
  if (reviewConfig.action_name && reviewConfig.action_name !== actionName) return [...ALL_DECISION_TYPES];
  const filtered = reviewConfig.allowed_decisions.filter(isDecisionType);
  return filtered.length > 0 ? filtered : [...ALL_DECISION_TYPES];
}

export function resolveActionAllowed(
  reviewConfigs: HitlReviewConfig[] | undefined,
  index: number,
  actionName: string,
): DecisionType[] {
  if (!Array.isArray(reviewConfigs) || reviewConfigs.length === 0) return [...ALL_DECISION_TYPES];
  const validConfigs = reviewConfigs.filter((c): c is HitlReviewConfig => Boolean(c) && typeof c === 'object');
  if (validConfigs.length === 0) return [...ALL_DECISION_TYPES];
  let chosen: HitlReviewConfig | undefined;
  const candidate = index < validConfigs.length ? validConfigs[index] : undefined;
  if (candidate && (!candidate.action_name || candidate.action_name === actionName)) {
    chosen = candidate;
  }
  if (!chosen) {
    chosen = validConfigs.find((c) => c.action_name === actionName);
  }
  return resolveAllowedDecisions(chosen, actionName);
}

function normalizeAction(action: HitlActionRequest | undefined): HitlActionRequest {
  const safe = action ?? { name: '' };
  return {
    name: typeof safe.name === 'string' && safe.name ? safe.name : '未命名工具',
    ...(isRecord(safe.args) ? { args: safe.args } : { args: {} }),
    ...(typeof safe.description === 'string' ? { description: safe.description } : {}),
  };
}

export type InterruptDecisionBuildResult =
  | { ok: true; decisions: Array<Record<string, unknown>> }
  | { ok: false; messageZh: string };

function buildOneDecision(action: HitlActionRequest, choice: ApprovalFormChoice | undefined, allowed: DecisionType[], index: number): InterruptDecisionBuildResult {
  const label = `第 ${index + 1} 个动作「${action.name}」`;
  const dtype = choice?.selected;
  if (!dtype || !isDecisionType(dtype)) {
    return { ok: false, messageZh: `${label} 尚未选择审批操作` };
  }
  if (!allowed.includes(dtype)) {
    return { ok: false, messageZh: `${label} 不支持「${DECISION_LABELS_ZH[dtype]}」操作` };
  }
  if (dtype === 'approve') return { ok: true, decisions: [{ type: 'approve' }] };
  if (dtype === 'edit') {
    const rawText = typeof choice?.editedArgsText === 'string' ? choice.editedArgsText : JSON.stringify(action.args ?? {}, null, 2);
    let parsed: unknown;
    try {
      parsed = JSON.parse(rawText);
    } catch (err) {
      const reason = err instanceof Error ? err.message : String(err);
      return { ok: false, messageZh: `${label} 的参数 JSON 格式错误: ${reason}` };
    }
    if (!isRecord(parsed)) {
      return { ok: false, messageZh: `${label} 的参数必须是 JSON 对象（不能是数组、字符串或数字）` };
    }
    return { ok: true, decisions: [{ type: 'edit', edited_action: { name: action.name, args: parsed } }] };
  }
  const message = typeof choice?.message === 'string' ? choice.message : '';
  if (!message.trim()) {
    return { ok: false, messageZh: `${label} 选择「${DECISION_LABELS_ZH[dtype]}」时必须填写非空说明意见` };
  }
  return { ok: true, decisions: [{ type: dtype, message }] };
}

export function buildInterruptDecisions(
  actions: HitlActionRequest[],
  reviewConfigs: HitlReviewConfig[],
  perActionChoices: ApprovalFormChoice[],
): InterruptDecisionBuildResult {
  if (!Array.isArray(actions) || actions.length === 0) {
    return { ok: false, messageZh: '当前中断没有可审批的动作请求' };
  }
  if (!Array.isArray(perActionChoices) || perActionChoices.length !== actions.length) {
    return { ok: false, messageZh: `决策数量必须与动作数量 (${actions.length}) 一致` };
  }
  const decisions: Array<Record<string, unknown>> = [];
  for (let i = 0; i < actions.length; i += 1) {
    const action = normalizeAction(actions[i]);
    const allowed = resolveActionAllowed(reviewConfigs, i, action.name);
    const built = buildOneDecision(action, perActionChoices[i], allowed, i);
    if (!built.ok) return built;
    decisions.push(built.decisions[0]);
  }
  return { ok: true, decisions };
}

export function buildDecisionsForActions(
  actions: HitlActionRequest[],
  reviewConfigs: HitlReviewConfig[],
  choice: ApprovalFormChoice,
): InterruptDecisionBuildResult {
  if (!Array.isArray(actions) || actions.length === 0) {
    return { ok: false, messageZh: '当前中断没有可审批的动作请求' };
  }
  return buildInterruptDecisions(actions, reviewConfigs, actions.map(() => choice));
}

export type HitlCardDecisionInput =
  | {
      lgInterruptId: string;
      actions: HitlActionRequest[];
      reviewConfigs?: HitlReviewConfig[];
      perActionChoices?: ApprovalFormChoice[];
      choice?: ApprovalFormChoice;
    }
  | {
      lgInterruptId: string;
      decisions: Array<Record<string, unknown>>;
    };

export function buildResumeDecisionsMap(
  items: HitlCardDecisionInput[],
): { ok: true; map: Record<string, Array<Record<string, unknown>>> } | { ok: false; messageZh: string } {
  if (!Array.isArray(items) || items.length === 0) {
    return { ok: false, messageZh: '没有可提交的审批中断决策' };
  }
  const map: Record<string, Array<Record<string, unknown>>> = {};
  for (const item of items) {
    const lid = typeof item?.lgInterruptId === 'string' ? item.lgInterruptId.trim() : '';
    if (!lid) return { ok: false, messageZh: '审批中断缺少有效的中断 ID' };
    if (Object.prototype.hasOwnProperty.call(map, lid)) {
      return { ok: false, messageZh: `重复提交同一个中断的决策: ${lid}` };
    }
    if ('decisions' in item) {
      if (!Array.isArray(item.decisions) || item.decisions.length === 0) {
        return { ok: false, messageZh: `中断 ${lid} 的决策列表为空` };
      }
      map[lid] = item.decisions.map((d) => ({ ...(d ?? {}) }));
      continue;
    }
    const actions = Array.isArray(item.actions) ? item.actions : [];
    let choices: ApprovalFormChoice[] | undefined = item.perActionChoices;
    if (!choices && item.choice) {
      choices = actions.map(() => item.choice as ApprovalFormChoice);
    }
    if (!choices) {
      return { ok: false, messageZh: `中断 ${lid} 缺少审批选择` };
    }
    const built = buildInterruptDecisions(actions, item.reviewConfigs ?? [], choices);
    if (!built.ok) return { ok: false, messageZh: `中断 ${lid.slice(0, 8)}: ${built.messageZh}` };
    map[lid] = built.decisions;
  }
  return { ok: true, map };
}
