import { useEffect, useState } from 'react';
import { DEFAULT_API_BASE } from '../../api/workflow-api';
import type { SpecIssue } from '../types';
import { saveSkillPackage, type SkillListItem } from './api-skills';
import { extractApiErrorInfo } from './api-tools';

export const DEFAULT_SKILL_MD = '---\nname: my-skill\ndescription: 示例技能描述\n---\n\n# 技能说明\n';
const SAVE_SUCCESS_SUFFIX = '新版本不可变，已挂载该版本旧会话不受影响';

interface FileEntry {
  name: string;
  content: string;
}

export interface SkillEditorProps {
  skill: SkillListItem | null;
  resetToken: number;
  canEdit: boolean;
  apiBase?: string;
  authFetch?: typeof fetch;
  onSaved: (pkg: SkillListItem) => void;
}

function toEntries(files: Record<string, unknown>): FileEntry[] {
  const names = Object.keys(files).sort((a, b) => (a === 'SKILL.md' ? -1 : b === 'SKILL.md' ? 1 : a.localeCompare(b)));
  return names.map((name) => ({ name, content: String(files[name] ?? '') }));
}

function previewFrontmatter(content: string): { name: string; description: string } {
  const fm = content.replace(/^\ufeff/, '').match(/^---\s*\n([\s\S]*?)\n---/);
  if (!fm) return { name: '', description: '' };
  const nameMatch = fm[1].match(/^name:\s*(.+)$/m);
  const descMatch = fm[1].match(/^description:\s*(.+)$/m);
  return {
    name: nameMatch ? nameMatch[1].trim() : '',
    description: descMatch ? descMatch[1].trim() : '',
  };
}

export function SkillEditor({ skill, resetToken, canEdit, apiBase = DEFAULT_API_BASE, authFetch, onSaved }: SkillEditorProps) {
  const [skillId, setSkillId] = useState(skill?.skill_id ?? '');
  const [entries, setEntries] = useState<FileEntry[]>(() =>
    skill ? toEntries(skill.files) : [{ name: 'SKILL.md', content: DEFAULT_SKILL_MD }],
  );
  const [activeFile, setActiveFile] = useState('SKILL.md');
  const [newName, setNewName] = useState('');
  const [localHint, setLocalHint] = useState<string | null>(null);
  const [saveMsg, setSaveMsg] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [issues, setIssues] = useState<SpecIssue[]>([]);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (skill) {
      setSkillId(skill.skill_id);
      setEntries(toEntries(skill.files));
    } else {
      setSkillId('');
      setEntries([{ name: 'SKILL.md', content: DEFAULT_SKILL_MD }]);
    }
    setActiveFile('SKILL.md');
    setLocalHint(null);
  }, [skill, resetToken]);

  useEffect(() => {
    setSaveMsg(null);
    setErrorMsg(null);
    setIssues([]);
  }, [resetToken]);

  const activeEntry = entries.find((item) => item.name === activeFile) ?? entries[0];
  const maxVersion = skill?.available_versions && skill.available_versions.length > 0 ? skill.available_versions[0] : skill?.version;
  const viewingHistory = Boolean(skill && maxVersion && skill.version < maxVersion);
  const preview = activeEntry?.name === 'SKILL.md' ? previewFrontmatter(activeEntry.content) : null;

  const addFile = () => {
    const clean = newName.trim();
    if (!clean) {
      setLocalHint('文件名不能为空');
      return;
    }
    if (clean.startsWith('/') || clean.includes('\\') || clean.includes('..')) {
      setLocalHint('文件名必须为合法的包内相对路径，不能包含 ..、反斜杠或以 / 开头');
      return;
    }
    if (entries.some((item) => item.name === clean)) {
      setLocalHint(`文件 ${clean} 已存在，请更换文件名`);
      return;
    }
    setEntries((prev) => [...prev, { name: clean, content: '' }]);
    setActiveFile(clean);
    setNewName('');
    setLocalHint(null);
  };

  const removeFile = (name: string) => {
    if (name === 'SKILL.md') return;
    const rest = entries.filter((item) => item.name !== name);
    setEntries(rest);
    if (activeFile === name) setActiveFile(rest[0]?.name ?? 'SKILL.md');
  };

  const renameFile = (oldName: string, nextName: string) => {
    if (oldName === 'SKILL.md') return;
    if (!nextName || nextName === 'SKILL.md' || entries.some((item) => item.name !== oldName && item.name === nextName)) {
      setLocalHint(`文件名 ${nextName || '(空)'} 无效或与已有文件重名（SKILL.md 为保留根文件），已保留原文件名 ${oldName}`);
      return;
    }
    setLocalHint(null);
    setEntries((prev) => prev.map((item) => (item.name === oldName ? { ...item, name: nextName } : item)));
    if (activeFile === oldName) setActiveFile(nextName);
  };

  const handleSave = async () => {
    setErrorMsg(null);
    setIssues([]);
    setLocalHint(null);
    const filesRecord: Record<string, string> = {};
    for (const item of entries) {
      filesRecord[item.name] = item.content;
    }
    setSaving(true);
    try {
      const saved = await saveSkillPackage(skillId.trim(), filesRecord, apiBase, authFetch);
      setSkillId(saved.skill_id);
      setSaveMsg(`已保存 v${saved.version}：${SAVE_SUCCESS_SUFFIX}`);
      onSaved(saved);
    } catch (err) {
      const info = extractApiErrorInfo(err);
      setErrorMsg(info.messageZh || '保存技能包失败');
      setIssues(info.issues);
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="pa-info-card pa-skill-editor" data-testid="pa.skill.editor">
      <div className="pa-form-actions pa-skill-editor-head">
        <h3 className="pa-form-section-title">{skill ? `技能包编辑器：${skill.skill_id}` : '技能包编辑器（新建）'}</h3>
        {skill && skill.available_versions ? <span className="pa-field-hint">可选版本：{skill.available_versions.map((v) => `v${v}`).join(' / ')}</span> : null}
      </div>

      {viewingHistory ? (
        <div className="pa-notice-banner" data-testid="pa.skill.history-hint">正在查看历史版本 v{skill?.version}，保存将生成新版本</div>
      ) : null}
      {saveMsg ? (
        <div className="pa-notice-banner" role="status" data-testid="pa.skill.save-success">{saveMsg}</div>
      ) : null}
      {errorMsg || issues.length > 0 ? (
        <div className="pa-error-banner" role="alert" data-testid="pa.skill.save-error">
          {errorMsg ? <div>{errorMsg}</div> : null}
          {issues.length > 0 ? (
            <ul className="pa-issue-list">
              {issues.map((issue, idx) => (
                <li key={`${issue.field}-${idx}`} data-testid="pa.skill.save-error-item">
                  {issue.field ? `${issue.field}: ` : ''}{issue.message_zh}
                </li>
              ))}
            </ul>
          ) : null}
        </div>
      ) : null}

      <div className="pa-form-field">
        <label className="pa-field-label">技能包 ID（skill_id）</label>
        <input
          className="pa-input"
          data-testid="pa.skill.skill-id"
          value={skillId}
          placeholder="如 my_skill（留空则使用 SKILL.md 的 name）"
          disabled={Boolean(skill)}
          onChange={(e) => setSkillId(e.target.value)}
        />
      </div>

      <div className="pa-skill-workspace">
        <div className="pa-skill-files-pane">
          <div className="pa-field-label">包内文件</div>
          <div className="pa-skill-file-list" data-testid="pa.skill.files.list">
            {entries.map((item, idx) => (
              <div
                key={idx}
                className={`pa-skill-file-row${activeEntry?.name === item.name ? ' pa-skill-file-row-active' : ''}`}
                onClick={() => setActiveFile(item.name)}
              >
                {item.name === 'SKILL.md' ? (
                  <span className="pa-mono pa-skill-root-name">SKILL.md</span>
                ) : (
                  <input
                    className="pa-input pa-mono"
                    data-testid={`pa.skill.file.name.${item.name}`}
                    value={item.name}
                    onChange={(e) => renameFile(item.name, e.target.value)}
                  />
                )}
                {item.name !== 'SKILL.md' ? (
                  <button
                    type="button"
                    className="wf-btn"
                    data-testid={`pa.skill.file.remove.${item.name}`}
                    onClick={(e) => {
                      e.stopPropagation();
                      removeFile(item.name);
                    }}
                  >
                    删除
                  </button>
                ) : null}
              </div>
            ))}
          </div>
          <div className="pa-skill-add-file">
            <input
              className="pa-input"
              data-testid="pa.skill.file.new-name"
              value={newName}
              placeholder="新文件名，如 ref.md"
              onChange={(e) => setNewName(e.target.value)}
            />
            <button type="button" className="wf-btn" data-testid="pa.skill.file.add" onClick={addFile}>添加文件</button>
          </div>
          {localHint ? <div className="pa-field-error" data-testid="pa.skill.local-hint">{localHint}</div> : null}
        </div>

        <div className="pa-skill-content-pane">
          <div className="pa-field-label">
            当前编辑文件：<span className="pa-mono" data-testid="pa.skill.file.active">{activeEntry?.name ?? 'SKILL.md'}</span>
          </div>
          {preview ? (
            <div className="pa-field-hint" data-testid="pa.skill.frontmatter-preview">
              name: {preview.name || '(未解析)'} · description: {preview.description || '(未解析)'}
            </div>
          ) : null}
          <textarea
            className="pa-textarea pa-mono"
            rows={14}
            data-testid="pa.skill.content.editor"
            value={activeEntry?.content ?? ''}
            onChange={(e) => {
              const target = activeEntry?.name ?? 'SKILL.md';
              setEntries((prev) => prev.map((item) => (item.name === target ? { ...item, content: e.target.value } : item)));
            }}
          />
        </div>
      </div>

      <div className="pa-form-actions">
        <button
          type="button"
          className="wf-btn wf-btn-primary"
          data-testid="pa.skill.save"
          disabled={!canEdit || saving}
          onClick={() => void handleSave()}
        >
          {saving ? '保存中…' : '保存为新版本'}
        </button>
      </div>
    </div>
  );
}
