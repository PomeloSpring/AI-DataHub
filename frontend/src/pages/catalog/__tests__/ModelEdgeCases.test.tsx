import { cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ModelEdgeCasesTab } from '../ModelAssetTabs';

/**
 * 对象级长尾边界页签（`objects[].edge_cases[]`）：异常/罕见情况下业务怎么处理。
 *
 * 历史缺口：doc 里早就有 edge_cases（联耀业务本体 65 条），图谱与 knowledge_search 都在消费，
 * 但建模工作台左侧清单没有入口、也没有编辑页签 —— 声明只能靠手改 canonical JSON，
 * 界面上「看不见也改不了」。这里锁住：
 *   1. 多对象逐条渲染，计数与行数同口径（不再恒 0）；
 *   2. 本地校验与后端 `validate_edge_cases` 同口径（对象必选 / name 对象内唯一 / situation / handling 必填 /
 *      related_states ⊆ 状态机状态名 / related_rules ⊆ 规则 key）；
 *   3. 结构非法项（非对象项、非数组 related_*）显式报错并禁存，原值不静默丢；
 *   4. 悬空引用禁存，但悬空项仍进选项（否则用户无法取消勾选）；
 *   5. 编辑器不管理的键原样回写并在卡片上显式告知；
 *   6. 只读态不给任何写入口。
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
  state_machines: [{
    dimension: '账号状态',
    property: '账号状态',
    states: [{ name: '正常', meaning: '可用' }, { name: '冻结' }],
    transitions: [{ from: '正常', to: '冻结', trigger: '风控命中' }],
  }],
};

const ORDER = { key: 'order', display_name: '订单' };

const RULES = [{ key: 'r_refund_sla', statement: '退款必须在 24 小时内到账' }];

const EC_REFUND = {
  name: '退款超时',
  situation: '退款发起后超过 24 小时仍未到账',
  handling: '转人工核实并补偿',
  related_states: ['冻结'],
  related_rules: ['r_refund_sla'],
};

const EC_DUP = {
  name: '重复下单',
  situation: '同一用户 1 分钟内下两单',
  handling: '保留后一单并告警',
};

const docOf = (objects: any[], rules: any[] = RULES) => JSON.stringify({ objects, rules }, null, 2);

const savedDoc = (onSave: ReturnType<typeof vi.fn>) => JSON.parse(onSave.mock.calls[0][0]);

/** 选项行（label + value 两个 span 同带 title，悬空项两者同值，故取第一个） */
const optionRow = (title: string) => screen.getAllByTitle(title)[0].closest('label') as HTMLElement;

beforeEach(() => {
  vi.clearAllMocks();
  vi.spyOn(window, 'confirm').mockReturnValue(true);
});
afterEach(() => {
  vi.restoreAllMocks();
  cleanup();
});

describe('长尾边界页签（objects[].edge_cases[]）', () => {
  it('多对象逐条渲染，计数与行数同口径（不再恒 0）', () => {
    render(<ModelEdgeCasesTab
      jsonContent={docOf([{ ...USER, edge_cases: [EC_REFUND] }, { ...ORDER, edge_cases: [EC_DUP] }])}
      onSave={vi.fn()} />);
    expect(screen.getByText('2 条长尾边界')).toBeInTheDocument();
    expect(screen.getByText('退款超时')).toBeInTheDocument();
    expect(screen.getByText('重复下单')).toBeInTheDocument();
    // 所属对象用业务名展示（ui-resource-display），key 只作次要信息
    expect(screen.getByText('订单')).toBeInTheDocument();
    expect(screen.getByText(/情形：退款发起后超过 24 小时仍未到账/)).toBeInTheDocument();
    expect(screen.getByText(/处置：转人工核实并补偿/)).toBeInTheDocument();
    expect(screen.getByText(/相关状态：冻结/)).toBeInTheDocument();
    expect(screen.getByText(/相关规则：r_refund_sla/)).toBeInTheDocument();
  });

  it('无声明时给空态提示而不是空白', () => {
    render(<ModelEdgeCasesTab jsonContent={docOf([USER, ORDER])} onSave={vi.fn()} />);
    expect(screen.getByText('0 条长尾边界')).toBeInTheDocument();
    expect(screen.getByText('本模型暂无长尾边界声明')).toBeInTheDocument();
  });

  it('保存保留编辑器不管理的键，并在卡片上显式告知', async () => {
    const onSave = vi.fn();
    const withExtra = { ...EC_REFUND, related_objects: ['order'], severity: 'high' };
    render(<ModelEdgeCasesTab jsonContent={docOf([{ ...USER, edge_cases: [withExtra] }])} onSave={onSave} />);
    expect(screen.getByText(/含编辑器不管理的字段.*related_objects、severity/)).toBeInTheDocument();
    await userEvent.click(screen.getByTitle('编辑'));
    await userEvent.click(screen.getByRole('button', { name: '保存' }));
    expect(onSave).toHaveBeenCalledTimes(1);
    const ec = savedDoc(onSave).objects[0].edge_cases[0];
    expect(ec.related_objects).toEqual(['order']);
    expect(ec.severity).toBe('high');
    expect(ec.related_states).toEqual(['冻结']);
    expect(ec.related_rules).toEqual(['r_refund_sla']);
  });

  it('新建：缺名称/情形/处置一律禁存（与后端同口径）', async () => {
    const onSave = vi.fn();
    render(<ModelEdgeCasesTab jsonContent={docOf([{ ...USER, edge_cases: [EC_REFUND] }])} onSave={onSave} />);
    await userEvent.click(screen.getByRole('button', { name: '新建长尾边界' }));
    expect(screen.getByText('名称不能为空')).toBeInTheDocument();
    expect(screen.getByText('缺情形（什么情况下会发生）')).toBeInTheDocument();
    expect(screen.getByText('缺处置（业务上怎么处理）')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();

    const boxes = within(screen.getByRole('dialog')).getAllByRole('textbox');
    await userEvent.type(boxes[0], '库存为负');
    await userEvent.type(boxes[1], '并发扣减导致库存小于 0');
    await userEvent.type(boxes[2], '以实际发货数回补');
    expect(screen.getByRole('button', { name: '保存' })).toBeEnabled();
    await userEvent.click(screen.getByRole('button', { name: '保存' }));
    const list = savedDoc(onSave).objects[0].edge_cases;
    expect(list).toHaveLength(2);
    // 空的相关状态/规则不写空数组（服务端按缺失处理，不制造噪声字段）
    expect(list[1]).toEqual({ name: '库存为负', situation: '并发扣减导致库存小于 0', handling: '以实际发货数回补' });
  });

  it('同一对象内名称重复必须禁存（后端按对象内唯一判）', async () => {
    render(<ModelEdgeCasesTab
      jsonContent={docOf([{ ...USER, edge_cases: [EC_REFUND, { ...EC_DUP, name: '退款超时' }] }])}
      onSave={vi.fn()} />);
    await userEvent.click(screen.getAllByTitle('编辑')[1]);
    expect(screen.getByText(/长尾边界名称重复：退款超时/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();
  });

  it('悬空引用禁存，但悬空项仍进选项以便取消勾选', async () => {
    const onSave = vi.fn();
    const dangling = { ...EC_REFUND, related_states: ['已注销'], related_rules: ['r_missing'] };
    render(<ModelEdgeCasesTab jsonContent={docOf([{ ...USER, edge_cases: [dangling] }])} onSave={onSave} />);
    // 卡片上就标红，不等用户点开才说
    expect(screen.getByText(/引用悬空：已注销、r_missing/)).toBeInTheDocument();
    await userEvent.click(screen.getByTitle('编辑'));
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();

    const dialog = screen.getByRole('dialog');
    await userEvent.click(within(optionRow('已注销')).getByRole('checkbox'));
    await userEvent.click(within(optionRow('r_missing')).getByRole('checkbox'));
    expect(within(dialog).getByRole('button', { name: '保存' })).toBeEnabled();
    await userEvent.click(within(dialog).getByRole('button', { name: '保存' }));
    const ec = savedDoc(onSave).objects[0].edge_cases[0];
    expect(ec.related_states).toBeUndefined();
    expect(ec.related_rules).toBeUndefined();
  });

  it('结构非法项显式报错并禁存，不得静默丢弃', async () => {
    const onSave = vi.fn();
    render(<ModelEdgeCasesTab
      jsonContent={docOf([{ ...USER, edge_cases: [EC_REFUND, 'oops'] }])} onSave={onSave} />);
    expect(screen.getByText('2 条长尾边界')).toBeInTheDocument();
    expect(screen.getAllByText(/结构非法：user#2/).length).toBeGreaterThan(0);
    await userEvent.click(screen.getByRole('button', { name: '新建长尾边界' }));
    // 弹窗里也要看得到禁存原因（不能只是按钮灰着）
    expect(screen.getAllByText(/结构非法：user#2/).length).toBeGreaterThan(1);
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();
    expect(onSave).not.toHaveBeenCalled();
  });

  it('edge_cases 不是数组时按对象报错，不当成 0 条', () => {
    render(<ModelEdgeCasesTab
      jsonContent={docOf([{ ...USER, edge_cases: { name: 'x' } }])} onSave={vi.fn()} />);
    expect(screen.getByText('0 条长尾边界')).toBeInTheDocument();
    expect(screen.getByText(/结构非法：user$/)).toBeInTheDocument();
  });

  it('related_states 不是数组：显式报错，用户勾选后转成数组再保存', async () => {
    const onSave = vi.fn();
    const rawStates = { ...EC_REFUND, related_states: '冻结' };
    render(<ModelEdgeCasesTab jsonContent={docOf([{ ...USER, edge_cases: [rawStates] }])} onSave={onSave} />);
    expect(screen.getByText(/结构非法：related_states/)).toBeInTheDocument();
    await userEvent.click(screen.getByTitle('编辑'));
    expect(screen.getByRole('button', { name: '保存' })).toBeDisabled();
    await userEvent.click(within(optionRow('冻结')).getByRole('checkbox'));
    expect(screen.getByRole('button', { name: '保存' })).toBeEnabled();
    await userEvent.click(screen.getByRole('button', { name: '保存' }));
    expect(savedDoc(onSave).objects[0].edge_cases[0].related_states).toEqual(['冻结']);
  });

  it('删除只删被选中的那条，其余条目原样保留', async () => {
    const onSave = vi.fn();
    render(<ModelEdgeCasesTab
      jsonContent={docOf([{ ...USER, edge_cases: [EC_REFUND, EC_DUP] }])} onSave={onSave} />);
    await userEvent.click(screen.getAllByTitle('删除')[0]);
    expect(onSave).toHaveBeenCalledTimes(1);
    const list = savedDoc(onSave).objects[0].edge_cases;
    expect(list).toHaveLength(1);
    expect(list[0]).toEqual(EC_DUP);
  });

  it('只读态不给编辑/删除/新建入口', () => {
    render(<ModelEdgeCasesTab
      jsonContent={docOf([{ ...USER, edge_cases: [EC_REFUND] }])} onSave={vi.fn()} readonly />);
    expect(screen.getByText('1 条长尾边界')).toBeInTheDocument();
    expect(screen.queryByTitle('编辑')).toBeNull();
    expect(screen.queryByTitle('删除')).toBeNull();
    expect(screen.queryByRole('button', { name: '新建长尾边界' })).toBeNull();
  });
});
