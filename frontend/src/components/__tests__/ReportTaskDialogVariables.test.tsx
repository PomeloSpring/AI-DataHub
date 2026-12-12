// 「创建为定时任务」也要先与属主对齐可变量（与重跑同一份服务端判据）。
//
// 锁的是这几条：
//   1. 必选项没选完 → 提交键置灰并说清还差几项（不让人点下去吃一个必拒的 409）；
//   2. 选完提交 → choices 原样带给服务端，不静默丢；
//   3. 清单拉不到 → 显式报错并挡住提交，不得静默当“没有变量”；
//   4. 服务端 409 回清单 → 重新摆出来让人选，不当普通失败收尾。
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, screen, waitFor, cleanup, fireEvent } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import ReportTaskDialog from '@/components/ReportTaskDialog';
import * as reportApi from '@/api/report';
import { toast } from '@/lib/toast';

vi.mock('@/api/report', () => ({
  createTaskFromReport: vi.fn(),
  listReportTemplates: vi.fn(),
  getReportVariables: vi.fn(),
}));
vi.mock('@/api/scheduledTask', () => ({ triggerScheduledTask: vi.fn() }));
vi.mock('@/components/CronInput', () => ({ default: () => null }));
vi.mock('@/lib/toast', () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() },
}));

const detail = (originOver: Record<string, unknown> = {}): reportApi.ReportDetail => ({
  id: 843, title: '2026 年案例数量分析报告', origin: {
    channel: 'chat', conversation_id: 146, question: '2026 年案例数量', site_code: 'cn',
    as_bot_key: 'nl2sql_expert', ...originOver,
  },
} as unknown as reportApi.ReportDetail);

const timeVar: reportApi.ReportVariable = {
  id: 'time:step1', kind: 'time_range', label: '时间区间', scope: 'intent', step: 1,
  current: '2026-01-01 至 2026-11-17',
  current_start: '2026-01-01', current_end: '2026-11-17',
  auto: '321d', auto_label: '近 321 天',
  options: [
    { value: '7d', label: '近 7 天' },
    { value: '3M', label: '近 3 个月' },
    { value: '321d', label: '近 321 天' },
  ],
  must_confirm: true, why: '写死了绝对区间',
};

const siteVar: reportApi.ReportVariable = {
  id: 'site:step1', kind: 'site', label: '站点', scope: 'intent', step: 1,
  current: '上海',
  options: [{ value: 'SH', label: '上海' }, { value: 'BJ', label: '北京' }],
  must_confirm: false, why: '可改',
};

const resultWith = (variables: reportApi.ReportVariable[]): reportApi.ReportVariablesResult => ({
  report_id: 843, workspace_id: 3, question: '2026 年案例数量', process_fixed: true,
  variables, must_confirm: variables.filter(v => v.must_confirm).map(v => v.id),
});

function open() {
  return render(<ReportTaskDialog open report={detail()} workspaceId={3} onClose={() => {}} />);
}

beforeEach(() => {
  vi.mocked(reportApi.createTaskFromReport).mockResolvedValue({ task_id: 77, name: '定时报告' });
  vi.mocked(reportApi.listReportTemplates).mockResolvedValue([]);
});
afterEach(() => { cleanup(); vi.resetAllMocks(); });

describe('建任务前的可变量确认', () => {
  it('必选项没选完：提交键置灰并说清还差几项', async () => {
    vi.mocked(reportApi.getReportVariables).mockResolvedValue(resultWith([timeVar]));
    open();
    expect(await screen.findByTestId('select-time:step1')).toBeInTheDocument();
    const btn = screen.getByTestId('task-submit');
    expect(btn).toBeDisabled();
    expect(btn).toHaveTextContent('还有 1 项要选');
  });

  it('选了相对档才放行，且选择原样提交给服务端', async () => {
    vi.mocked(reportApi.getReportVariables).mockResolvedValue(resultWith([timeVar]));
    open();
    fireEvent.click(await screen.findByTestId('select-time:step1'));
    fireEvent.click(await screen.findByRole('option', { name: '近 3 个月' }));
    await waitFor(() => expect(screen.getByTestId('task-submit')).not.toBeDisabled());

    await userEvent.click(screen.getByTestId('task-submit'));
    await waitFor(() => expect(reportApi.createTaskFromReport).toHaveBeenCalled());
    const [, payload] = vi.mocked(reportApi.createTaskFromReport).mock.calls[0];
    expect(payload.variables).toEqual({ 'time:step1': { mode: 'relative', value: '3M' } });
  });

  it('清单拉不到：显式报错并挡住提交，不静默当“没有变量”', async () => {
    vi.mocked(reportApi.getReportVariables).mockRejectedValue(new Error('boom'));
    open();
    expect(await screen.findByTestId('task-variables-error'))
      .toHaveTextContent('读取可变量清单失败');
    expect(screen.getByTestId('task-submit')).toBeDisabled();
    expect(reportApi.createTaskFromReport).not.toHaveBeenCalled();
  });

  it('服务端 409 回清单：重新摆出来让人选，不关弹窗也不当普通失败收尾', async () => {
    vi.mocked(reportApi.getReportVariables).mockResolvedValue(resultWith([]));
    const err: any = new Error('409');
    err.response = { status: 409, data: { detail: { message: '还有参数需要确认', variables: [timeVar] } } };
    vi.mocked(reportApi.createTaskFromReport).mockRejectedValue(err);
    open();
    await userEvent.click(await screen.findByTestId('task-submit'));

    expect(await screen.findByTestId('select-time:step1')).toBeInTheDocument();
    expect(toast.error).toHaveBeenCalledWith('还有参数需要确认');
    expect(screen.getByTestId('task-submit')).toBeDisabled();
  });

  it('站点候选用选择框显示业务名，裸 site_code 不作为选项出现', async () => {
    vi.mocked(reportApi.getReportVariables).mockResolvedValue(resultWith([siteVar]));
    open();
    fireEvent.click(await screen.findByTestId('select-site:step1'));
    expect(await screen.findByRole('option', { name: '北京' })).toBeInTheDocument();
    expect(screen.queryByRole('option', { name: 'BJ' })).toBeNull();
  });

  it('口径变过必须看得见：变更说明与改写前的原句都摆出来', async () => {
    vi.mocked(reportApi.getReportVariables).mockResolvedValue(resultWith([]));
    render(<ReportTaskDialog open workspaceId={3} onClose={() => {}}
      report={detail({
        variables_note: '第 1 步时间：2026-01-01 至 2026-11-17 → 相对窗口 321d（终点随每次执行滚动）',
        question_original: '统计 2026-01-01 至 2026-11-17 的案例数量',
      })} />);

    expect(await screen.findByTestId('report-caliber-note-text')).toHaveTextContent('相对窗口 321d');
    expect(screen.getByTestId('report-caliber-note-original'))
      .toHaveTextContent('统计 2026-01-01 至 2026-11-17 的案例数量');
  });

  it('没确认过口径就不显示这段（不留空壳）', async () => {
    vi.mocked(reportApi.getReportVariables).mockResolvedValue(resultWith([]));
    open();
    await waitFor(() => expect(reportApi.getReportVariables).toHaveBeenCalled());
    expect(screen.queryByTestId('report-caliber-note')).toBeNull();
  });
});
