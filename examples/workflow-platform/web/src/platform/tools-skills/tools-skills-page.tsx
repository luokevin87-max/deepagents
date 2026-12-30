export function ToolsSkillsPage() {
  return (
    <div className="pa-module-page" data-testid="pa.view.tools-skills">
      <header className="pa-page-head">
        <div>
          <h2 className="pa-page-title">工具与技能中心</h2>
          <p className="pa-page-subtitle">统一管理平台可调用的 HTTP 工具定义与版本化技能包。</p>
        </div>
      </header>
      <div className="pa-tool-preview-grid">
        <div className="pa-info-card">
          <div className="pa-domain-tag">工具管理</div>
          <h3>HTTP 工具与凭据引用</h3>
          <p>工具注册、版本冻结、出网域名校验与凭据引用隔离将在本模块后续批次开放。</p>
        </div>
        <div className="pa-info-card">
          <div className="pa-domain-tag">技能中心</div>
          <h3>SKILL.md 技能包版本</h3>
          <p>技能包文件上传、frontmatter 命名校验与不可变版本目录挂载将在后续批次开放。</p>
        </div>
      </div>
    </div>
  );
}
