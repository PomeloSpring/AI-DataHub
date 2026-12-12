import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from 'vitest';
import ModelSnapshotsPanel from '../ModelSnapshotsPanel';
import { ontologyApi } from '@/api/ontology';
import { toast } from '@/lib/toast';

/**
 * 发布前快照面板（列表 + 回滚）。
 *
 * 锁住的口径：
 *   1. 列表**不含正文**（正文可达百 KB，只给人判「该回哪一份」）；
 *   2. 读不到清单必须显式报错 + 可重试，不得静默显示「暂无快照」（那会让人以为没有安全网）；
 *   3. 回滚是**有损动作**：必须二次确认，且回执里的 `warnings` / `destructive` 上屏；
 *   4. 回滚只写草案（需再独立发布）——文案与行为一致，不谎报「已生效」；
 *   5. 不可编辑（无 ontology:save / 系统本体）时不渲染回滚入口。
 */

vi.mock('@/api/ontology', () => ({
  ontologyApi: { snapshots: vi.fn(), rollbackSnapshot: vi.fn() },
}));
vi.mock('@/lib/toast', () => ({
  toast: Object.assign(vi.fn(), {
    success: vi.fn(), info: vi.fn(), warning: vi.fn(), error: vi.fn(), dismiss: vi.fn(),
  }),
}));

const snapshots = ontologyApi.snapshots as unknown as Mock;
const rollbackSnapshot = ontologyApi.rollbackSnapshot as unknown as Mock;
const onRolledBack = vi.fn();

const ROWS = [
  {
    id: 31,
    base_fingerprint: 'abcdef0123456789abcdef0123456789',
    object_count: 12,
    size_bytes: 2048,
    created_by: 'alice',
    created_at: '2026-12-09T10:00:00',
    // 故意塞正文：列表不该把它渲染出来
    json_content: 'SHOULD_NOT_RENDER',
  },
  {
    id: 30,
    base_fingerprint: 'ffffffffffffffffffffffffffffffff',
    object_count: 11,
    size_bytes: 1024,
    created_by: '',
    created_at: '2026-12-08T09:00:00',
  },
];

const ROLLBACK_RESULT = {
  mode: 'rollback',
  model_id: 7,
  snapshot_id: 31,
  snapshot_base_fingerprint: 'abcdef0123456789abcdef0123456789',
  snapshot_created_at: '2026-12-09 10:00:00',
  draft_pending: true,
  warnings: ['对象「临时对象」将被移除'],
  destructive: true,
  note: '已按快照内容写入草案（未生效）',
};

function renderPanel(overrides: Partial<React.ComponentProps<typeof ModelSnapshotsPanel>> = {}) {
  return render(
    <ModelSnapshotsPanel modelId={7} canEdit onRolledBack={onRolledBack} {...overrides} />,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  snapshots.mockResolvedValue({ data: { model_id: 7, keep: 20, items: ROWS } });
  rollbackSnapshot.mockResolvedValue({ data: ROLLBACK_RESULT });
});

afterEach(() => {
  vi.restoreAllMocks();
  cleanup();
});

describe('发布前快照面板', () => {
  it('列表展示时间/操作人/对象数/大小/指纹前 8 位，且不渲染正文', async () => {
    renderPanel();
    expect(await screen.findByText('2026-12-09 10:00:00')).toBeInTheDocument();
    expect(screen.getByText('alice 触发')).toBeInTheDocument();
    // 该行是「对象数 · 大小 · 指纹」拼接（指纹在独立 span），故用正则匹配整行文本
    expect(screen.getByText(/12 个对象/)).toBeInTheDocument();
    expect(screen.getByText(/2\.0 KB/)).toBeInTheDocument();
    expect(screen.getByText('abcdef01')).toBeInTheDocument();
    // 保留份数口径上屏（最多保留 20 份）
    expect(screen.getByText(/最多保留 20 份/)).toBeInTheDocument();
    expect(screen.queryByText(/SHOULD_NOT_RENDER/)).toBeNull();
  });

  it('无快照时显示空态，而不是报错', async () => {
    snapshots.mockResolvedValue({ data: { model_id: 7, keep: 20, items: [] } });
    renderPanel();
    expect(await screen.findByText('暂无发布前快照')).toBeInTheDocument();
  });

  it('清单加载失败必须显式报错并可重试（不得退化成「暂无快照」）', async () => {
    snapshots.mockRejectedValueOnce({ response: { data: { detail: '模型不存在' } } });
    renderPanel();
    expect(await screen.findByText('模型不存在')).toBeInTheDocument();
    expect(screen.queryByText('暂无发布前快照')).toBeNull();

    await userEvent.click(screen.getAllByRole('button', { name: '重试' })[0]);
    await waitFor(() => expect(snapshots).toHaveBeenCalledTimes(2));
    expect(await screen.findByText('2026-12-09 10:00:00')).toBeInTheDocument();
  });

  it('回滚必须二次确认；确认后才调用接口并刷新草案状态', async () => {
    renderPanel();
    await screen.findByText('2026-12-09 10:00:00');
    await userEvent.click(screen.getAllByRole('button', { name: '回滚到这一版' })[0]);

    // 确认框写明「只写草案、需再发布」，且未确认前不得发请求
    expect(await screen.findByText('回滚到发布前快照')).toBeInTheDocument();
    expect(screen.getByText(/快照之后新增的对象\/属性\/关系会被移除/)).toBeInTheDocument();
    expect(rollbackSnapshot).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole('button', { name: '写入草案' }));
    await waitFor(() => expect(rollbackSnapshot).toHaveBeenCalledWith(7, 31));
    await waitFor(() => expect(onRolledBack).toHaveBeenCalled());
  });

  it('取消确认不得触发回滚', async () => {
    renderPanel();
    await screen.findByText('2026-12-09 10:00:00');
    await userEvent.click(screen.getAllByRole('button', { name: '回滚到这一版' })[0]);
    await userEvent.click(await screen.findByRole('button', { name: '取消' }));
    expect(rollbackSnapshot).not.toHaveBeenCalled();
    expect(onRolledBack).not.toHaveBeenCalled();
  });

  it('回滚回执的 warnings / destructive 必须上屏（不谎报「已生效」）', async () => {
    renderPanel();
    await screen.findByText('2026-12-09 10:00:00');
    await userEvent.click(screen.getAllByRole('button', { name: '回滚到这一版' })[0]);
    await userEvent.click(await screen.findByRole('button', { name: '写入草案' }));

    expect(await screen.findByText('已写入草案，请到「变更对比」审阅后发布')).toBeInTheDocument();
    expect(screen.getByText('发布前请注意')).toBeInTheDocument();
    expect(screen.getByText('对象「临时对象」将被移除')).toBeInTheDocument();
    expect(screen.getByText('已按快照内容写入草案（未生效）')).toBeInTheDocument();
  });

  it('回滚失败必须透传服务端错因，不得报成功', async () => {
    rollbackSnapshot.mockRejectedValue({ response: { data: { detail: '快照不存在' } } });
    renderPanel();
    await screen.findByText('2026-12-09 10:00:00');
    await userEvent.click(screen.getAllByRole('button', { name: '回滚到这一版' })[0]);
    await userEvent.click(await screen.findByRole('button', { name: '写入草案' }));

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('快照不存在'));
    expect(onRolledBack).not.toHaveBeenCalled();
  });

  it('不可编辑时不渲染回滚入口（系统本体可留底但不可回滚）', async () => {
    renderPanel({ canEdit: false });
    await screen.findByText('2026-12-09 10:00:00');
    expect(screen.queryByRole('button', { name: '回滚到这一版' })).toBeNull();
  });
});
