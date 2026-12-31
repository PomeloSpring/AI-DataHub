import { useState } from 'react';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import EmbedMultiSelect from '../EmbedMultiSelect';
import { DELETED_DASHBOARD_LABEL } from '../embedTypes';

const OPTIONS = [
  { value: 101, label: '扫描运营·设备健康', hint: 'admin的工作空间' },
  { value: 102, label: '扫描运营·软件应用', hint: '默认空间' },
  { value: 103, label: '销售经营看板', hint: '中国站点' },
  { value: 104, label: '设备台账分析', hint: '中国站' },
  { value: 105, label: '平台请求日志分析', hint: '日本站' },
];

function StatefulSelect({ initial }: { initial: number[] }) {
  const [selected, setSelected] = useState(initial);
  return (
    <div>
      <output data-testid="selected-json">{JSON.stringify(selected)}</output>
      <EmbedMultiSelect
        options={OPTIONS}
        selected={selected}
        onChange={setSelected}
        placeholder="从看板清单中选择允许嵌入的看板"
      />
    </div>
  );
}

describe('EmbedMultiSelect 多选交互', () => {
  afterEach(() => { cleanup(); });

  it('已选项只显示名称，缺失项显示可读标注不回退裸 id', () => {
    render(<EmbedMultiSelect options={OPTIONS} selected={[101, 999]} onChange={vi.fn()} placeholder="选择看板" />);
    const group = screen.getByRole('group');
    expect(group).toHaveTextContent('扫描运营·设备健康');
    expect(group).not.toHaveTextContent('101');
    expect(group).toHaveTextContent(DELETED_DASHBOARD_LABEL);
  });

  it('超过 4 个已选项折叠为 +N（悬停可见全部名称），避免触发框撑高卡片', () => {
    render(<EmbedMultiSelect options={OPTIONS} selected={[101, 102, 103, 104, 105]} onChange={vi.fn()} placeholder="选择看板" />);
    const group = screen.getByRole('group');
    expect(group).toHaveTextContent('+1');
    expect(screen.getByTitle('平台请求日志分析')).toBeInTheDocument();
  });

  it('点开自动聚焦搜索框；过滤后点选不自动收起，工作空间在选项内右侧显示', async () => {
    render(<StatefulSelect initial={[101]} />);
    fireEvent.click(screen.getByRole('button', { name: '从看板清单中选择允许嵌入的看板' }));

    const search = await screen.findByPlaceholderText('搜索看板名称或工作空间');
    await waitFor(() => expect(search).toHaveFocus());

    fireEvent.change(search, { target: { value: '销售' } });
    const opts = screen.getAllByRole('option');
    expect(opts).toHaveLength(1);
    expect(opts[0]).toHaveTextContent('销售经营看板');
    expect(opts[0]).toHaveTextContent('中国站点');

    fireEvent.click(opts[0]);
    expect(JSON.parse(screen.getByTestId('selected-json').textContent || '[]')).toEqual([101, 103]);
    // 多选场景下点选一项后下拉里继续挑，不强制收起
    expect(screen.getByRole('option', { name: /销售经营看板/ })).toBeInTheDocument();
  });

  it('全选/取消全选只作用于当前筛选结果，清空清空全部且空选时禁用', () => {
    render(<StatefulSelect initial={[103]} />);
    fireEvent.click(screen.getByRole('button', { name: '从看板清单中选择允许嵌入的看板' }));
    fireEvent.change(screen.getByPlaceholderText('搜索看板名称或工作空间'), { target: { value: '扫描' } });

    expect(screen.getByText('已选 1 个 · 筛选出 2 个')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '全选' }));
    expect(JSON.parse(screen.getByTestId('selected-json').textContent || '[]')).toEqual([103, 101, 102]);

    fireEvent.click(screen.getByRole('button', { name: '取消全选' }));
    // 取消全选只撤掉筛选中的项，保留未命中筛选的 103
    expect(JSON.parse(screen.getByTestId('selected-json').textContent || '[]')).toEqual([103]);

    fireEvent.click(screen.getByRole('button', { name: '清空' }));
    expect(JSON.parse(screen.getByTestId('selected-json').textContent || '[]')).toEqual([]);
    expect(screen.getByRole('button', { name: '清空' })).toBeDisabled();
  });

  it('移除徽标不展开下拉；点「完成」或按 Esc 收起下拉', async () => {
    render(<StatefulSelect initial={[101]} />);
    fireEvent.click(screen.getByRole('button', { name: '移除 扫描运营·设备健康' }));
    expect(JSON.parse(screen.getByTestId('selected-json').textContent || '[]')).toEqual([]);
    expect(screen.queryByRole('listbox')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: '从看板清单中选择允许嵌入的看板' }));
    const listbox = await screen.findByRole('listbox');
    expect(within(listbox).getAllByRole('option')).toHaveLength(OPTIONS.length);

    fireEvent.click(screen.getByRole('button', { name: '完成' }));
    await waitFor(() => expect(screen.queryByRole('listbox')).toBeNull());

    fireEvent.click(screen.getByRole('button', { name: '从看板清单中选择允许嵌入的看板' }));
    await screen.findByRole('listbox');
    fireEvent.keyDown(document.activeElement || document.body, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('listbox')).toBeNull());
  });

  it('复用为数据集多选时 itemNoun/searchPlaceholder/emptyLabel 生效，不串「看板」文案', async () => {
    render(
      <EmbedMultiSelect
        options={[{ value: 201, label: '销售日报数据集', hint: '按天汇总销售额' }]}
        selected={[201, 888]}
        onChange={vi.fn()}
        placeholder="选择允许 API 查询的数据集"
        emptyLabel="数据集已删除或不在清单"
        itemNoun="数据集"
        searchPlaceholder="搜索数据集名称或描述"
      />,
    );
    const group = screen.getByRole('group');
    expect(group).toHaveTextContent('数据集已删除或不在清单');
    fireEvent.click(screen.getByRole('button', { name: '选择允许 API 查询的数据集' }));
    const search = await screen.findByPlaceholderText('搜索数据集名称或描述');
    expect(screen.getByRole('listbox', { name: '可选数据集' })).toBeInTheDocument();
    fireEvent.change(search, { target: { value: '不存在的关键词' } });
    expect(screen.getByText('没有匹配的数据集')).toBeInTheDocument();
  });
});
