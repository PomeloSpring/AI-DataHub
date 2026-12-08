// 任务调度页按 ?taskId= 定位任务（报告中心「查看所属定时任务」跳过来）。
//
// 锁三件事：
// 1. 不靠列表分页碰运气：直接取详情后打开编辑弹窗（固化过程就在这个弹窗里看/改）；
// 2. 取不到（不存在 / 已删 / 不属于你，服务端一律 404）必须**显式报错**，不静默什么都不发生；
// 3. 定位完把 taskId 从地址上摘掉，避免刷新一次又弹一次。
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, screen, cleanup, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import ScheduledTasks from '@/pages/admin/ScheduledTasks';
import * as api from '@/api/scheduledTask';
import { toast } from '@/lib/toast';

vi.mock('@/api/scheduledTask', () => ({
  listScheduledTasks: vi.fn(), getScheduledTask: vi.fn(), deleteScheduledTask: vi.fn(),
  toggleScheduledTask: vi.fn(), triggerScheduledTask: vi.fn(),
}));
// 表单本身另有契约用例；这里只观察「有没有带着这个任务打开编辑弹窗」
vi.mock('@/pages/admin/ScheduledTaskForm', () => ({
  default: ({ task }: { task: { name: string } | null }) => (
    <div data-testid="form-task">{task ? task.name : 'new'}</div>
  ),
}));
vi.mock('@/pages/admin/ScheduledTaskLogs', () => ({ default: () => null }));
vi.mock('@/lib/toast', () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() },
}));

const task = {
  id: 12, name: '每日销售分析', description: '', workspace_id: 3, owner_id: 7,
  task_type: 'agent', trigger_type: 'cron', cron_expression: '0 9 * * *',
  task_config: { questions: [{ title: '销量', question: '统计销量' }] },
  is_active: true, timeout_seconds: 300, max_retries: 0,
  notify_on_success: true, notify_on_failure: true, last_status: 'success', run_count: 3,
} as unknown as api.ScheduledTask;

const Probe = () => {
  const loc = useLocation();
  return <div data-testid="loc">{loc.search}</div>;
};

const renderAt = (entry: string) => render(
  <MemoryRouter initialEntries={[entry]}>
    <Routes>
      <Route path="/scheduled" element={<><ScheduledTasks /><Probe /></>} />
    </Routes>
  </MemoryRouter>,
);

beforeEach(() => {
  vi.mocked(api.listScheduledTasks).mockResolvedValue({ items: [task], total: 1 });
});
afterEach(() => { cleanup(); vi.resetAllMocks(); });

describe('任务调度页：按 ?taskId= 定位', () => {
  it('带 taskId 进来直接打开该任务的编辑弹窗，并把参数从地址上摘掉', async () => {
    vi.mocked(api.getScheduledTask).mockResolvedValue(task);
    renderAt('/scheduled?taskId=12');

    expect(await screen.findByTestId('form-task')).toHaveTextContent('每日销售分析');
    expect(api.getScheduledTask).toHaveBeenCalledWith(12);
    await waitFor(() => expect(screen.getByTestId('loc').textContent).toBe(''));
  });

  it('取不到任务时显式报错（不存在 / 已删 / 不属于你），不静默什么都不发生', async () => {
    vi.mocked(api.getScheduledTask).mockRejectedValue({
      response: { status: 404, data: { detail: '任务不存在' } },
    });
    renderAt('/scheduled?taskId=99');

    await waitFor(() => expect(vi.mocked(toast.error)).toHaveBeenCalled());
    expect(String(vi.mocked(toast.error).mock.calls[0][0])).toContain('找不到这个定时任务');
    expect(screen.queryByTestId('form-task')).not.toBeInTheDocument();
  });

  it('没有 taskId 时不去取详情（普通进页不受影响）', async () => {
    renderAt('/scheduled');
    await screen.findByText('每日销售分析');
    expect(api.getScheduledTask).not.toHaveBeenCalled();
  });
});
