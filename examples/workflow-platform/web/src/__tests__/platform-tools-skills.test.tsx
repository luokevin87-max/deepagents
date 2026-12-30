import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { ToolsSkillsPage } from '../platform/tools-skills/tools-skills-page';

interface CallLog {
  url: string;
  method: string;
  body: Record<string, unknown> | null;
}

const BUILTIN = {
  tool_id: 'contract_risk_check',
  version: 1,
  kind: 'builtin',
  origin: 'builtin',
  name: '合同条款风险筛查',
  description: '合同条款风险筛查',
  input_schema: { type: 'object', properties: { contract_no: { type: 'string' } }, required: ['contract_no'] },
  credential_ref: '',
};

const HTTP_TOOL = {
  tool_id: 'weather_http',
  version: 2,
  kind: 'http',
  origin: 'http',
  name: '天气 HTTP 工具',
  description: '查询天气',
  input_schema: { type: 'object', properties: { city: { type: 'string' } }, required: ['city'] },
  credential_ref: 'env:MY_TOKEN',
  available_versions: [2, 1],
  spec: { method: 'GET', url: 'https://api.example.test/weather', timeout_seconds: 10 },
};

const SKILL_ITEM = {
  skill_id: 'sk_contract',
  version: 2,
  name: 'contract-review',
  description: '合同审查技能',
  files: { 'SKILL.md': '---\nname: contract-review\ndescription: 合同审查技能\n---\n' },
  sha256: 'abc',
  available_versions: [2, 1],
};

function makeFetchMock(handler?: (call: CallLog) => { status: number; body: unknown } | undefined) {
  const calls: CallLog[] = [];
  const fetchMock: typeof fetch = async (input, init) => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
    const method = (init?.method ?? 'GET').toUpperCase();
    const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : null;
    const call = { url, method, body };
    calls.push(call);
    const u = new URL(url, 'http://127.0.0.1:8000');
    if (u.pathname === '/api/v1/me') {
      return new Response(JSON.stringify({ user_id: 'local', roles: ['admin'], permissions: ['edit', 'run', 'publish'] }), { status: 200 });
    }
    const custom = handler?.(call);
    if (custom) return new Response(JSON.stringify(custom.body), { status: custom.status });
    if (u.pathname === '/api/v1/agent-tools' && method === 'GET') {
      return new Response(JSON.stringify({ tools: [BUILTIN, HTTP_TOOL] }), { status: 200 });
    }
    if (u.pathname === '/api/v1/agent-skills' && method === 'GET') {
      return new Response(JSON.stringify({ skills: [SKILL_ITEM] }), { status: 200 });
    }
    return new Response(JSON.stringify({ detail: '未模拟的路径 ' + u.pathname }), { status: 404 });
  };
  return { fetchMock, calls };
}

function defaultSkillPost(call: CallLog): { status: number; body: unknown } | undefined {
  if (call.method !== 'POST' || !call.url.includes('/api/v1/agent-skills')) return undefined;
  const files = (call.body?.files ?? {}) as Record<string, string>;
  const m = (files['SKILL.md'] ?? '').match(/name:\s*(\S+)/);
  return {
    status: 200,
    body: {
      skill_id: call.body?.skill_id || (m ? m[1] : 'my-skill'),
      version: 1,
      name: m ? m[1] : 'my-skill',
      description: '示例技能描述',
      files,
      sha256: 'sha1',
    },
  };
}

afterEach(() => {
  cleanup();
});

describe('工具与技能中心前端', () => {
  it('默认工具标签展示内置与 HTTP 工具且无发票工具，切换技能标签展示技能卡片', async () => {
    const { fetchMock } = makeFetchMock();
    render(<ToolsSkillsPage authFetch={fetchMock} permissions={['edit', 'run']} />);
    await waitFor(() => expect(screen.getByText('合同条款风险筛查')).toBeTruthy());
    expect(screen.getByTestId('pa.view.tools-skills')).toBeTruthy();
    expect(screen.getByText('天气 HTTP 工具')).toBeTruthy();
    expect(screen.queryByText(/invoice/i)).toBeNull();
    expect(screen.getByText('env:MY_TOKEN')).toBeTruthy();

    fireEvent.click(screen.getByTestId('pa.ts.tab.skills'));
    await waitFor(() => expect(screen.getByText('contract-review')).toBeTruthy());
    expect(screen.getByTestId('pa.ts.tab.skills').getAttribute('aria-selected')).toBe('true');
  });

  it('HTTP 工具表单凭据格式即时校验拦截提交、422 字段级错误与成功后列表刷新', async () => {
    let postCount = 0;
    let shouldFail = false;
    const { fetchMock, calls } = makeFetchMock((call) => {
      if (call.method === 'POST' && call.url.endsWith('/api/v1/agent-tools')) {
        postCount += 1;
        if (shouldFail) {
          return {
            status: 422,
            body: { message_zh: '工具配置校验失败', issues: [{ field: 'url', message_zh: '拒绝云元数据地址' }] },
          };
        }
        return { status: 200, body: { ...HTTP_TOOL, tool_id: 'env_tool', name: '新登记工具', version: 1 } };
      }
      if (shouldFail === false && postCount > 0 && call.url.endsWith('/api/v1/agent-tools') && call.method === 'GET') {
        return { status: 200, body: { tools: [BUILTIN, { ...HTTP_TOOL, tool_id: 'env_tool', name: '新登记工具', version: 1 }] } };
      }
      return undefined;
    });
    render(<ToolsSkillsPage authFetch={fetchMock} permissions={['edit', 'run']} />);
    await screen.findByText('天气 HTTP 工具');

    fireEvent.click(screen.getByTestId('pa.tools.create'));
    const credInput = screen.getByTestId('pa.tools.form.credential-ref');
    fireEvent.change(credInput, { target: { value: 'bad-value' } });
    expect(screen.getByTestId('pa.tools.credential-hint').textContent).toContain('格式须为空或 env:VAR_NAME');
    fireEvent.click(screen.getByTestId('pa.tools.form.submit'));
    expect(postCount).toBe(0);
    expect(calls.some((c) => c.method === 'POST' && c.url.endsWith('/api/v1/agent-tools'))).toBe(false);

    fireEvent.change(credInput, { target: { value: 'env:MY_TOKEN' } });
    expect(screen.getByTestId('pa.tools.credential-hint').textContent).toContain('仅保存环境变量引用');
    fireEvent.change(screen.getByTestId('pa.tools.form.url'), { target: { value: 'http://169.254.169.254/latest' } });

    shouldFail = true;
    fireEvent.click(screen.getByTestId('pa.tools.form.submit'));
    await waitFor(() => expect(screen.getByTestId('pa.tools.form-error').textContent).toContain('拒绝云元数据地址'));

    shouldFail = false;
    fireEvent.change(screen.getByTestId('pa.tools.form.url'), { target: { value: 'https://api.example.test/env' } });
    fireEvent.click(screen.getByTestId('pa.tools.form.submit'));
    await waitFor(() => expect(screen.queryByTestId('pa.tools.form')).toBeNull());
    await waitFor(() => expect(screen.getAllByText('新登记工具').length).toBeGreaterThan(0));
  });

  it('工具测试调用本地 JSON 校验、成功结果与 400 中文错误展示', async () => {
    let testOk = true;
    const { fetchMock, calls } = makeFetchMock((call) => {
      if (call.method === 'POST' && call.url.includes('/api/v1/agent-tools/weather_http/test')) {
        if (testOk) return { status: 200, body: { tool_id: 'weather_http', version: 2, ok: true, result: { temp: 26, city: '上海' } } };
        return { status: 400, body: { detail: '禁止重定向跳转（HTTP 302）' } };
      }
      return undefined;
    });
    render(<ToolsSkillsPage authFetch={fetchMock} permissions={['edit', 'run']} />);
    await screen.findByText('天气 HTTP 工具');
    fireEvent.click(screen.getByTestId('pa.tools.test-open.weather_http'));

    const before = calls.length;
    fireEvent.change(screen.getByTestId('pa.tools.test-args'), { target: { value: '{bad json' } });
    fireEvent.click(screen.getByTestId('pa.tools.test-run'));
    expect(calls.length).toBe(before);
    expect(screen.getByTestId('pa.tools.test-error').textContent).toContain('入参 JSON 格式错误');

    fireEvent.change(screen.getByTestId('pa.tools.test-args'), { target: { value: '{"city":"上海"}' } });
    fireEvent.click(screen.getByTestId('pa.tools.test-run'));
    await waitFor(() => expect(screen.getByTestId('pa.tools.test-result').textContent).toContain('26'));

    testOk = false;
    fireEvent.click(screen.getByTestId('pa.tools.test-run'));
    await waitFor(() => expect(screen.getByTestId('pa.tools.test-error').textContent).toContain('禁止重定向跳转'));
  });

  it('技能多文件新增、删除、编辑与保存为新版本流程', async () => {
    let saveSeq = 0;
    const postedBodies: Array<Record<string, unknown>> = [];
    const { fetchMock } = makeFetchMock((call) => {
      const def = defaultSkillPost(call);
      if (def) {
        postedBodies.push(call.body ?? {});
        saveSeq += 1;
        return { status: 200, body: { ...(def.body as Record<string, unknown>), version: saveSeq } };
      }
      return undefined;
    });
    render(<ToolsSkillsPage authFetch={fetchMock} permissions={['edit', 'run']} />);
    fireEvent.click(screen.getByTestId('pa.ts.tab.skills'));
    await screen.findByText('contract-review');
    fireEvent.click(screen.getByTestId('pa.skills.create'));

    fireEvent.change(screen.getByTestId('pa.skill.file.new-name'), { target: { value: 'ref.md' } });
    fireEvent.click(screen.getByTestId('pa.skill.file.add'));
    expect(screen.getByTestId('pa.skill.file.active').textContent).toBe('ref.md');
    fireEvent.change(screen.getByTestId('pa.skill.content.editor'), { target: { value: '参考资料正文' } });

    fireEvent.click(screen.getByTestId('pa.skill.file.remove.ref.md'));
    expect(screen.queryByTestId('pa.skill.file.remove.ref.md')).toBeNull();

    fireEvent.change(screen.getByTestId('pa.skill.file.new-name'), { target: { value: 'ref.md' } });
    fireEvent.click(screen.getByTestId('pa.skill.file.add'));
    fireEvent.change(screen.getByTestId('pa.skill.content.editor'), { target: { value: '重新加回的参考' } });

    fireEvent.click(screen.getByText('SKILL.md'));
    expect(screen.getByTestId('pa.skill.file.active').textContent).toBe('SKILL.md');
    const newSkillMd = '---\nname: my-skill\ndescription: 示例技能描述\n---\n\n# 技能说明\n最新正文内容\n';
    fireEvent.change(screen.getByTestId('pa.skill.content.editor'), { target: { value: newSkillMd } });
    fireEvent.click(screen.getByTestId('pa.skill.save'));

    await waitFor(() => expect(screen.getByTestId('pa.skill.save-success').textContent).toContain('新版本不可变，已挂载该版本旧会话不受影响'));
    expect(postedBodies[0].files).toMatchObject({ 'SKILL.md': newSkillMd, 'ref.md': '重新加回的参考' });

    const nextSkillMd = newSkillMd + '第二版修改\n';
    fireEvent.change(screen.getByTestId('pa.skill.content.editor'), { target: { value: nextSkillMd } });
    fireEvent.click(screen.getByTestId('pa.skill.save'));
    await waitFor(() => expect(screen.getByTestId('pa.skill.save-success').textContent).toContain('v2'));
    expect(postedBodies[1].files).toMatchObject({ 'SKILL.md': nextSkillMd });
  });

  it('技能保存 422 逐条展示 frontmatter 与文件违规原因', async () => {
    const { fetchMock } = makeFetchMock((call) => {
      if (call.method === 'POST' && call.url.endsWith('/api/v1/agent-skills')) {
        return {
          status: 422,
          body: {
            detail: {
              message_zh: '技能包校验失败',
              issues: [
                { field: 'frontmatter.name', message_zh: '技能 name 不能含连续连字符' },
                { field: 'files.bad.sh', message_zh: '文件 bad.sh 扩展名不在允许范围内' },
              ],
            },
          },
        };
      }
      return undefined;
    });
    render(<ToolsSkillsPage authFetch={fetchMock} permissions={['edit', 'run']} />);
    fireEvent.click(screen.getByTestId('pa.ts.tab.skills'));
    fireEvent.click(await screen.findByTestId('pa.skills.create'));
    fireEvent.change(screen.getByTestId('pa.skill.content.editor'), { target: { value: '---\nname: a--b\ndescription: 测试\n---\n' } });
    fireEvent.click(screen.getByTestId('pa.skill.save'));
    await waitFor(() => {
      const box = screen.getByTestId('pa.skill.save-error');
      expect(box.textContent).toContain('技能 name 不能含连续连字符');
      expect(box.textContent).toContain('文件 bad.sh 扩展名不在允许范围内');
    });
  });
});
