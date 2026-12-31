import type { DelegationStarNode } from './delegation-types';

export interface DelegationGraphSvgProps {
  supervisorLabel: string;
  nodes: DelegationStarNode[];
  selectedIndex: number | null;
  onSelectMember: (index: number) => void;
}

const CX = 210;
const CY = 180;
const RADIUS = 125;

function nodePosition(index: number, total: number): { x: number; y: number } {
  const n = Math.max(total, 1);
  const angle = (2 * Math.PI * index) / n - Math.PI / 2;
  return {
    x: Math.round((CX + RADIUS * Math.cos(angle)) * 100) / 100,
    y: Math.round((CY + RADIUS * Math.sin(angle)) * 100) / 100,
  };
}

/** Pure inline SVG star preview: supervisor centered, members evenly on a circle. */
export function DelegationGraphSvg({ supervisorLabel, nodes, selectedIndex, onSelectMember }: DelegationGraphSvgProps) {
  const positions = nodes.map((_, idx) => nodePosition(idx, nodes.length));
  return (
    <div className="pa-dlg-graph-wrap" data-testid="pa.dlg.graph">
      <svg className="pa-dlg-svg" viewBox="0 0 420 360" data-testid="pa.dlg.svg" role="img" aria-label="主管与成员星型关系预览图">
        {positions.map((pos, idx) => (
          <line
            key={`edge-${idx}`}
            className={selectedIndex === idx ? 'pa-dlg-edge pa-dlg-edge-active' : 'pa-dlg-edge'}
            x1={CX}
            y1={CY}
            x2={pos.x}
            y2={pos.y}
          />
        ))}
        <g className="pa-dlg-node-sup" data-testid="pa.dlg.node-supervisor">
          <circle className="pa-dlg-sup-circle" cx={CX} cy={CY} r={40} />
          <text className="pa-dlg-sup-label" x={CX} y={CY + 4} textAnchor="middle">
            {String(supervisorLabel || '主管')}
          </text>
        </g>
        {nodes.map((node, idx) => {
          const pos = positions[idx];
          const isSelected = selectedIndex === idx;
          const labelY = pos.y > CY ? pos.y + 44 : pos.y - 44;
          const dir = pos.y > CY ? 14 : -14;
          return (
            <g
              key={node.id}
              data-testid={`pa.dlg.node-member.${node.index}`}
              data-member-kind={node.kind}
              className={isSelected ? 'pa-dlg-node pa-dlg-node-selected' : 'pa-dlg-node'}
              onClick={() => onSelectMember(node.index)}
            >
              <circle cx={pos.x} cy={pos.y} r={26} className={node.kind === 'ref' ? 'pa-dlg-ref-circle' : 'pa-dlg-inline-circle'} />
              <text className="pa-dlg-node-name" x={pos.x} y={labelY} textAnchor="middle">
                {node.name}
              </text>
              <text className="pa-dlg-node-ver" x={pos.x} y={labelY + dir} textAnchor="middle">
                {node.versionLabel}
              </text>
              <text className="pa-dlg-node-tools" x={pos.x} y={labelY + dir * 2} textAnchor="middle">
                {`工具 ${node.toolCount}`}
              </text>
            </g>
          );
        })}
      </svg>
      {nodes.length === 0 ? <div className="pa-dlg-graph-empty">当前主管暂无成员, 点击左侧添加内联或引用成员。</div> : null}
    </div>
  );
}
