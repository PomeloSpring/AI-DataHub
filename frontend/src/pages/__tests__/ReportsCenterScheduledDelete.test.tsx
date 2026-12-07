// 定时任务产出的报告在报告中心也要能直接删（用户拍板）：
// 任务调度页只删任务与执行日志、从不删 adh_reports，报告侧再不给入口就成了全站删不掉的东西。
// 锁三件事：① 卡片垃圾桶与「更多」里两条删除入口都在；② 两条入口各自传对 scope；
// ③ 确认框必须先说清「只删报告，执行记录保留在任务调度」，不能让人事后才发现。
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { render, screen, waitFor, cleanup, fireEvent } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import ReportsCenter from '../ReportsCenter'

const TITLE = 'direct-ip 页面访问 IP 归属地分布报告'
const BODY = '## 归属地分布\n\n中国站 1,234 次访问'

/** 同一任务（task:11）的两个版本：都是定时任务产出 */
const v1 = {
  id: 901, task_id: 11, log_id: 501, title: `${TITLE} - 2026-11-10`, format: 'html',
  access_mode: 'private', view_count: 3, created_at: '2026-11-10T10:19:02',
  generation_status: 'ready', source_type: 'scheduled', workspace_id: 3,
  series_key: 'task:11', task_name: TITLE,
  origin: { channel: 'scheduled', question: '页面访问 IP 归属地分布' },
  refresh: { available: true, channel: 'task', action_label: '触发所属任务重新生成', hint: '' },
}
const v2 = { ...v1, id: 902, log_id: 502, created_at: '2026-11-11T10:19:02' }

vi.mock('@/api/report', () => ({
  listReports: vi.fn(() => Promise.resolve([v2, v1])),      // 清单按时间倒序
  getReportDetail: vi.fn((id: number) => Promise.resolve({
    ...(id === v1.id ? v1 : v2),
    content_url: `https://oss.test/reports/${id}`, content_size: BODY.length,
  })),
  fetchReportContent: vi.fn(() => Promise.resolve(BODY)),
  updateReport: vi.fn(), deleteReport: vi.fn(),
  refreshReportStream: vi.fn(() => Promise.resolve()),
  createTaskFromReport: vi.fn(),
  // 模板使用面不在本用例关注范围：给空候选，页面渲染不依赖真接口
  listReportTemplates: vi.fn(() => Promise.resolve([])),
  fetchReportTemplateSkeleton: vi.fn(), saveReportAsTemplate: vi.fn(),
  isEditableReport: (r: any) => ['manual', 'conversation'].includes(r.source_type),
  isDeletableReport: (r: any) =>
    ['manual', 'conversation', 'legacy', 'analysis', 'scheduled'].includes(r.source_type),
}))
vi.mock('@/api/scheduledTask', () => ({ triggerScheduledTask: vi.fn() }))
vi.mock('@/lib/toast', () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() },
}))
vi.mock('@/components/ReportContent', () => ({
  default: ({ content }: { content: string }) => <div data-testid="body">{content}</div>,
}))
vi.mock('@/components/ReportTaskDialog', () => ({ default: () => null }))

const KEEP_LOG_NOTE = '执行记录仍保留在任务调度'

describe('定时任务报告的直接删除', () => {
  beforeEach(() => { vi.clearAllMocks() })
  afterEach(() => { cleanup() })

  it('卡片垃圾桶 = 删整份：传 scope=series，确认框说清版本数与执行记录保留', async () => {
    const confirms: string[] = []
    const confirmSpy = vi.spyOn(window, 'confirm').mockImplementation((msg: any) => {
      confirms.push(String(msg)); return true
    })
    const { deleteReport } = await import('@/api/report')
    render(<MemoryRouter><ReportsCenter /></MemoryRouter>)
    const trash = await waitFor(() => {
      const el = document.querySelector('[title^="删除整份报告"]') as HTMLElement | null
      expect(el).toBeTruthy()
      return el as HTMLElement
    })
    fireEvent.click(trash)
    await waitFor(() => expect(deleteReport).toHaveBeenCalledWith(v2.id, 'series'))
    const last = confirms[confirms.length - 1]
    expect(last).toContain('连同 2 个历史版本一起删除')
    expect(last).toContain(KEEP_LOG_NOTE)
    confirmSpy.mockRestore()
  })

  it('详情页「删除这一版」= 只删那一版：传 scope=version，同样说清执行记录保留', async () => {
    const confirms: string[] = []
    const confirmSpy = vi.spyOn(window, 'confirm').mockImplementation((msg: any) => {
      confirms.push(String(msg)); return true
    })
    const { deleteReport } = await import('@/api/report')
    render(<MemoryRouter><ReportsCenter /></MemoryRouter>)
    fireEvent.click(await screen.findByTestId('action-overflow-menu'))
    await waitFor(() => expect(screen.getByRole('menuitem', { name: '删除这一版' }))
      .toBeInTheDocument())
    expect(screen.getByRole('menuitem', { name: /删除整份报告（含 2 个版本）/ }))
      .toBeInTheDocument()
    fireEvent.click(screen.getByRole('menuitem', { name: '删除这一版' }))
    await waitFor(() => expect(deleteReport).toHaveBeenCalledWith(v2.id, 'version'))
    expect(confirms[confirms.length - 1]).toContain(KEEP_LOG_NOTE)
    confirmSpy.mockRestore()
  })
})
