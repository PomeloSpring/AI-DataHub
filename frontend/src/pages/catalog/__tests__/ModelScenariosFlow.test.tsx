import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ModelScenariosTab } from '../ModelAssetTabs';

/**
 * 场景页签的任务流（`scenarios[].flow[]`）编辑器。
 *
 * 历史缺陷：canonical doc 里早就落了 flow（联耀业务本体 51 场景 / 51 条 flow / 122 步），
 * 但 UI 一条都看不到 —— 只能看图谱节点或 canonical JSON。人在建模时看不见任务流，
 * 就无法维护「这一步谁做、产出给谁」，知识库上云渲染的串联口径也就无人校对。
 *
 * 这里锁住：
 *   1. 卡片只读展示任务流（步数徽标 / 动作业务名 / 用途 / 产出 / 依赖 / 规则门）；
 *   2. 保存把 flow 写回并按当前顺序重排 order=1..N，未知键（perm_code/channel…）不静默抹掉；
 *   3. 本地校验与后端 `ontology_service._flow_issues` 同口径（动作悬空 / 未列 uses_actions /
 *      缺用途 / 规则门悬空 / consumes 无更早 produces / 步骤非对象），有问题必须禁存；
 *   4. 结构非法项显式报错，不静默丢弃；删空步骤 = 不写 flow 键（空数组服务端判 error）。
 */

vi.mock('@/api/ontology', () => ({
  ontologyApi: { list: vi.fn().mockResolvedValue({ data: { items: [] } }) },
}));
vi.mock('@/api/client', () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));
vi.mock('@/components/graph/KnowledgeGraph', () => ({ default: () => null, NODE_CONFIG: {} }));
vi.mock('@/stores/graphStore', () => ({
  useGraphStore: { getState: () => ({ fetchGraphData: vi.fn() }) },
}));
vi.mock('@/lib/toast', () => ({
  toast: Object.assign(vi.fn(), {
    success: vi.fn(), info: vi.fn(), warning: vi.fn(), error: vi.fn(), dismiss: vi.fn(),
  }),
}));

const ORDER = {
  key: 'order',
  display_name: '订单',
  actions: [
    { key: 'order.create', label: '创建订单', nature: 'static' },
    { key: 'order.pay', label: '支付订单', nature: 'static' },
  ],
};

const RULES = [{ key: 'rule.audit', type: 'business_constraint', statement: '大额订单必须复核' }];

const scenario = (over: Record<string, any> = {}) => ({
  key: 'sc.pay',
  title: '订单支付',
  goal: '把订单付掉',
  uses_objects: ['order'],
  uses_actions: ['order.create', 'order.pay'],
  uses_rules: ['rule.audit'],
  ...over,
});

const docOf = (scenarios: any[]) =>
  JSON.stringify({ objects: [ORDER], rules: RULES, scenarios }, null, 2);

const savedDoc = (onSave: ReturnType<typeof vi.fn>) => JSON.parse(onSave.mock.calls[0][0]);

beforeEach(() => {
  vi.clearAllMocks();
  vi.spyOn(window, 'confirm').mockReturnValue(true);
});
afterEach(() => {
  vi.restoreAllMocks();
  cleanup();
});

describe('场景页签 · 任务流（flow）编辑器', () => {
  it('卡片展示已有任务流：步数徽标 + 动作业务名 + 用途 + 产出/依赖/规则门', () => {
    render(<ModelScenariosTab jsonContent={docOf([scenario({
      flow: [
        { order: 1, action: 'order.create', purpose: '先建单', produces: '订单号' },
        { order: 2, action: 'order.pay', purpose: '再付款', consumes: '订单号', gated_by: ['rule.audit'] },
      ],
    })])} onSave={vi.fn()} />);

    expect(screen.getByText('任务流 2 步')).toBeInTheDocument();
    expect(screen.getByText('第 1 步')).toBeInTheDocument();
    expect(screen.getByText('创建订单（order）')).toBeInTheDocument();
    expect(screen.getByText('· 先建单')).toBeInTheDocument();
    expect(screen.getByText('产出：订单号')).toBeInTheDocument();
    expect(screen.getByText('依赖：订单号')).toBeInTheDocument();
    expect(screen.getByText('规则门：rule.audit')).toBeInTheDocument();
  });

  it('没有 flow 的场景不渲染任务流区块（问答型场景本来就不该写 flow）', () => {
    render(<ModelScenariosTab jsonContent={docOf([scenario()])} onSave={vi.fn()} />);
    expect(screen.queryByText(/任务流 \d+ 步/)).toBeNull();
  });

  it('保存把 flow 写回：order 重排 1..N，未知键（perm_code/channel）原样保留并显式提醒', async () => {
    const onSave = vi.fn();
    render(<ModelScenariosTab jsonContent={docOf([scenario({
      flow: [
        { order: 1, action: 'order.create', purpose: '先建单', produces: '订单号', perm_code: 'order:write', channel: 'ai' },
        { order: 2, action: 'order.pay', purpose: '再付款', consumes: '订单号' },
      ],
    })])} onSave={onSave} />);

    await userEvent.click(screen.getByTitle('编辑'));
    // 编辑器不管理的键必须显式告知（不静默抹、不静默留）
    expect(screen.getByText(/带编辑器不管理的键/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: '保存' }));

    const sc = savedDoc(onSave).scenarios[0];
    expect(sc.flow).toHaveLength(2);
    expect(sc.flow[0]).toMatchObject({
      order: 1, action: 'order.create', purpose: '先建单', produces: '订单号',
      perm_code: 'order:write', channel: 'ai',
    });
    expect(sc.flow[1]).toMatchObject({ order: 2, action: 'order.pay', purpose: '再付款', consumes: '订单号' });
  });

  it('下移步骤后保存：order 按新顺序重排 1..N', async () => {
    const onSave = vi.fn();
    render(<ModelScenariosTab jsonContent={docOf([scenario({
      flow: [
        { order: 1, action: 'order.create', purpose: '先建单' },
        { order: 2, action: 'order.pay', purpose: '再付款' },
      ],
    })])} onSave={onSave} />);

    await userEvent.click(screen.getByTitle('编辑'));
    await userEvent.click(screen.getAllByTitle('下移')[0]);
    await userEvent.click(screen.getByRole('button', { name: '保存' }));

    const flow = savedDoc(onSave).scenarios[0].flow;
    expect(flow.map((s: any) => [s.order, s.action])).toEqual([[1, 'order.pay'], [2, 'order.create']]);
  });

  it('删空步骤后保存不写 flow 键（空数组服务端判 error）', async () => {
    const onSave = vi.fn();
    render(<ModelScenariosTab jsonContent={docOf([scenario({
      flow: [{ order: 1, action: 'order.create', purpose: '先建单' }],
    })])} onSave={onSave} />);

    await userEvent.click(screen.getByTitle('编辑'));
    await userEvent.click(screen.getByTitle('删除步骤'));
    await userEvent.click(screen.getByRole('button', { name: '保存' }));

    const sc = savedDoc(onSave).scenarios[0];
    expect(sc.flow).toBeUndefined();
    expect('flow' in sc).toBe(false);
  });

  it('新增步骤未填动作/用途必须报错并禁存（与后端同口径的本地校验）', async () => {
    const onSave = vi.fn();
    render(<ModelScenariosTab jsonContent={docOf([scenario()])} onSave={onSave} />);

    await userEvent.click(screen.getByTitle('编辑'));
    await userEvent.click(screen.getByRole('button', { name: '添加步骤' }));

    expect(screen.getByText(/第 1 步缺动作/)).toBeInTheDocument();
    expect(screen.getByText(/第 1 步缺用途/)).toBeInTheDocument();
    expect(screen.getByText(/任务流还有 2 处问题/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();
    expect(onSave).not.toHaveBeenCalled();
  });

  it('步骤动作未列在「使用行为」里必须报错并禁存（两套清单会漂移）', async () => {
    const onSave = vi.fn();
    render(<ModelScenariosTab jsonContent={docOf([scenario({
      uses_actions: ['order.create'],
      flow: [{ order: 1, action: 'order.pay', purpose: '再付款' }],
    })])} onSave={onSave} />);

    await userEvent.click(screen.getByTitle('编辑'));
    expect(screen.getByText(/未列在「使用行为」里/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();
    expect(onSave).not.toHaveBeenCalled();
  });

  it('步骤引用了不存在的行为（悬空引用）必须报错并禁存', async () => {
    const onSave = vi.fn();
    render(<ModelScenariosTab jsonContent={docOf([scenario({
      uses_actions: ['order.create', 'order.ghost'],
      flow: [{ order: 1, action: 'order.ghost', purpose: '不存在的动作' }],
    })])} onSave={onSave} />);

    await userEvent.click(screen.getByTitle('编辑'));
    expect(screen.getByText(/引用了不存在的行为「order.ghost」/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();
  });

  it('步骤要消费的东西没有更早步骤产出必须报错（串联断了）', async () => {
    const onSave = vi.fn();
    render(<ModelScenariosTab jsonContent={docOf([scenario({
      flow: [{ order: 1, action: 'order.create', purpose: '先建单', consumes: '订单号' }],
    })])} onSave={onSave} />);

    await userEvent.click(screen.getByTitle('编辑'));
    expect(screen.getByText(/但更早的步骤没有产出它/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();
  });

  it('规则门不在「使用规则」里必须报错并禁存', async () => {
    const onSave = vi.fn();
    render(<ModelScenariosTab jsonContent={docOf([scenario({
      uses_rules: [],
      flow: [{ order: 1, action: 'order.create', purpose: '先建单', gated_by: ['rule.audit'] }],
    })])} onSave={onSave} />);

    await userEvent.click(screen.getByTitle('编辑'));
    expect(screen.getByText(/规则门「rule.audit」未列在「使用规则」里/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();
  });

  it('结构非法的步骤显式报错并禁存，不得静默丢弃', async () => {
    const onSave = vi.fn();
    render(<ModelScenariosTab jsonContent={docOf([scenario({
      flow: [{ order: 1, action: 'order.create', purpose: '先建单' }, 'oops'],
    })])} onSave={onSave} />);

    // 卡片上就看得见（不是渲染时悄悄滤掉）
    expect(screen.getByText(/第 2 步不是对象结构/)).toBeInTheDocument();

    await userEvent.click(screen.getByTitle('编辑'));
    expect(screen.getAllByText(/第 2 步不是对象结构/).length).toBeGreaterThan(0);
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();
    expect(onSave).not.toHaveBeenCalled();
  });

  it('flow 不是数组时显式报错（服务端判 error），不静默不渲染', () => {
    render(<ModelScenariosTab jsonContent={docOf([scenario({ flow: { steps: [] } })])} onSave={vi.fn()} />);
    expect(screen.getByText(/任务流结构非法/)).toBeInTheDocument();
  });

  it('gated_by 不是数组时显式报错并禁存（服务端会按字符迭代判一堆悬空）', async () => {
    const onSave = vi.fn();
    render(<ModelScenariosTab jsonContent={docOf([scenario({
      flow: [{ order: 1, action: 'order.create', purpose: '先建单', gated_by: 'rule.audit' }],
    })])} onSave={onSave} />);

    await userEvent.click(screen.getByTitle('编辑'));
    expect(screen.getByText(/「受规则约束」不是数组/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();
  });

  it('只读态不给编辑/删除入口，但任务流仍然看得见', () => {
    render(<ModelScenariosTab jsonContent={docOf([scenario({
      flow: [{ order: 1, action: 'order.create', purpose: '先建单' }],
    })])} onSave={vi.fn()} readonly />);
    expect(screen.getByText('任务流 1 步')).toBeInTheDocument();
    expect(screen.queryByTitle('编辑')).toBeNull();
    expect(screen.queryByTitle('删除')).toBeNull();
  });
});
