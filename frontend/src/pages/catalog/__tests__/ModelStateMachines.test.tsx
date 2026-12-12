import { cleanup, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ModelStateMachinesTab } from '../ModelAssetTabs';

/**
 * 对象级状态流转页签：规范形态 `state_machines[]`（多维度 + 组合派生 + 显式状态字典）。
 *
 * 历史缺陷：页签只读写单数 `state_machine`，而 canonical 已落 `state_machines[]`，
 * 结果是计数恒为 0、已落的状态维度在 UI 上完全不可见，编辑还会把 `states[]` 整体覆盖丢。
 * 这里锁住：
 *   1. 多维度逐条渲染，计数与行数同口径（不再恒 0）；
 *   2. 组合派生（properties[] + derivation + states[]）渲染出属性拼接、派生规则与状态清单；
 *   3. 保存一律写 `state_machines[]` 并删除存量单数（迁移），且不丢 `states[]`/未知键；
 *   4. 结构非法项显式报错并禁止保存（不静默丢）；
 *   5. 本地校验与后端 `validate_state_machines` 同口径（缺属性/缺派生规则/维度重复/属性被占用）。
 */

vi.mock('@/api/ontology', () => ({ ontologyApi: {} }));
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

const USER = {
  key: 'user',
  display_name: '用户',
  actions: [{ key: 'user.freeze', label: '冻结账号' }],
  properties: [
    { name: '账号状态', column: 't_user.status', enum: { 0: '正常', 1: '冻结' } },
    { name: '是否已发布', column: 't_user.published' },
    { name: '状态', column: 't_user.state' },
  ],
};

const ACCOUNT_DIM = {
  dimension: '账号状态',
  property: '账号状态',
  transitions: [{ from: '正常', to: '冻结', trigger: '风控命中', by_action: 'user.freeze' }],
};

const RELEASE_DIM = {
  dimension: '发布状态',
  properties: ['是否已发布', '状态'],
  derivation: '是否已发布=否 且 状态=启用 即为待发布',
  states: [
    { name: '待发布', meaning: '还没上线', is_initial: true },
    { name: '已发布', meaning: '线上可见' },
  ],
  transitions: [{ from: '待发布', to: '已发布', trigger: '发布' }],
};

const docOf = (objects: any[]) => JSON.stringify({ objects }, null, 2);

const savedDoc = (onSave: ReturnType<typeof vi.fn>) => JSON.parse(onSave.mock.calls[0][0]);

beforeEach(() => {
  vi.clearAllMocks();
  vi.spyOn(window, 'confirm').mockReturnValue(true);
});
afterEach(() => {
  vi.restoreAllMocks();
  cleanup();
});

describe('状态流转页签（state_machines[] 多维度）', () => {
  it('同一对象的多个状态维度逐条渲染，计数不再恒为 0', () => {
    render(<ModelStateMachinesTab jsonContent={docOf([{ ...USER, state_machines: [ACCOUNT_DIM, RELEASE_DIM] }])} onSave={vi.fn()} />);
    expect(screen.getByText('2 个状态维度')).toBeInTheDocument();
    // 维度名与流转属性同名时会出现两次（维度徽标 + 属性徽标），按出现次数断言
    expect(screen.getAllByText('账号状态').length).toBeGreaterThan(0);
    expect(screen.getByText('发布状态')).toBeInTheDocument();
    expect(screen.getByText('正常 → 冻结')).toBeInTheDocument();
    expect(screen.getByText('待发布 → 已发布')).toBeInTheDocument();
  });

  it('组合派生维度渲染属性拼接、派生规则与状态清单（含初始态）', () => {
    render(<ModelStateMachinesTab jsonContent={docOf([{ ...USER, state_machines: [RELEASE_DIM] }])} onSave={vi.fn()} />);
    expect(screen.getByText('是否已发布 + 状态')).toBeInTheDocument();
    expect(screen.getByText('组合派生')).toBeInTheDocument();
    expect(screen.getByText(/是否已发布=否 且 状态=启用/)).toBeInTheDocument();
    // 状态清单里的初始态/终态都要看得见（只看 transitions 会把没有入边/出边的状态整条丢掉）
    expect(screen.getByText(/待发布（初始态）：还没上线/)).toBeInTheDocument();
    expect(screen.getByText(/已发布：线上可见/)).toBeInTheDocument();
  });

  it('保存写 state_machines[] 且保留 states[] 与未知键', async () => {
    const onSave = vi.fn();
    const withExtra = { ...RELEASE_DIM, note: '外部备注（前端不认识的键不能被抹掉）' };
    render(<ModelStateMachinesTab jsonContent={docOf([{ ...USER, state_machines: [withExtra] }])} onSave={onSave} />);
    await userEvent.click(screen.getByTitle('编辑'));
    const trigger = screen.getAllByDisplayValue('发布')[0];
    await userEvent.clear(trigger);
    await userEvent.type(trigger, '人工发布');
    await userEvent.click(screen.getByRole('button', { name: '保存' }));
    expect(onSave).toHaveBeenCalledTimes(1);
    const sm = savedDoc(onSave).objects[0].state_machines[0];
    expect(sm.properties).toEqual(['是否已发布', '状态']);
    expect(sm.derivation).toBe(RELEASE_DIM.derivation);
    expect(sm.states).toEqual(RELEASE_DIM.states);
    expect(sm.note).toBe('外部备注（前端不认识的键不能被抹掉）');
    expect(sm.transitions[0].trigger).toBe('人工发布');
  });

  it('存量单数 state_machine 迁移进数组并删除（并存会被服务端判 error）', async () => {
    const onSave = vi.fn();
    render(<ModelStateMachinesTab jsonContent={docOf([{ ...USER, state_machine: ACCOUNT_DIM }])} onSave={onSave} />);
    expect(screen.getByText(/仍在用旧版单数 state_machine/)).toBeInTheDocument();
    await userEvent.click(screen.getByTitle('编辑'));
    await userEvent.click(screen.getByRole('button', { name: '保存' }));
    const obj = savedDoc(onSave).objects[0];
    expect(obj.state_machine).toBeUndefined();
    expect(obj.state_machines).toHaveLength(1);
    expect(obj.state_machines[0].property).toBe('账号状态');
    expect(obj.state_machines[0].transitions[0].by_action).toBe('user.freeze');
  });

  it('删除只删被选中的那个维度，其余维度原样保留', async () => {
    const onSave = vi.fn();
    render(<ModelStateMachinesTab jsonContent={docOf([{ ...USER, state_machines: [ACCOUNT_DIM, RELEASE_DIM] }])} onSave={onSave} />);
    await userEvent.click(screen.getAllByTitle('删除')[1]);
    expect(onSave).toHaveBeenCalledTimes(1);
    const list = savedDoc(onSave).objects[0].state_machines;
    expect(list).toHaveLength(1);
    expect(list[0]).toEqual(ACCOUNT_DIM);
  });

  it('结构非法项显式报错并禁止保存，不得静默丢弃', async () => {
    const onSave = vi.fn();
    render(<ModelStateMachinesTab jsonContent={docOf([{ ...USER, state_machines: [ACCOUNT_DIM, 'oops'] }])} onSave={onSave} />);
    expect(screen.getByText('2 个状态维度')).toBeInTheDocument();
    expect(screen.getByText(/结构非法.*user#2/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: '新建状态流转' }));
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();
    expect(screen.getByText(/结构非法/)).toBeInTheDocument();
  });

  it('新建时未选流转属性不得保存（与后端同口径的本地校验）', async () => {
    const onSave = vi.fn();
    render(<ModelStateMachinesTab jsonContent={docOf([{ ...USER, state_machines: [ACCOUNT_DIM] }])} onSave={onSave} />);
    await userEvent.click(screen.getByRole('button', { name: '新建状态流转' }));
    expect(screen.getByText(/未选择流转属性/)).toBeInTheDocument();
    expect(screen.getByText(/至少需要 1 条状态迁移/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();
  });

  it('组合派生缺派生规则必须报错并禁存', async () => {
    const onSave = vi.fn();
    const noDerivation = { ...RELEASE_DIM, derivation: '' };
    render(<ModelStateMachinesTab jsonContent={docOf([{ ...USER, state_machines: [noDerivation] }])} onSave={onSave} />);
    await userEvent.click(screen.getByTitle('编辑'));
    expect(screen.getByText(/组合派生必须填写派生规则/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();
  });

  it('状态维度重名必须报错并禁存', async () => {
    const onSave = vi.fn();
    const dupDim = { dimension: '账号状态', property: '是否已发布', transitions: [{ from: '正常', to: '冻结' }] };
    render(<ModelStateMachinesTab jsonContent={docOf([{ ...USER, state_machines: [ACCOUNT_DIM, dupDim] }])} onSave={onSave} />);
    await userEvent.click(screen.getAllByTitle('编辑')[1]);
    expect(screen.getByText(/状态维度「账号状态」与本对象其它维度重复/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();
  });

  it('同一属性被两个状态维度共用必须报错并禁存', async () => {
    const onSave = vi.fn();
    const shareProp = { dimension: '发布状态', property: '账号状态', transitions: [{ from: '正常', to: '冻结' }] };
    render(<ModelStateMachinesTab jsonContent={docOf([{ ...USER, state_machines: [ACCOUNT_DIM, shareProp] }])} onSave={onSave} />);
    await userEvent.click(screen.getAllByTitle('编辑')[1]);
    expect(screen.getByText(/属性 账号状态 已被本对象其它状态维度占用/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();
  });

  it('只读态不给编辑/删除入口', () => {
    render(<ModelStateMachinesTab jsonContent={docOf([{ ...USER, state_machines: [ACCOUNT_DIM, RELEASE_DIM] }])} onSave={vi.fn()} readonly />);
    expect(screen.getByText('2 个状态维度')).toBeInTheDocument();
    expect(screen.queryByTitle('编辑')).toBeNull();
    expect(screen.queryByTitle('删除')).toBeNull();
    expect(screen.queryByRole('button', { name: '新建状态流转' })).toBeNull();
  });
});
