import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryInspectorPanel } from '../platform/chat/memory-inspector-panel';
import { MemoryCenterPage } from '../platform/memory/memory-center-page';

function makeFetchMock() {
  const reply = (payload: unknown, status = 200) =>
    new Response(JSON.stringify(payload), { status, headers: { 'Content-Type': 'application/json' } });
  return vi.fn(async (input: RequestInfo | URL): Promise<Response> => {
    const url = new URL(typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url, 'http://127.0.0.1:8000');
    const path = decodeURIComponent(url.pathname);
    if (path === '/api/v1/me') return reply({ user_id: 'u_alice', roles: ['editor'], permissions: ['edit', 'run'] });
    if (path.endsWith('/overview')) {
      return reply({
        sessions: [{ thread_id: 'th_a', title: '会话A' }],
        user_ids: ['u_alice'],
        scene_ids: ['场景跳转目标'],
      });
    }
    if (path.includes('/sessions/')) {
      return reply({ thread_id: 'th_a', messages: [], todos: [], interrupts: [], summary: '' });
    }
    if (path.includes('/users/')) {
      return reply({
        user_id: path.split('/').pop(),
        files: [{ path: '/memories/AGENTS.md', key: '/AGENTS.md', content: '来自透视跳转的个人记忆', lines: 1, chars: 10 }],
        count: 1,
      });
    }
    if (path.includes('/scenes/')) {
      return reply({
        scene_id: path.split('/').pop(),
        playbook_markdown: '# 目标场景手册',
        entries: [],
        runs: [],
        inbox: [],
        inbox_stats: {},
        injection: { index_bytes: 10, budget_bytes: 4096 },
      });
    }
    return reply({});
  });
}

beforeEach(() => {
  window.sessionStorage.clear();
  window.location.hash = '';
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.sessionStorage.clear();
  window.location.hash = '';
});

describe('本轮透视跳转记忆中心', () => {
  it('保留原分区 testid 与空态文案，文件按钮跳转并写入 focus', () => {
    const onOpenMemory = vi.fn();
    const { unmount } = render(<MemoryInspectorPanel usage={{ loaded_skills: [], injected_bytes: 0, read_memory_paths: [] }} />);
    expect(screen.getByTestId('pa.inspector.loaded-skills')).toBeTruthy();
    expect(screen.getByTestId('pa.inspector.read-memory').textContent).toContain('本轮未通过 read_file 读取记忆文件');
    unmount();

    render(
      <MemoryInspectorPanel
        usage={{ loaded_skills: ['skill_a'], injected_bytes: 12, read_memory_paths: ['/memories/AGENTS.md'] }}
      />,
    );
    expect(screen.getByTestId('pa.inspector.loaded-skills').textContent).toContain('skill_a');
    fireEvent.click(screen.getByTestId('pa.inspector.open-mem.0'));
    expect(window.location.hash).toBe('#/memory');
    const stored = JSON.parse(window.sessionStorage.getItem('pa.memory.focus') ?? '{}') as Record<string, unknown>;
    expect(stored).toMatchObject({ kind: 'user', id: '', filePath: '/memories/AGENTS.md' });

    onOpenMemory.mockClear();
    cleanup();
    render(
      <MemoryInspectorPanel
        usage={{ loaded_skills: [], injected_bytes: 0, read_memory_paths: ['/memories/a.md'] }}
        onOpenMemory={onOpenMemory}
      />,
    );
    fireEvent.click(screen.getByTestId('pa.inspector.open-mem.0'));
    expect(onOpenMemory).toHaveBeenCalledWith({ kind: 'file', id: '/memories/a.md', filePath: '/memories/a.md' });

    fireEvent.click(screen.getByTestId('pa.inspector.goto-memory'));
    expect(window.location.hash).toBe('#/memory');
  });

  it('MemoryCenterPage 消费 sessionStorage focus 自动定位场景节点', async () => {
    window.sessionStorage.setItem('pa.memory.focus', JSON.stringify({ kind: 'scene', id: '场景跳转目标' }));
    const fetchMock = makeFetchMock();
    vi.stubGlobal('fetch', fetchMock);
    render(<MemoryCenterPage />);
    await screen.findByTestId('pa.mem.view.scene');
    expect(screen.getByText('场景共享记忆 · 场景跳转目标')).toBeTruthy();
    expect(window.sessionStorage.getItem('pa.memory.focus')).toBeNull();
  });

  it('hashchange 监听接收文件跳转并打开当前用户对应文件', async () => {
    const fetchMock = makeFetchMock();
    vi.stubGlobal('fetch', fetchMock);
    render(<MemoryCenterPage />);
    await screen.findByTestId('pa.mem.node.user.u_alice');

    window.sessionStorage.setItem(
      'pa.memory.focus',
      JSON.stringify({ kind: 'file', id: '', filePath: '/memories/AGENTS.md' }),
    );
    window.dispatchEvent(new HashChangeEvent('hashchange'));

    await screen.findByTestId('pa.mem.file-content');
    await waitFor(() => expect(screen.getByTestId('pa.mem.file-content').textContent).toContain('来自透视跳转的个人记忆'));
  });
});
