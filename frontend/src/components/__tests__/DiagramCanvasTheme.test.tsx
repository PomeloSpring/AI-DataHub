/**
 * 画布渲染面必须真实消费字模库样式（ui-vis-library-style §2「样式字段必须真实消费」）。
 *
 * 锁四件事：
 * 1. 主题包 `diagrams` 段的旋钮（节点底/圆角/连线色/字号）出现在产出的 SVG 属性上；
 * 2. `diagram_style` 字模能覆盖主题包（优先级：主题包 default < <kind> < 字模 < 显式覆盖）；
 * 3. spec 混入色值时**显式报错**，不画半张图、也不静默剥掉继续画；
 * 4. 字模库加载失败时给可见提示 + 重试入口（§4 降级要显式）。
 */
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import DiagramCanvas from '../DiagramCanvas';
import { useVisLibrary } from '@/hooks/useVisLibrary';
import { useThemeStore } from '@/stores/themeStore';
import type { VisComponent } from '@/api/visLibrary';

vi.mock('@/hooks/useVisLibrary', () => ({ useVisLibrary: vi.fn() }));

const SPEC = {
  kind: 'state_machine',
  title: '案例状态流转',
  lanes: [{ key: 'case', label: '案例 Case' }],
  nodes: [
    { key: 'draft', label: '仅表单', sub: '创建未扫描', kind: 'start', lane: 'case' },
    { key: 'todo', label: '需处理', lane: 'case' },
    { key: 'done', label: '已完成', kind: 'terminal', lane: 'case' },
  ],
  edges: [{ from: 'draft', to: 'todo', num: 1, label: '完成案例' },
          { from: 'todo', to: 'done', num: 2 }],
  legend: [{ num: 1, text: '完成案例：人工完成或自动到期' }],
  notes: ['案例与订单为 1:N'],
};

/** 主题包：diagrams 段给实色，断言才不依赖 jsdom 的 CSS 变量解析。 */
const pack = {
  id: 1, code: 'tp_tech', name: '科技霓虹', category: 'theme_pack', is_active: 1, is_enabled: 1, updated_at: '',
  style_config: {
    mode: 'dark', palette: ['#22d3ee'],
    card: { cardBg: 'rgba(15,23,42,0.65)' },
    diagrams: {
      default: { nodeFill: '#0f172a', nodeStroke: '#334155', nodeTextColor: '#e2e8f0', nodeRadius: 12,
        nodeFontSize: 13, edgeColor: '#94a3b8', edgeLabelBg: '#0f172a', badgeBg: '#1e293b',
        badgeColor: '#e2e8f0', laneBg: '#111827', laneStroke: '#334155', laneTitleColor: '#7dd3fc',
        legendColumns: 2, ranksep: 60, nodesep: 30 },
      state_machine: { nodeFill: '#111827', nodeRadius: 18 },
    },
  },
} as unknown as VisComponent;

const styleComp = {
  id: 2, code: 'ds_compact', name: '图形·紧凑排版', category: 'diagram_style',
  is_active: 1, is_enabled: 1, updated_at: '',
  style_config: { diagramStyle: { nodeFill: '#001b2e', nodeStroke: '#22d3ee', edgeColor: '#22d3ee', nodeRadius: 6 } },
} as unknown as VisComponent;

function mockLibrary(items: VisComponent[], error: string | null = null) {
  vi.mocked(useVisLibrary).mockReturnValue({
    items, loading: false, error, loaded: !error, refresh: vi.fn(),
  } as any);
}

afterEach(() => { cleanup(); vi.clearAllMocks(); });

describe('画布渲染消费主题包 diagrams 段', () => {
  it('节点底/圆角取 diagrams.state_machine（图型档覆盖 default）', () => {
    useThemeStore.setState({ theme: 'tech' });
    mockLibrary([pack]);
    const { container } = render(<DiagramCanvas spec={SPEC} />);
    const rect = container.querySelector('svg rect[rx="18"]');
    expect(rect).toBeTruthy();
    expect(rect!.getAttribute('fill')).toBe('#111827');
  });

  it('连线颜色与泳道标题色同样来自令牌，不是组件里写死的灰', () => {
    useThemeStore.setState({ theme: 'tech' });
    mockLibrary([pack]);
    const { container } = render(<DiagramCanvas spec={SPEC} />);
    const path = container.querySelector('svg path[stroke]');
    expect(path!.getAttribute('stroke')).toBe('#94a3b8');
    const laneTitle = [...container.querySelectorAll('svg text')].find((el) => el.textContent === '案例 Case');
    expect(laneTitle!.getAttribute('fill')).toBe('#7dd3fc');
  });

  it('挂载 diagram_style 字模时按优先级覆盖主题包', () => {
    useThemeStore.setState({ theme: 'tech' });
    mockLibrary([pack, styleComp]);
    const { container } = render(<DiagramCanvas spec={SPEC} styleRef="ds_compact" />);
    const rect = container.querySelector('svg rect[fill="#001b2e"]');
    expect(rect).toBeTruthy();
    expect(rect!.getAttribute('stroke')).toBe('#22d3ee');
  });

  it('图例与 notes 在 HTML 层呈现（编号说明必须查得到）', () => {
    useThemeStore.setState({ theme: 'tech' });
    mockLibrary([pack]);
    render(<DiagramCanvas spec={SPEC} />);
    expect(screen.getByText('完成案例：人工完成或自动到期')).toBeTruthy();
    expect(screen.getByText('案例与订单为 1:N')).toBeTruthy();
  });
});

describe('非法 spec 与降级都必须显式', () => {
  it('spec 混入色值 → 报错清单，不渲染 SVG', () => {
    useThemeStore.setState({ theme: 'tech' });
    mockLibrary([pack]);
    const { container } = render(<DiagramCanvas spec={{ ...SPEC, nodes: [{ key: 'a', label: 'A', color: '#fff' }] }} />);
    expect(container.querySelector('svg')).toBeNull();
    expect(screen.getByText(/不接受颜色\/尺寸/)).toBeTruthy();
  });

  it('字模库加载失败 → 可见提示 + 重试入口（不得静默按默认样式假装已按主题）', () => {
    useThemeStore.setState({ theme: 'tech' });
    mockLibrary([], '字模库加载失败，请重试');
    render(<DiagramCanvas spec={SPEC} />);
    expect(screen.getByText('字模库未加载，当前图未按系统主题渲染')).toBeTruthy();
    expect(screen.getByRole('button', { name: '重试' })).toBeTruthy();
  });
});
