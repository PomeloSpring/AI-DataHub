// SOLO档 SQL 审批卡契约：预览走专用 REST、决定递 digest、失败不装成空卡。
//
// 锁死四条（与后端 sql_approval.py 同源）：
// 1. SQL **不走 SSE、不进聊天历史**：卡片挂载后必须打 `GET /chat/sql-approvals/{id}`，
//    拿到的是 base SQL + 治理结论（服务端不回改写后的 secured SQL 与凭据）；
// 2. 决定时递上去的 digest 必须是**卡片上实际预览到的那一条**（防"看完预览 SQL 被换掉"）；
// 3. blocked 不可批：「执行」按钮必须禁用并说明原因，只留「拒绝」；
// 4. 读不到就显式给原因，不渲染一张"没有待审批 SQL"的空卡（no-silent-degradation）。
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import SqlApprovalCard from '../SqlApprovalCard';

vi.mock('@/api/client', () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));
import client from '@/api/client';
const mockClient = vi.mocked(client);

const DIGEST = 'abcdef0123456789'.repeat(4);

const PREVIEW = {
  id: 11,
  status: 'pending',
  chat_mode: 'solo',
  sql: 'SELECT a FROM t LIMIT 10',
  digest: DIGEST,
  verdict: 'warn',
  check: {
    verdict: 'warn',
    warnings: ['缺 LIMIT：已自动补默认上限'],
    security: { detail: '仅 SELECT / WITH，无多语句' },
    limit: { note: '已补 LIMIT 1000' },
    permission: {
      denied_tables: [{ table: 'secret_table', reason: '无表级权限' }],
      hidden_columns: ['phone'],
      masked_columns: { name: 'partial' },
      row_filter_tables: ['t'],
      policies_applied: ['rls:t'],
    },
    guidance: '存在提醒，修正谓词或确认后执行。',
  },
  created_at: '2026-12-15 10:00:00',
};

function renderCard(overrides: Partial<Parameters<typeof SqlApprovalCard>[0]> = {}) {
  const onDecide = vi.fn();
  render(
    <SqlApprovalCard
      approvalId={11}
      conversationId={99}
      verdict="warn"
      onDecide={onDecide}
      {...overrides}
    />,
  );
  return { onDecide };
}

beforeEach(() => {
  vi.clearAllMocks();
  mockClient.get.mockResolvedValue({ data: PREVIEW } as any);
});
afterEach(() => cleanup());

describe('SqlApprovalCard', () => {
  it('挂载后走专用 REST 取 base SQL 与治理结论（SQL 不从 SSE / 聊天历史来）', async () => {
    renderCard();

    await waitFor(() => expect(screen.getByTestId('sql-approval-sql')).toBeInTheDocument());
    expect(mockClient.get).toHaveBeenCalledWith('/chat/sql-approvals/11',
                                                { params: { conversation_id: 99 } });
    expect(screen.getByTestId('sql-approval-sql')).toHaveTextContent('SELECT a FROM t LIMIT 10');
  });

  it('治理结论如实渲染：提醒 / 越权表 / 屏蔽列 / 脱敏列 / 行级过滤 / 命中策略', async () => {
    renderCard();

    await waitFor(() => expect(screen.getByText('缺 LIMIT：已自动补默认上限')).toBeInTheDocument());
    expect(screen.getByText(/secret_table/)).toBeInTheDocument();
    expect(screen.getByText(/phone/)).toBeInTheDocument();
    expect(screen.getByText(/name→partial/)).toBeInTheDocument();
    expect(screen.getByText(/仅 SELECT \/ WITH/)).toBeInTheDocument();
    expect(screen.getByText('治理预检：有提醒，需人工确认')).toBeInTheDocument();
  });

  it('点「执行」递的是卡片上预览到的 digest（不是别处缓存的值）', async () => {
    const { onDecide } = renderCard();
    await waitFor(() => expect(screen.getByText('执行')).toBeInTheDocument());

    fireEvent.click(screen.getByText('执行'));

    expect(onDecide).toHaveBeenCalledWith(11, 'approve', DIGEST);
  });

  it('点「拒绝」同样带 digest，且不触发任何执行请求', async () => {
    const { onDecide } = renderCard();
    await waitFor(() => expect(screen.getByText('拒绝')).toBeInTheDocument());

    fireEvent.click(screen.getByText('拒绝'));

    expect(onDecide).toHaveBeenCalledWith(11, 'reject', DIGEST);
    expect(mockClient.post).not.toHaveBeenCalled();
  });

  it('blocked 不可批：「执行」禁用并说明原因，只留「拒绝」可点', async () => {
    mockClient.get.mockResolvedValue({
      data: { ...PREVIEW, verdict: 'blocked', check: { ...PREVIEW.check, verdict: 'blocked' } },
    } as any);
    renderCard();

    await waitFor(() => expect(screen.getByText('执行')).toBeInTheDocument());
    const approve = screen.getByText('执行').closest('button')!;
    expect(approve).toBeDisabled();
    expect(approve).toHaveAttribute('title', '治理预检被护栏拒绝，不可执行');
    expect(screen.getByText('拒绝').closest('button')).not.toBeDisabled();
  });

  it('读取失败显式显示服务端原因，不渲染空卡', async () => {
    mockClient.get.mockRejectedValue({ response: { data: { detail: '审批单不存在或无权访问' } } });
    renderCard();

    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('审批单不存在或无权访问'));
    expect(screen.queryByTestId('sql-approval-sql')).not.toBeInTheDocument();
    expect(screen.queryByText('执行')).not.toBeInTheDocument();
  });

  it('已处理的审批单不再给按钮（重复点「执行」不能重跑一遍）', async () => {
    mockClient.get.mockResolvedValue({ data: { ...PREVIEW, status: 'executed' } } as any);
    renderCard();

    await waitFor(() => expect(screen.getByText(/该审批单已处理/)).toBeInTheDocument());
    expect(screen.queryByText('执行')).not.toBeInTheDocument();
    expect(screen.queryByText('拒绝')).not.toBeInTheDocument();
  });
});
