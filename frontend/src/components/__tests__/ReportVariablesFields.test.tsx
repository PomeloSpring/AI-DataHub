// 可变量确认区：判据唯一在服务端（`analysis_process.detect_variables`），
// 这里只负责「把必须由人定的项摆出来、收集选择」。
//
// 锁的是这几条：
//   1. 必须确认的项初始留空 —— 不替属主猜一个窗口（真机：原样固化后每次都停在“截至 11 月 17 日”）；
//   2. 站点等资源一律选择框 + 显示业务名，不让用户手输内部标识（ui-resource-display）；
//   3. 行状态 → 服务端入参的映射逐项对得上，不静默丢选择；
//   4. 只有一端/服务端要求改选的项不给「沿用」。
import { describe, it, expect, afterEach } from 'vitest';
import { render, screen, cleanup, fireEvent, waitFor } from '@testing-library/react';
import { useState } from 'react';
import ReportVariablesFields, {
  buildChoices, canKeep, initialRows, pendingIds, type VariableRows,
} from '@/components/ReportVariablesFields';
import type { ReportVariable } from '@/api/report';

afterEach(() => cleanup());

const timeVar = (over: Partial<ReportVariable> = {}): ReportVariable => ({
  id: 'time:step1', kind: 'time_range', label: '时间区间', scope: 'intent', step: 1,
  current: '2026-01-01 至 2026-11-17',
  current_start: '2026-01-01', current_end: '2026-11-17',
  auto: '321d', auto_label: '近 321 天',
  options: [
    { value: '7d', label: '近 7 天' },
    { value: '3M', label: '近 3 个月' },
    { value: '321d', label: '近 321 天' },
  ],
  must_confirm: true, why: '写死了绝对区间', ...over,
});

const siteVar = (over: Partial<ReportVariable> = {}): ReportVariable => ({
  id: 'site:step1', kind: 'site', label: '站点', scope: 'intent', step: 1,
  current: '上海',
  options: [{ value: 'SH', label: '上海' }, { value: 'BJ', label: '北京' }],
  must_confirm: false, why: '可改', ...over,
});

const limitVar = (over: Partial<ReportVariable> = {}): ReportVariable => ({
  id: 'limit:step1', kind: 'limit', label: '条数上限', scope: 'intent', step: 1,
  current: '50', must_confirm: false, why: '可改', ...over,
});

const row = (over: Partial<VariableRows[string]> = {}): VariableRows[string] =>
  ({ pick: '', start: '', end: '', setValue: '', ...over });

describe('可变量确认区：行状态 → 服务端入参', () => {
  it('必须确认的项初始留空（不替属主做决定），不必确认的默认沿用', () => {
    const rows = initialRows([timeVar(), siteVar(), limitVar()]);
    expect(rows['time:step1'].pick).toBe('');
    expect(rows['site:step1'].pick).toBe('keep');
    expect(rows['limit:step1'].pick).toBe('keep');
  });

  it('只有一端的绝对区间不给「沿用」（服务端 absolute 要起止齐全）', () => {
    expect(canKeep(timeVar())).toBe(true);
    expect(canKeep(timeVar({ current_end: undefined }))).toBe(false);
  });

  it('服务端要求必须改选（note 非空）时不给「沿用」', () => {
    expect(canKeep(siteVar({ note: '该站点已不在可查范围内' }))).toBe(false);
  });

  it('必选项没选完 = pending；选相对档或起止齐全就不 pending', () => {
    const vars = [timeVar(), siteVar()];
    expect(pendingIds(vars, initialRows(vars))).toEqual(['time:step1']);
    expect(pendingIds(vars, { ...initialRows(vars), 'time:step1': row({ pick: 'rel:3M' }) }))
      .toEqual([]);
    expect(pendingIds(vars, { ...initialRows(vars), 'time:step1': row({ pick: 'custom', start: '2026-01-01' }) }))
      .toEqual(['time:step1']);
  });

  it('要求改选的项沿用不算答复（点了也会被服务端拒）', () => {
    const vars = [siteVar({ note: '该站点已不在可查范围内' })];
    expect(pendingIds(vars, initialRows(vars))).toEqual(['site:step1']);
  });

  it('相对档 / 指定起止 / 站点 / 条数各归各位，值不被改写', () => {
    const vars = [timeVar(), siteVar(), limitVar()];
    const rows: VariableRows = {
      'time:step1': row({ pick: 'rel:3M' }),
      'site:step1': row({ pick: 'set:BJ' }),
      'limit:step1': row({ pick: 'set', setValue: '100' }),
    };
    expect(buildChoices(vars, rows)).toEqual({
      'time:step1': { mode: 'relative', value: '3M' },
      'site:step1': { mode: 'set', value: 'BJ' },
      'limit:step1': { mode: 'set', value: 100 },
    });
  });

  it('必选的绝对区间选「沿用」= 回填原起止（服务端只认 mode != keep）', () => {
    const vars = [timeVar()];
    expect(buildChoices(vars, { 'time:step1': row({ pick: 'keep' }) })).toEqual({
      'time:step1': { mode: 'absolute', start: '2026-01-01', end: '2026-11-17' },
    });
  });

  it('不必确认且沿用的项不提交（缺省即沿用）', () => {
    const vars = [siteVar(), limitVar()];
    expect(buildChoices(vars, initialRows(vars))).toEqual({});
  });

  it('条数填了非数字就不提交（服务端不会静默取 0 条）', () => {
    const vars = [limitVar()];
    expect(buildChoices(vars, { 'limit:step1': row({ pick: 'set', setValue: 'abc' }) })).toEqual({});
  });
});

function Harness({ variables }: { variables: ReportVariable[] }) {
  const [rows, setRows] = useState<VariableRows>(() => initialRows(variables));
  return <ReportVariablesFields variables={variables} rows={rows} onChange={setRows} />;
}

describe('可变量确认区：渲染', () => {
  it('必选项标「必选」并把现在固化的值摆出来', () => {
    render(<Harness variables={[timeVar()]} />);
    expect(screen.getByText('必选')).toBeInTheDocument();
    expect(screen.getByText('现在固化的是：2026-01-01 至 2026-11-17')).toBeInTheDocument();
  });

  it('站点候选用选择框且显示业务名，裸 site_code 不作为选项出现', async () => {
    render(<Harness variables={[siteVar()]} />);
    fireEvent.click(screen.getByTestId('select-site:step1'));
    expect(await screen.findByRole('option', { name: '北京' })).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: 'BJ' })).toBeNull();
    expect(screen.queryByRole('option', { name: 'SH' })).toBeNull();
  });

  it('滚动口径的区间只告知无需确认，不出选择框', () => {
    render(<Harness variables={[timeVar({ must_confirm: false, current: '近 7 天' })]} />);
    expect(screen.getByText(/已是滚动口径/)).toBeInTheDocument();
    expect(screen.queryByTestId('select-time:step1')).toBeNull();
  });

  it('推荐档带「（推荐）」，选完值回显在这一行', async () => {
    render(<Harness variables={[timeVar()]} />);
    fireEvent.click(screen.getByTestId('select-time:step1'));
    expect(await screen.findByRole('option', { name: '近 321 天（推荐）' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('option', { name: '近 3 个月' }));
    await waitFor(() =>
      expect(screen.getByTestId('select-time:step1')).toHaveTextContent('近 3 个月'));
  });

  it('选「指定起止日期」才出日期框（区间不能靠手输内部标识）', async () => {
    render(<Harness variables={[timeVar()]} />);
    fireEvent.click(screen.getByTestId('select-time:step1'));
    fireEvent.click(await screen.findByRole('option', { name: '指定起止日期' }));
    expect(await screen.findByLabelText('起始日期')).toBeInTheDocument();
    expect(screen.getByLabelText('结束日期')).toBeInTheDocument();
  });

  it('服务端要求改选的提示照原样显示，不吞成一句“失败”', () => {
    render(<Harness variables={[siteVar({ note: '该站点已不在可查范围内' })]} />);
    expect(screen.getByTestId('variable-note-site:step1'))
      .toHaveTextContent('该站点已不在可查范围内');
  });
});
