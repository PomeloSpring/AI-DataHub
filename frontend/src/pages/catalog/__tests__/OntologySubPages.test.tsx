import { cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ontologyApi } from '@/api/ontology';
import OntologyGraphPage from '../OntologyGraphPage';
import OntologyHealthPage from '../OntologyHealthPage';
import { ONTOLOGY_MODEL_STORAGE_KEY } from '../OntologyModelScoped';

/**
 * 本体平台独立子页回归（关系图谱 / 建模体检）。
 *
 * 用户反馈：「本体建模、关系图谱、业务术语、标签管理、建模体检全是用的一个本体建模的页面」。
 * 根因是这些侧栏入口共用 OntologyModeling 靠 initialTab 切页签。
 * 这里锁住拆分后的独立页面形态：
 * 1. 每页自有页头标题与模型选择器（显示业务名，value 才用 id），画布按所选模型取数；
 * 2. 体检页「定位」跳回建模页并带上 model/tab/focus/insp 深链（沿用同一定位协议）；
 * 3. 无模型 / 加载失败显式提示并可重试，不渲染空白画布（no-silent-degradation）。
 */
const h = vi.hoisted(() => ({
  graphProps: [] as any[],
  healthProps: [] as any[],
}));

vi.mock('@/api/ontology', () => ({
  ontologyApi: { list: vi.fn(), get: vi.fn() },
}));
vi.mock('../ModelAssetTabs', () => ({
  ModelGraphTab: (p: any) => { h.graphProps.push(p); return <div data-testid="graph-stub" />; },
  SyncBadges: () => <span data-testid="sync-badges" />,
}));
vi.mock('../GraphRebuildButton', () => ({
  default: () => <button type="button">重建图谱</button>,
}));
vi.mock('../ModelHealthTab', () => ({
  default: (p: any) => {
    h.healthProps.push(p);
    return (
      <div data-testid="health-stub">
        <button type="button" onClick={() => p.onLocate('multi_touch', 'overview')}>定位对象</button>
      </div>
    );
  },
}));

const MODELS = [
  { id: 11, name: '联耀业务本体', kind: 'business', status: 'active', datasource_id: 5, domain: 'lianyao' },
  { id: 12, name: '系统能力本体', kind: 'system', status: 'active', datasource_id: 0, domain: '' },
];
const DOC11 = {
  objects: [{ key: 'multi_touch', display_name: '多触点', properties: [], links: [] }],
};

function mockModels() {
  vi.mocked(ontologyApi.list).mockResolvedValue({ data: { items: MODELS } } as any);
  vi.mocked(ontologyApi.get).mockImplementation(async (id: number) => {
    const m = MODELS.find((x) => x.id === id)!;
    return {
      data: {
        ...m,
        json_content: JSON.stringify(id === 11 ? DOC11 : { objects: [] }),
      },
    } as any;
  });
}

function renderGraph() {
  return render(
    <MemoryRouter initialEntries={['/ontology/graph']}>
      <Routes>
        <Route path="/ontology/graph" element={<OntologyGraphPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="loc">{`${loc.pathname}${loc.search}`}</div>;
}

beforeEach(() => {
  vi.clearAllMocks();
  h.graphProps = [];
  h.healthProps = [];
  localStorage.clear();
  mockModels();
});

afterEach(() => cleanup());

describe('本体平台独立子页（关系图谱 / 建模体检）', () => {
  it('关系图谱是独立页面：自有页头与模型选择器，画布按所选模型取数', async () => {
    renderGraph();

    expect(await screen.findByRole('heading', { name: '关系图谱' })).toBeTruthy();
    expect(await screen.findByTestId('graph-stub')).toBeTruthy();
    expect(h.graphProps[h.graphProps.length - 1]).toMatchObject({
      modelId: 11, kind: 'business', domain: 'lianyao', datasourceId: 5,
    });
    // 图谱页自带的派生动作（同步徽章 / 重建图）在同一页头
    expect(screen.getByTestId('sync-badges')).toBeTruthy();
    expect(screen.getByRole('button', { name: '重建图谱' })).toBeTruthy();

    // 模型选择器列业务名（不显示裸 id）；切换后画布跟随所选模型
    await userEvent.click(screen.getByRole('combobox', { name: '选择本体模型' }));
    expect(await screen.findByRole('option', { name: '联耀业务本体' })).toBeTruthy();
    expect(screen.getByRole('option', { name: '系统能力本体' })).toBeTruthy();
    await userEvent.click(screen.getByRole('option', { name: '系统能力本体' }));

    await vi.waitFor(() => expect(h.graphProps[h.graphProps.length - 1]).toMatchObject({
      modelId: 12, kind: 'system', datasourceId: 0,
    }));
    expect(localStorage.getItem(ONTOLOGY_MODEL_STORAGE_KEY)).toBe('12');
  });

  it('记住上次选择的模型：再次进入子页优先选上次模型，而不是恒落首项', async () => {
    localStorage.setItem(ONTOLOGY_MODEL_STORAGE_KEY, '12');
    renderGraph();

    expect(await screen.findByTestId('graph-stub')).toBeTruthy();
    expect(h.graphProps[h.graphProps.length - 1]).toMatchObject({ modelId: 12, kind: 'system' });
    expect(ontologyApi.get).toHaveBeenCalledWith(12);
  });

  it('建模体检是独立页面：按所选模型取对象清单，定位跳回建模页并带上对象深链', async () => {
    render(
      <MemoryRouter initialEntries={['/ontology/health']}>
        <Routes>
          <Route path="/ontology/health" element={<OntologyHealthPage />} />
          <Route path="/ontology/modeling" element={<LocationProbe />} />
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByRole('heading', { name: '建模体检' })).toBeTruthy();
    expect(await screen.findByTestId('health-stub')).toBeTruthy();
    const p = h.healthProps[h.healthProps.length - 1];
    expect(p.modelId).toBe(11);
    expect(p.modelKind).toBe('business');
    expect(p.viewMode).toBe('live');
    expect(p.objects.map((o: any) => o.key)).toEqual(['multi_touch']);

    await userEvent.click(screen.getByRole('button', { name: '定位对象' }));
    expect(await screen.findByTestId('loc')).toHaveTextContent(
      '/ontology/modeling?model=11&tab=hub&focus=multi_touch&insp=overview',
    );
  });

  it('无可用模型时显式提示，不渲染空白画布', async () => {
    vi.mocked(ontologyApi.list).mockResolvedValue({ data: { items: [] } } as any);
    renderGraph();

    expect(await screen.findByText('暂无可访问的本体模型')).toBeTruthy();
    expect(screen.queryByTestId('graph-stub')).toBeNull();
    expect(screen.queryByRole('combobox', { name: '选择本体模型' })).toBeNull();
  });

  it('模型清单加载失败给可重试错误（不静默当成无模型）', async () => {
    vi.mocked(ontologyApi.list).mockRejectedValueOnce(new Error('gateway timeout'));
    renderGraph();

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('加载失败：gateway timeout');

    await userEvent.click(within(alert).getByRole('button', { name: /重试/ }));
    expect(await screen.findByTestId('graph-stub')).toBeTruthy();
    expect(h.graphProps[h.graphProps.length - 1]).toMatchObject({ modelId: 11 });
  });
});
