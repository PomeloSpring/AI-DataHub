import { cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ModelActionsTab, ModelEdgeCasesTab, ModelStateMachinesTab } from '../ModelAssetTabs';
import { toast } from '@/lib/toast';

/**
 * 写入口与读边界必须用同一套对象身份口径（`ontologyObjects.findObjectIndex`）。
 *
 * 历史缺陷：读边界用 `resolveObjectKey` 归一旧字段名（清单里看得见 `case_stat`），
 * 写入口却按 `o.key === key` 找 → 存量 doc 只有 `object_key` 时永远找不到 →
 * 弹窗照常关闭、还把内容没变的整份 doc 提交上去并提示「保存成功」（假成功，改动全丢）。
 * 这里锁住：
 *   1. 只有 object_key/name 的存量对象，行为 / 状态流转 / 长尾边界三个页签都能真正写进去；
 *   2. 写入口定位不到对象时显式报错且**不发保存**（不假成功）；
 *   3. 结构非法项存在时删除不发未变更的保存，并显式告知原因（不是静默无反应）；
 *   4. 无法展示的对象（不是对象 / 缺身份）必须在页签顶部点名，不得静默消失。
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

/** 存量源本体形态：只有 object_key / name，没有 canonical key / display_name */
const LEGACY = {
  object_key: 'case_stat',
  name: '案例统计',
  properties: [{ name: '账号状态', column: 't_case.status', enum: { 0: '正常', 1: '冻结' } }],
  actions: [{ key: 'case.freeze', label: '冻结案例', nature: 'static', effect: '把案例置为冻结' }],
  state_machines: [{
    dimension: '账号状态',
    property: '账号状态',
    transitions: [{ from: '正常', to: '冻结', trigger: '风控命中' }],
  }],
  edge_cases: [{
    name: '退款超时',
    situation: '超过 24 小时未到账',
    handling: '转人工',
  }],
};

const docOf = (objects: any[], rules: any[] = []) => JSON.stringify({ objects, rules }, null, 2);

const savedDoc = (onSave: ReturnType<typeof vi.fn>) => JSON.parse(onSave.mock.calls[0][0]);

beforeEach(() => {
  vi.clearAllMocks();
  vi.spyOn(window, 'confirm').mockReturnValue(true);
});
afterEach(() => {
  vi.restoreAllMocks();
  cleanup();
});

describe('写入口对象身份口径（与读边界同一份 findObjectIndex）', () => {
  it('状态流转：只有 object_key 的对象也能保存（不再静默丢改动）', async () => {
    const onSave = vi.fn();
    render(<ModelStateMachinesTab jsonContent={docOf([LEGACY])} onSave={onSave} />);
    await userEvent.click(screen.getByTitle('编辑'));
    const trigger = screen.getAllByDisplayValue('风控命中')[0];
    await userEvent.clear(trigger);
    await userEvent.type(trigger, '人工冻结');
    await userEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: '保存' }));
    expect(onSave).toHaveBeenCalledTimes(1);
    const obj = savedDoc(onSave).objects[0];
    expect(obj.object_key).toBe('case_stat');   // 写回的是原始 doc，身份字段不被改写
    expect(obj.state_machines[0].transitions[0].trigger).toBe('人工冻结');
  });

  it('状态流转：只有 object_key 的对象也能删除', async () => {
    const onSave = vi.fn();
    render(<ModelStateMachinesTab jsonContent={docOf([LEGACY])} onSave={onSave} />);
    await userEvent.click(screen.getByTitle('删除'));
    expect(onSave).toHaveBeenCalledTimes(1);
    expect(savedDoc(onSave).objects[0].state_machines).toBeUndefined();
  });

  it('行为页签：只有 object_key 的对象也能保存', async () => {
    const onSave = vi.fn();
    render(<ModelActionsTab jsonContent={docOf([LEGACY])} onSave={onSave} />);
    await userEvent.click(screen.getByTitle('编辑'));
    const dialog = screen.getByRole('dialog');
    const label = within(dialog).getByDisplayValue('冻结案例');
    await userEvent.clear(label);
    await userEvent.type(label, '冻结案例（风控）');
    await userEvent.click(within(dialog).getByRole('button', { name: '保存' }));
    expect(onSave).toHaveBeenCalledTimes(1);
    expect(savedDoc(onSave).objects[0].actions[0].label).toBe('冻结案例（风控）');
  });

  it('行为页签：只有 object_key 的对象也能删除', async () => {
    const onSave = vi.fn();
    render(<ModelActionsTab jsonContent={docOf([LEGACY])} onSave={onSave} />);
    await userEvent.click(screen.getByTitle('删除'));
    expect(onSave).toHaveBeenCalledTimes(1);
    expect(savedDoc(onSave).objects[0].actions).toEqual([]);
  });

  it('长尾边界：只有 object_key 的对象也能保存', async () => {
    const onSave = vi.fn();
    render(<ModelEdgeCasesTab jsonContent={docOf([LEGACY])} onSave={onSave} />);
    await userEvent.click(screen.getByTitle('编辑'));
    const dialog = screen.getByRole('dialog');
    const handling = within(dialog).getByDisplayValue('转人工');
    await userEvent.clear(handling);
    await userEvent.type(handling, '转人工核实并补偿');
    await userEvent.click(within(dialog).getByRole('button', { name: '保存' }));
    expect(onSave).toHaveBeenCalledTimes(1);
    expect(savedDoc(onSave).objects[0].edge_cases[0].handling).toBe('转人工核实并补偿');
  });

  it('长尾边界：只有 object_key 的对象也能删除', async () => {
    const onSave = vi.fn();
    render(<ModelEdgeCasesTab jsonContent={docOf([LEGACY])} onSave={onSave} />);
    await userEvent.click(screen.getByTitle('删除'));
    expect(onSave).toHaveBeenCalledTimes(1);
    expect(savedDoc(onSave).objects[0].edge_cases).toBeUndefined();
  });

  it('状态流转：写入口定位不到对象时显式报错且不发保存（不假成功）', async () => {
    const onSave = vi.fn();
    const { rerender } = render(<ModelStateMachinesTab jsonContent={docOf([LEGACY])} onSave={onSave} />);
    await userEvent.click(screen.getByTitle('编辑'));
    // 弹窗开着时 doc 被换掉（刷新/切草案）：对象已不在 doc 里，写入口必须显式失败
    rerender(<ModelStateMachinesTab jsonContent={docOf([])} onSave={onSave} />);
    await userEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: '保存' }));
    expect(onSave).not.toHaveBeenCalled();
    expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('case_stat'));
  });

  it('行为页签：写入口定位不到对象时同样显式报错且不发保存', async () => {
    const onSave = vi.fn();
    const { rerender } = render(<ModelActionsTab jsonContent={docOf([LEGACY])} onSave={onSave} />);
    await userEvent.click(screen.getByTitle('编辑'));
    rerender(<ModelActionsTab jsonContent={docOf([])} onSave={onSave} />);
    await userEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: '保存' }));
    expect(onSave).not.toHaveBeenCalled();
    expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('case_stat'));
  });

  it('结构非法项存在时删除不发未变更的保存，并显式告知原因', async () => {
    const onSave = vi.fn();
    render(<ModelStateMachinesTab
      jsonContent={docOf([{ ...LEGACY, state_machines: [LEGACY.state_machines[0], 'oops'] }])}
      onSave={onSave} />);
    expect(screen.getByText(/结构非法.*case_stat#2/)).toBeInTheDocument();
    await userEvent.click(screen.getByTitle('删除'));
    expect(onSave).not.toHaveBeenCalled();
    expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('结构非法'));
  });

  it('无法展示的对象在页签顶部点名，不得静默消失', () => {
    render(<ModelStateMachinesTab
      jsonContent={JSON.stringify({ objects: [LEGACY, { display_name: '无身份对象' }, 'oops'] })}
      onSave={vi.fn()} />);
    expect(screen.getByText(/有 2 个对象无法定位/)).toBeInTheDocument();
    expect(screen.getByText(/objects\[1\]、objects\[2\]/)).toBeInTheDocument();
    // 可展示的对象照常渲染（只点名被剔除的那两个）
    expect(screen.getByText('案例统计')).toBeInTheDocument();
  });
});
