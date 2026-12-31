import type { MemoryFocusTarget } from './memory-types';

export type { MemoryFocusTarget };

export type SelectionKind = 'session' | 'user' | 'scene';

export interface MemorySelection {
  kind: SelectionKind;
  id: string;
}

export function asText(value: unknown, fallback = ''): string {
  if (value === null || value === undefined) return fallback;
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  try {
    return JSON.stringify(value) ?? fallback;
  } catch {
    return String(value);
  }
}

export function recordOf(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

export function statusMeta(status: unknown): { label: string; className: string } {
  const raw = String(status ?? 'active');
  if (raw === 'suspect') return { label: '存疑', className: 'pa-mem-status-suspect' };
  if (raw === 'stale') return { label: '过期', className: 'pa-mem-status-stale' };
  if (raw === 'active') return { label: '有效', className: 'pa-mem-status-active' };
  return { label: raw || '有效', className: 'pa-mem-status-active' };
}

export function todoMeta(status: unknown): { label: string; mark: string } {
  const raw = String(status ?? 'pending');
  if (raw === 'completed') return { label: '已完成', mark: '✓' };
  if (raw === 'in_progress') return { label: '进行中', mark: '○' };
  return { label: '待办', mark: '○' };
}

export function historyText(item: unknown): string {
  const rec = recordOf(item);
  if (Object.keys(rec).length === 0) return asText(item);
  const reason = rec.reason !== undefined ? asText(rec.reason) : '';
  const content = rec.content !== undefined ? asText(rec.content) : asText(rec.new_content);
  const at = asText(rec.created_at ?? rec.at ?? rec.timestamp);
  return [reason && `原因：${reason}`, content && `内容：${content}`, at].filter(Boolean).join(' · ') || asText(item);
}

export function runIdOf(run: unknown, index: number): string {
  const rec = recordOf(run);
  const id = rec.run_id ?? rec.id ?? rec.case_id;
  return id !== undefined && id !== null && String(id) !== '' ? String(id) : `run-${index}`;
}

export function receiptRefs(runs: unknown[] | undefined): string[] {
  if (!Array.isArray(runs) || runs.length === 0) return [];
  return runs.map((item, idx) => {
    if (typeof item === 'string' || typeof item === 'number') return String(item);
    const rec = recordOf(item);
    return asText(rec.run_id ?? rec.id ?? rec.receipt_id ?? item, `引用-${idx + 1}`);
  });
}

export function parseFocusTarget(raw: string | null): MemoryFocusTarget | null {
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw) as Partial<MemoryFocusTarget> | null;
    if (!parsed || typeof parsed !== 'object') return null;
    if (parsed.kind !== 'scene' && parsed.kind !== 'session' && parsed.kind !== 'user' && parsed.kind !== 'file') {
      return null;
    }
    return {
      kind: parsed.kind,
      id: typeof parsed.id === 'string' ? parsed.id : '',
      filePath: typeof parsed.filePath === 'string' ? parsed.filePath : undefined,
    };
  } catch {
    return null;
  }
}
