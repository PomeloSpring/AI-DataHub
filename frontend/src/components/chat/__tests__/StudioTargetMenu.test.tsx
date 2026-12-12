// Studio 输入框「@」目标资源面板的契约：两段式（先选类型 → 输入名称关键字搜索）。
//
// 锁四件事：
// * **不展开全量**：关键字为空时面板只给「请输入名称关键字」的提示，哪怕 items 里有数据也不渲染
//   （服务端空关键字直接 400，前端不得留一条「不带关键字列全部」的旁路）；
// * **类型先选**：`@` 后先出类型菜单，类型名命中别名即进第二段；
// * **不给假选项**：不可用的类型如实列出并带原因（权限问题），不是静默少返；
// * **显示用 name**：条目展示业务名，不显裸 id（ui-resource-display §1）。
import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import StudioTargetMenu, {
  studioQueryOf, stripStudioToken, applyStudioKind,
  type StudioTargetItem, type StudioTargetKind,
} from '../StudioTargetMenu';

const KINDS: StudioTargetKind[] = [
  { kind: 'ontology_model', label: '本体', available: true, reason: '' },
  { kind: 'ontology_object', label: '本体对象', available: true, reason: '' },
  { kind: 'dashboard', label: '看板', available: true, reason: '' },
  { kind: 'dataset', label: '数据集', available: false, reason: '当前角色未授予「dataset:read」权限' },
  { kind: 'knowledge_base', label: '知识库', available: true, reason: '' },
];

const ITEMS: StudioTargetItem[] = [
  { id: 12, name: '销售总览看板', extra: '按月汇总' },
  { id: 13, name: '销售明细看板', executable: false },
];

describe('studioQueryOf / applyStudioKind / stripStudioToken — 两段式解析', () => {
  it('只打了 @ 或类型名片段：停在阶段 1（还没选定类型）', () => {
    expect(studioQueryOf('@', 1)).toEqual({ token: '', kind: null, keyword: '' });
    expect(studioQueryOf('@看', 2)).toEqual({ token: '看', kind: null, keyword: '看' });
  });

  it('类型名命中别名即进阶段 2（关键字为空）', () => {
    expect(studioQueryOf('@看板', 3)).toEqual({ token: '看板', kind: 'dashboard', keyword: '' });
    expect(studioQueryOf('@dashboard', 10)).toEqual({ token: 'dashboard', kind: 'dashboard', keyword: '' });
    // 中文紧挨着前文也算（中文输入没有分词空格）
    expect(studioQueryOf('帮我改一下@看板', 8)?.kind).toBe('dashboard');
  });

  it('类型与关键字之间允许一个空白分隔', () => {
    expect(studioQueryOf('@看板 销售', 6)).toEqual({ token: '看板 销售', kind: 'dashboard', keyword: '销售' });
  });

  it('带空白但首段不是类型名 = 普通文字，不弹面板（邮箱等不被误判）', () => {
    expect(studioQueryOf('@foo bar', 8)).toBeNull();
    expect(studioQueryOf('联系 a@b.com 谢谢', 13)).toBeNull();
  });

  it('只取光标前的片段；全角「＠」同样认（不必先切输入法）', () => {
    expect(studioQueryOf('@看板 销售', 3)?.keyword).toBe('');
    expect(studioQueryOf('＠看板 销售', 6)?.kind).toBe('dashboard');
    expect(stripStudioToken('帮我分析＠看板 销售 吧', 10)).toBe('帮我分析 吧');
  });

  it('选定类型后改写成 `@<类型> `，光标落在其后，且解析结果已是阶段 2', () => {
    const [next, caret] = applyStudioKind('帮我分析@看', 7, 'dashboard');
    expect(next).toBe('帮我分析@看板 ');
    expect(caret).toBe(next.length);
    expect(studioQueryOf(next, caret)).toEqual({ token: '看板', kind: 'dashboard', keyword: '' });
  });

  it('本体与本体对象是两种粒度：`@本体` 锁本体，`@本体对象` 锁对象', () => {
    expect(studioQueryOf('@本体', 3)).toEqual({ token: '本体', kind: 'ontology_model', keyword: '' });
    expect(studioQueryOf('@本体对象', 5)).toEqual({ token: '本体对象', kind: 'ontology_object', keyword: '' });
    expect(studioQueryOf('@ontology', 9)?.kind).toBe('ontology_model');
    // 写回输入框的别名必须能被自己解析回同一个 kind（否则选定类型后立刻退回阶段 1）
    const [v1, c1] = applyStudioKind('@', 1, 'ontology_model');
    expect(studioQueryOf(v1, c1)?.kind).toBe('ontology_model');
    const [v2, c2] = applyStudioKind('@', 1, 'ontology_object');
    expect(studioQueryOf(v2, c2)?.kind).toBe('ontology_object');
  });

  it('Esc / 选中后摘掉整个 `@类型 关键字` 片段，其余正文保留', () => {
    expect(stripStudioToken('帮我分析@看板 销售 吧', 10)).toBe('帮我分析 吧');
    expect(stripStudioToken('没有at符号', 6)).toBe('没有at符号');
  });
});

describe('StudioTargetMenu 面板', () => {
  const noop = vi.fn();
  const base = {
    kinds: KINDS,
    items: [] as StudioTargetItem[],
    total: 0,
    truncated: false,
    keyword: '',
    activeIndex: 0,
    onHover: noop,
    onPickKind: noop,
    onPickItem: noop,
  };

  it('阶段 1：列出全部类型，不可用类型如实带原因且点不动', () => {
    const onPickKind = vi.fn();
    render(<StudioTargetMenu {...base} kind="" onPickKind={onPickKind} />);
    expect(screen.getByText('本体对象')).toBeInTheDocument();
    expect(screen.getByText('看板')).toBeInTheDocument();
    expect(screen.getByText('当前角色未授予「dataset:read」权限')).toBeInTheDocument();

    fireEvent.click(screen.getByText('看板'));
    expect(onPickKind).toHaveBeenCalledWith(expect.objectContaining({ kind: 'dashboard' }));

    fireEvent.click(screen.getByText('数据集'));
    expect(onPickKind).toHaveBeenCalledTimes(1);   // 不可用类型点了不生效
  });

  it('阶段 2 关键字为空：只提示输入关键字，**不列任何条目**（不展开全量）', () => {
    render(<StudioTargetMenu {...base} kind="dashboard" items={ITEMS} total={2} />);
    expect(screen.getByText(/已选「看板」，请输入名称关键字/)).toBeInTheDocument();
    expect(screen.queryByText('销售总览看板')).not.toBeInTheDocument();
    expect(screen.queryByText('销售明细看板')).not.toBeInTheDocument();
  });

  it('阶段 2 有关键字：显示业务名与补充说明，不显裸 id', () => {
    const onPickItem = vi.fn();
    render(
      <StudioTargetMenu {...base} kind="dashboard" keyword="销售" items={ITEMS} total={57}
        truncated notes={['系统能力面判定失败，本轮不含系统本体对象']} onPickItem={onPickItem} />,
    );
    expect(screen.getByText('销售总览看板')).toBeInTheDocument();
    expect(screen.getByText('按月汇总')).toBeInTheDocument();
    expect(screen.getByText('当前无可用数据源')).toBeInTheDocument();   // 取不到数的目标如实标注
    expect(screen.getByText(/共 57 条/)).toBeInTheDocument();           // 被截断要说清还有多少
    expect(screen.getByText(/系统能力面判定失败/)).toBeInTheDocument();
    expect(screen.queryByText('12')).not.toBeInTheDocument();

    fireEvent.click(screen.getByText('销售总览看板'));
    expect(onPickItem).toHaveBeenCalledWith(expect.objectContaining({ id: 12, name: '销售总览看板' }));
  });

  it('搜不到时把类型与关键字说清楚（不是一句“没有”）', () => {
    render(<StudioTargetMenu {...base} kind="dashboard" keyword="销售" items={[]} total={0} />);
    expect(screen.getByText('没有名称含「销售」的看板')).toBeInTheDocument();
  });

  it('检索失败必须可见，不得静默显示成“没有匹配的资源”', () => {
    render(<StudioTargetMenu {...base} kind="dashboard" keyword="销售" error="目标资源检索失败，输入 @ 可重试" />);
    expect(screen.getByText('目标资源检索失败，输入 @ 可重试')).toBeInTheDocument();
    expect(screen.queryByText(/没有名称含/)).not.toBeInTheDocument();
  });
});
