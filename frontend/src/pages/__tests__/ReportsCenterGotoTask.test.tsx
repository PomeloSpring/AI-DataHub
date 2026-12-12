// 报告中心「查看所属定时任务」入口契约。
//
// 固化下来的执行过程只在任务调度页看/改（报告与任务各改各的，不自动同步），
// 报告页只给跳转入口 —— 锁两件事：
// 1. 有定时任务来源时入口可点，跳到任务调度页并带上 taskId（任务页据此直接打开编辑弹窗）；
// 2. 没关联定时任务的报告（会话保存 / 手写）**照样列出入口但置灰**，原因写进 title ——
//    藏掉入口等于让人以为功能没做（no-silent-degradation / menu-permission-sync 口径）。
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import ReportsCenter from '../ReportsCenter';

const BASE = {
  id: 900, task_id: 11, log_id: null, title: '2026 年案例数量分析报告', format: 'markdown',
  access_mode: 'private', view_count: 3, created_at: '2026-12-01T09:00:00',
  generation_status: 'ready', source_type: 'scheduled', workspace_id: 3, series_key: 'task:11',
  origin: { channel: 'scheduled', question: '每月案例数量' },
  refresh: { available: true, channel: 'report', action_label: '用最新数据重新生成', hint: '' },
};

// 每个用例改这一份（会话保存的报告没有 task_id）
let current: Record<string, unknown> = BASE;

vi.mock('@/api/report', () => ({
  listReports: vi.fn(() => Promise.resolve([current])),
  getReportDetail: vi.fn(() => Promise.resolve({ ...current, content_url: 'https://oss.test/900' })),
  fetchReportContent: vi.fn(() => Promise.resolve('## 案例数量\n\n全年 61,534 例。')),
  updateReport: vi.fn(), deleteReport: vi.fn(),
  refreshReportStream: vi.fn(() => Promise.resolve()), createTaskFromReport: vi.fn(),
  listReportTemplates: vi.fn(() => Promise.resolve([])),
  fetchReportTemplateSkeleton: vi.fn(), saveReportAsTemplate: vi.fn(),
  isEditableReport: () => false, isDeletableReport: () => false,
}));
vi.mock('@/api/scheduledTask', () => ({ triggerScheduledTask: vi.fn() }));
vi.mock('@/lib/toast', () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() },
}));
vi.mock('@/components/ReportContent', () => ({
  default: ({ content }: { content: string }) => <div data-testid="body">{content}</div>,
}));
vi.mock('@/components/ReportTaskDialog', () => ({ default: () => null }));

const Probe = () => {
  const loc = useLocation();
  return <div data-testid="loc">{`${loc.pathname}${loc.search}`}</div>;
};

// 任务调度页挂在 /ws/:workspaceId/scheduled；用通配子路由让跳过去后仍在同一路由内渲染探针
const renderCenter = () => render(
  <MemoryRouter initialEntries={['/ws/3/reports']}>
    <Routes>
      <Route path="/ws/:workspaceId/*" element={<><ReportsCenter /><Probe /></>} />
    </Routes>
  </MemoryRouter>,
);

const openMore = async () => {
  await waitFor(() => expect(screen.getByTestId('body')).toBeInTheDocument());
  fireEvent.click(screen.getByTestId('action-overflow-menu'));
  return screen.findByRole('menu');
};

beforeEach(() => { current = BASE; vi.clearAllMocks(); });
afterEach(() => { cleanup(); });

describe('报告中心「查看所属定时任务」', () => {
  it('有定时任务来源：入口可点，跳到任务调度页并带上 taskId', async () => {
    renderCenter();
    await openMore();
    const item = await screen.findByRole('menuitem', { name: /查看所属定时任务/ });
    expect(item).toBeEnabled();
    expect(String(item.getAttribute('title'))).toContain('固化的执行过程');

    fireEvent.click(item);
    await waitFor(() => expect(screen.getByTestId('loc').textContent)
      .toBe('/ws/3/scheduled?taskId=11'));
  });

  it('没有关联定时任务：入口照样列出但置灰，并写明原因', async () => {
    current = {
      ...BASE, task_id: null, source_type: 'conversation', series_key: 'title:2026',
      origin: { channel: 'chat', question: '2026 年案例数量' },
    };
    renderCenter();
    await openMore();
    const item = await screen.findByRole('menuitem', { name: /查看所属定时任务/ });
    expect(item).toBeDisabled();
    expect(String(item.getAttribute('title'))).toContain('没有关联的定时任务');
  });
});
