import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ModelGraphTab } from '../ModelAssetTabs';
import client from '@/api/client';

/**
 * 关系图谱页「SPARQL 查线路」回归。
 *
 * 用户原话：「sparql 查询就是为了查询链路的……我希望能在关系图谱中输入 sparql 查询后
 * 在图谱上显示出匹配的线路」。拍板口径：
 * ① 线路 = 命中节点 + 它们之间的边（只按图上真实存在的边连，不凭空造边）；
 * ② 图外命中必须显式提示数量与名单，不静默丢；
 * ③ 节点 id 映射必须与后端 `_iri_to_node_id` 同口径（ADH_NS → `adh:`），
 *    映射错了的表现是「命中全落图外」，看起来像查不到 —— 用例必须锁住这条。
 */
const h = vi.hoisted(() => ({
  kgProps: [] as any[],
  graphData: null as any,
  fetchGraphData: vi.fn(),
  hasPerm: vi.fn((_code?: string) => true),
}));

vi.mock('@/api/client', () => ({ default: { get: vi.fn(), post: vi.fn() } }));
vi.mock('@/stores/graphStore', () => ({
  useGraphStore: () => ({ graphData: h.graphData, fetchGraphData: h.fetchGraphData }),
}));
// 图组件只接 props：断言「命中集合真的传下去高亮」而不是断言 ReactFlow 内部渲染
vi.mock('@/components/graph/KnowledgeGraph', () => ({
  default: (props: any) => { h.kgProps.push(props); return null; },
  // 截断提示里的类型分布要给人看业务名（ui-resource-display），不是裸类型码
  NODE_CONFIG: { TaskFlow: { label: '任务流' }, FlowStep: { label: '流程步骤' } },
}));
vi.mock('@/stores/permissionStore', () => ({ hasPerm: (code: string) => h.hasPerm(code) }));
vi.mock('@/lib/toast', () => ({
  toast: Object.assign(vi.fn(), {
    success: vi.fn(), info: vi.fn(), warning: vi.fn(), error: vi.fn(), dismiss: vi.fn(),
  }),
}));

const post = (client as unknown as { post: ReturnType<typeof vi.fn> }).post;
const ADH = 'http://ai-datahub.org/ontology/';

const GRAPH = {
  nodes: [
    { id: 'adh:obj:case', label: 'Object', properties: { label: '案例' } },
    { id: 'adh:obj:order', label: 'Object', properties: { label: '订单' } },
    { id: 'adh:prop:case.no', label: 'Property', properties: { label: '案件号' } },
  ],
  edges: [
    { id: 'e1', source: 'adh:obj:case', target: 'adh:obj:order', type: 'linkedTo', properties: {} },
    { id: 'e2', source: 'adh:obj:case', target: 'adh:prop:case.no', type: 'hasProperty', properties: {} },
  ],
  stats: { node_count: 3, relationship_count: 2, labels: [], connected: true },
};

const BASE = { datasourceId: 0, kind: 'business' as const, modelId: 1789467214865307 };

const lastHighlight = (): Set<string> => {
  const p = h.kgProps[h.kgProps.length - 1];
  return (p?.highlightIds ?? new Set()) as Set<string>;
};

const openPanel = async () => {
  await userEvent.click(screen.getByRole('button', { name: 'SPARQL 查线路' }));
};

/** SPARQL 正文里全是 `{`/`?`/`[` —— userEvent.type 会把它们当按键描述符解析，必须用 change 直填 */
const typeQuery = (q: string) => {
  fireEvent.change(screen.getByPlaceholderText('输入SPARQL查询语句...'), { target: { value: q } });
};

const run = () => userEvent.click(screen.getByRole('button', { name: '查询并高亮' }));

beforeEach(() => {
  vi.clearAllMocks();
  h.kgProps = [];
  h.graphData = GRAPH;
  h.hasPerm.mockReturnValue(true);
  h.fetchGraphData.mockResolvedValue(undefined);
  post.mockResolvedValue({ data: { records: [], count: 0 } });
});
afterEach(cleanup);

describe('ModelGraphTab · SPARQL 查线路', () => {
  it('命中节点 + 它们之间的边高亮成线路；图外命中为 0 时不发补查', async () => {
    post.mockResolvedValue({
      data: { records: [{ s: `${ADH}obj:case`, o: `${ADH}obj:order` }] },
    });
    render(<ModelGraphTab {...BASE} />);
    await openPanel();
    typeQuery('SELECT ?s ?o WHERE { ?s adh:linkedTo ?o }');
    await run();

    await waitFor(() => expect(lastHighlight().size).toBe(2));
    // id 映射必须与后端 _iri_to_node_id 同口径（绝对 IRI → adh: 前缀）
    expect([...lastHighlight()].sort()).toEqual(['adh:obj:case', 'adh:obj:order']);
    expect(await screen.findByText('命中 2 个节点：2 个在画布上（连成 1 条边），0 个不在画布上'))
      .toBeInTheDocument();
    // 全部命中都在画布上 → 不需要补查业务名（只发一次查询）
    expect(post).toHaveBeenCalledTimes(1);
  });

  it('图外命中显式列出数量与名单，并补查业务名（不静默丢、不拿裸 id 当名称）', async () => {
    post
      .mockResolvedValueOnce({
        data: { records: [{ flow: `${ADH}flow:ops_content_publish` }] },
      })
      .mockResolvedValueOnce({
        data: { records: [{ n: `${ADH}flow:ops_content_publish`, label: '内容发布任务流' }] },
      });
    render(<ModelGraphTab {...BASE} />);
    await openPanel();
    typeQuery('SELECT ?flow WHERE { ?flow a adh:TaskFlow }');
    await run();

    expect(await screen.findByText('以下命中不在当前画布上（未加载或不在本模型范围），无法高亮：'))
      .toBeInTheDocument();
    expect(screen.getByText('命中 1 个节点：0 个在画布上（连成 0 条边），1 个不在画布上'))
      .toBeInTheDocument();
    // 名单给人看的是业务名；id 只进 title 供排查
    const chip = await screen.findByText('内容发布任务流');
    expect(chip).toHaveAttribute('title', 'adh:flow:ops_content_publish');
    // 画布上没有可画的命中 → 高亮集合必须为空（不得凭空造节点）
    expect(lastHighlight().size).toBe(0);
    // 补查用的是同一个命名图，且按绝对 IRI 反查
    expect(post).toHaveBeenCalledTimes(2);
    expect(String(post.mock.calls[1][1].query)).toContain(`<${ADH}flow:ops_content_publish>`);
  });

  it('补查业务名失败时不编造名字，列表标「未载入画布」', async () => {
    post
      .mockResolvedValueOnce({ data: { records: [{ flow: `${ADH}flow:x` }] } })
      .mockRejectedValueOnce({ response: { data: { detail: 'Oxigraph 不可达' } } });
    render(<ModelGraphTab {...BASE} />);
    await openPanel();
    typeQuery('SELECT ?flow WHERE { ?flow a adh:TaskFlow }');
    await run();

    const chip = await screen.findByText('未载入画布');
    expect(chip).toHaveAttribute('title', 'adh:flow:x');
  });

  it('0 命中显式提示，不显示成「没有线路」以外的成功态', async () => {
    post.mockResolvedValue({ data: { records: [], count: 0 } });
    render(<ModelGraphTab {...BASE} />);
    await openPanel();
    typeQuery('SELECT ?s WHERE { ?s a adh:Nothing }');
    await run();

    expect(await screen.findByText('查询没有命中任何节点')).toBeInTheDocument();
    expect(lastHighlight().size).toBe(0);
  });

  it('结果行数撞满查询里的 LIMIT 时显式提示「可能不全」（不得静默少画一段线路）', async () => {
    post.mockResolvedValue({
      data: { records: [{ s: `${ADH}obj:case`, o: `${ADH}obj:order` }] },
    });
    render(<ModelGraphTab {...BASE} />);
    await openPanel();
    typeQuery('SELECT ?s ?o WHERE { ?s adh:linkedTo ?o } LIMIT 1');
    await run();

    expect(await screen.findByText('已达查询里的 1 行上限，结果可能不全：图上只高亮了查到的这部分'))
      .toBeInTheDocument();
  });

  it('没撞满 LIMIT / 没写 LIMIT 时不提示（不得误报截断）', async () => {
    post.mockResolvedValue({ data: { records: [{ s: `${ADH}obj:case` }] } });
    render(<ModelGraphTab {...BASE} />);
    await openPanel();
    typeQuery('SELECT ?s WHERE { ?s a adh:Object } LIMIT 10');
    await run();
    await waitFor(() => expect(lastHighlight().size).toBe(1));
    expect(screen.queryByText(/已达查询里的/)).toBeNull();

    // 换成没写 LIMIT 的查询：上限未知就不得声称「可能不全」
    typeQuery('SELECT ?s WHERE { ?s a adh:Object }');
    await run();
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    expect(screen.queryByText(/已达查询里的/)).toBeNull();
  });

  it('写语句直接拒（不发请求），并清掉上一轮高亮', async () => {
    post.mockResolvedValue({ data: { records: [{ s: `${ADH}obj:case` }] } });
    render(<ModelGraphTab {...BASE} />);
    await openPanel();
    typeQuery('SELECT ?s WHERE { ?s a adh:Object }');
    await run();
    await waitFor(() => expect(lastHighlight().size).toBe(1));

    typeQuery(`INSERT DATA { GRAPH <${ADH}ds:0> { <a> <b> <c> } }`);
    await run();
    expect(await screen.findByText(/只允许 SELECT/)).toBeInTheDocument();
    // 写语句一次都不许发出去
    expect(post).toHaveBeenCalledTimes(1);
    expect(lastHighlight().size).toBe(0);
  });

  it('查询失败显式回错并清掉旧高亮（不留上一轮结果假装查到了）', async () => {
    post
      .mockResolvedValueOnce({ data: { records: [{ s: `${ADH}obj:case` }] } })
      .mockRejectedValueOnce({ response: { data: { detail: 'Oxigraph 不可达' } } });
    render(<ModelGraphTab {...BASE} />);
    await openPanel();
    typeQuery('SELECT ?s WHERE { ?s a adh:Object }');
    await run();
    await waitFor(() => expect(lastHighlight().size).toBe(1));

    await run();
    expect(await screen.findByText(/Oxigraph 不可达/)).toBeInTheDocument();
    expect(lastHighlight().size).toBe(0);
  });

  it('示例是链路查询，且打的是画布同一个命名图（业务域 ds:0）', async () => {
    render(<ModelGraphTab {...BASE} />);
    await openPanel();
    await userEvent.click(screen.getByRole('button', { name: '任务流全链（场景→任务流→步骤→动作）' }));

    const box = screen.getByPlaceholderText('输入SPARQL查询语句...') as HTMLTextAreaElement;
    expect(box.value).toContain(`GRAPH <${ADH}ds:0>`);
    expect(box.value).toContain('adh:TaskFlow');
    expect(box.value).toContain('adh:stepAction');
    // 前缀由服务端注入：示例里不得自带 PREFIX（那是第二份真值源）
    expect(box.value).not.toMatch(/PREFIX/i);
  });

  it('刷新画布后旧高亮必须作废（它是按旧节点集算的）', async () => {
    post.mockResolvedValue({ data: { records: [{ s: `${ADH}obj:case` }] } });
    render(<ModelGraphTab {...BASE} />);
    await openPanel();
    typeQuery('SELECT ?s WHERE { ?s a adh:Object }');
    await run();
    await waitFor(() => expect(lastHighlight().size).toBe(1));

    await userEvent.click(screen.getByRole('button', { name: '刷新' }));
    await waitFor(() => expect(lastHighlight().size).toBe(0));
  });

  it('没有 graph:manage 权限码就不渲染入口（POST /graph/query 归 graph:manage）', async () => {
    h.hasPerm.mockReturnValue(false);
    render(<ModelGraphTab {...BASE} />);
    expect(screen.queryByRole('button', { name: 'SPARQL 查线路' })).toBeNull();
    await waitFor(() => expect(h.fetchGraphData).toHaveBeenCalled());
  });
});

/**
 * 预算与截断提示回归（TaskFlow / FlowStep 补上）。
 *
 * 实测缺陷：联耀业务本体按模型聚焦全图 1468 节点，前端预算 1200 时后端 nodes[:limit]
 * 把任务流砍到 22/51、流程步骤砍到 0/122，响应里没有任何字段能区分「本模型没有」
 * 与「预算装不下被砍了」。拍板：模型聚焦视图抬预算到 2000 + 截断事实显式提示。
 */
describe('ModelGraphTab · 预算与截断提示', () => {
  it('模型聚焦时预算抬到 2000（沿用 1200 会把任务流/流程步骤整类静默砍掉）', async () => {
    render(<ModelGraphTab {...BASE} />);
    await waitFor(() => expect(h.fetchGraphData).toHaveBeenCalled());
    const opts = h.fetchGraphData.mock.calls[0][0];
    expect(opts.limit).toBe(2000);
    expect(opts.modelId).toBe(BASE.modelId);
  });

  it('后端带回截断事实时显式提示数量与按类型分布（类型用业务名，按数量降序）', async () => {
    h.graphData = {
      ...GRAPH,
      truncated_nodes: 151,
      truncated_edges: 523,
      dropped_by_type: { TaskFlow: 29, FlowStep: 122 },
    };
    render(<ModelGraphTab {...BASE} />);

    expect(await screen.findByTestId('graph-truncated-notice')).toBeInTheDocument();
    expect(screen.getByText('图已截断：另有 151 个节点未画出（流程步骤 122、任务流 29）'))
      .toBeInTheDocument();
    expect(screen.getByText('另有 523 条关系未画出')).toBeInTheDocument();
  });

  it('没截断时不提示（不得误报）', async () => {
    h.graphData = { ...GRAPH, truncated_nodes: 0, truncated_edges: 0, dropped_by_type: {} };
    render(<ModelGraphTab {...BASE} />);
    await waitFor(() => expect(h.fetchGraphData).toHaveBeenCalled());
    expect(screen.queryByTestId('graph-truncated-notice')).toBeNull();
  });

  it('后端没带回截断字段（旧响应/其它视图）时也不提示', async () => {
    render(<ModelGraphTab {...BASE} />);
    await waitFor(() => expect(h.fetchGraphData).toHaveBeenCalled());
    expect(screen.queryByTestId('graph-truncated-notice')).toBeNull();
  });
});
