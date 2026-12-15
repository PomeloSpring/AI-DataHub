/**
 * 离屏渲染核验台（临时，用完即删）：把真实会话产出的画布 spec 按产品同一管线画出来，
 * 供 playwright 截图 —— 排版质量必须能被"看见"，不能只靠几何断言推断。
 */
import { createRoot } from 'react-dom/client';
import { DiagramSvg } from '@/components/DiagramCanvas';
import { layoutDiagram } from '@/lib/diagramLayout';
import { resolveDiagramColors } from '@/lib/diagramTheme';
import { DEFAULT_DIAGRAM_STYLE } from '@/lib/dashboardDesign';
import { parseDiagramSpec } from '@/lib/diagramSpec';
import '@/styles/globals.css';
import stateSpec from './spec-state.json';
import flowSpec from './spec-flow.json';
import archSpec from './spec-arch.json';

const num = (v: unknown, f: number) => (typeof v === 'number' && Number.isFinite(v) ? v : f);
// 跟用户真机同一主题（亮色 datafoundry），否则“好看”的判断基准就错了
document.documentElement.className = 'light';

function Board({ raw }: { raw: any }) {
  const parsed = parseDiagramSpec(raw);
  const colors = resolveDiagramColors(DEFAULT_DIAGRAM_STYLE as Record<string, any>);
  const tokens = layoutDiagram(parsed.spec!, {
    nodeFontSize: num(colors.nodeFontSize, 13), nodePadding: num(colors.nodePadding, 12),
    nodeMinWidth: num(colors.nodeMinWidth, 132), nodeMinHeight: num(colors.nodeMinHeight, 52),
    labelFontSize: num(colors.labelFontSize, 12), titleFontSize: num(colors.titleFontSize, 14),
    laneTitleFontSize: num(colors.laneTitleFontSize, 12), lanePadding: num(colors.lanePadding, 16),
    ranksep: num(colors.ranksep, 56), nodesep: num(colors.nodesep, 28),
    edgeCurvature: num(colors.edgeCurvature, 0.5), badgeSize: num(colors.badgeSize, 16),
    edgeLabelFontSize: num(colors.edgeLabelFontSize, 11),
  });
  return (
    <section className="mb-10" data-kind={raw.kind} data-w={tokens.width} data-h={tokens.height}>
      <h2 className="mb-2 px-1 text-sm font-semibold">{raw.title} — {tokens.width}×{tokens.height}</h2>
      <div className="inline-block rounded-lg border bg-card p-3">
        <DiagramSvg spec={parsed.spec!} colors={colors} tokens={tokens} />
      </div>
    </section>
  );
}

createRoot(document.getElementById('root')!).render(
  <div className="p-4" style={{ background: 'hsl(var(--background))' }}>
    <Board raw={stateSpec} />
    <Board raw={flowSpec} />
    <Board raw={archSpec} />
  </div>,
);
