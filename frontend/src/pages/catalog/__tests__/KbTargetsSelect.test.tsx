import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import KbTargetsSelect from '../KbTargetsSelect';
import client from '@/api/client';
import { toast } from '@/lib/toast';
import { usePermissionStore } from '@/stores/permissionStore';

vi.mock('@/api/client', () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));
vi.mock('@/lib/toast', () => ({
  toast: { success: vi.fn(), warning: vi.fn(), error: vi.fn(), info: vi.fn() },
}));

/**
 * 模型级「同步目标知识库」多选配置（P5）口径回归：
 * 1. 治理动作按 kb:manage 裁决（无权限不渲染也不拉清单）；
 * 2. 未配置显示默认同步目标；多选保存回传 kb_ids 并回显库名；
 * 3. 清单加载失败显式报错 + 可重试，不装成“没有库”；
 * 4. 已绑但不可用的库不裸显 id：显示不可用、可取消勾选后保存清空；
 * 5. 保存失败原样外显（不静默回滚）。
 */
const mockGet = vi.mocked(client.get);
const mockPut = vi.mocked(client.put);

beforeEach(() => {
  vi.clearAllMocks();
  usePermissionStore.setState({ perms: null, allowedMenus: null, unrestricted: true, loaded: false });
  mockGet.mockResolvedValue({
    data: { items: [{ id: 11, name: '系统知识库' }, { id: 12, name: '业务知识库' }] },
  } as never);
});
afterEach(() => cleanup());

describe('KbTargetsSelect', () => {
  it('无 kb:manage 权限不渲染，也不去拉候选库', () => {
    usePermissionStore.setState({ perms: ['ontology:read'], unrestricted: false, loaded: true });
    const { container } = render(<KbTargetsSelect modelId={901} kbIds={[]} />);
    expect(container).toBeEmptyDOMElement();
    expect(mockGet).not.toHaveBeenCalled();
  });

  it('未配置显示默认目标；勾选多个保存回传 kb_ids 并回报库名', async () => {
    mockPut.mockResolvedValue({
      data: {
        success: true, model_id: 901, kb_ids: [11, 12], mode: 'explicit',
        target_names: ['系统知识库', '业务知识库'], removed_kb_ids: [],
      },
    } as never);
    const onSaved = vi.fn();
    render(<KbTargetsSelect modelId={901} kbIds={[]} onSaved={onSaved} />);
    await waitFor(() => expect(mockGet).toHaveBeenCalledWith('/catalog/ontology/kb-sync-options'));
    const trigger = screen.getByRole('button', { name: '同步目标' });
    expect(trigger.textContent).toContain('默认（按模型归属）');

    await userEvent.click(trigger);
    const boxes = await screen.findAllByRole('checkbox');
    expect(boxes).toHaveLength(2);
    await userEvent.click(boxes[0]);
    await userEvent.click(boxes[1]);
    await userEvent.click(screen.getByRole('button', { name: '保存同步目标' }));

    await waitFor(() => expect(mockPut).toHaveBeenCalledWith(
      '/catalog/ontology/models/901/kb', { kb_ids: [11, 12] }));
    expect(vi.mocked(toast.success)).toHaveBeenCalledWith('同步目标已保存：系统知识库 / 业务知识库');
    await waitFor(() => expect(onSaved).toHaveBeenCalledWith([11, 12]));
  });

  it('清单加载失败显式报错并可重试', async () => {
    mockGet.mockRejectedValueOnce(new Error('boom'));
    render(<KbTargetsSelect modelId={901} kbIds={[]} />);
    await userEvent.click(screen.getByRole('button', { name: '同步目标' }));
    expect(await screen.findByText('知识库清单加载失败，无法配置同步目标')).toBeTruthy();
    expect(screen.queryByRole('checkbox')).toBeNull();

    mockGet.mockResolvedValue({ data: { items: [{ id: 11, name: '系统知识库' }] } } as never);
    await userEvent.click(screen.getByRole('button', { name: /重试/ }));
    await waitFor(() => expect(screen.getAllByRole('checkbox')).toHaveLength(1));
  });

  it('已绑但不可用的库不裸显 id：显示不可用，可取消勾选后保存恢复默认', async () => {
    mockPut.mockResolvedValue({
      data: {
        success: true, model_id: 901, kb_ids: [], mode: 'default',
        target_names: [], removed_kb_ids: [99],
      },
    } as never);
    const onSaved = vi.fn();
    render(<KbTargetsSelect modelId={901} kbIds={[99]} onSaved={onSaved} />);
    const trigger = screen.getByRole('button', { name: '同步目标' });
    await waitFor(() => expect(trigger.textContent).toContain('知识库已删除或不可用'));
    expect(trigger.textContent).not.toContain('99');

    await userEvent.click(trigger);
    const boxes = await screen.findAllByRole('checkbox');
    expect(boxes).toHaveLength(3);
    const bad = boxes[2];
    expect(bad).toBeChecked();
    expect(screen.getByTitle('ID: 99')).toBeTruthy();   // 原 id 仅作排查提示，不当名称

    await userEvent.click(bad);
    await userEvent.click(screen.getByRole('button', { name: '保存同步目标' }));
    await waitFor(() => expect(mockPut).toHaveBeenCalledWith(
      '/catalog/ontology/models/901/kb', { kb_ids: [] }));
    expect(vi.mocked(toast.success)).toHaveBeenCalledWith('已恢复默认同步目标（按模型归属）');
  });

  it('保存失败原样外显（不静默关闭/回滚）', async () => {
    mockPut.mockRejectedValue({ response: { data: { detail: '同步目标知识库不可用：旧库（知识库未启用）' } } });
    render(<KbTargetsSelect modelId={901} kbIds={[]} />);
    await userEvent.click(screen.getByRole('button', { name: '同步目标' }));
    const boxes = await screen.findAllByRole('checkbox');
    await userEvent.click(boxes[0]);
    await userEvent.click(screen.getByRole('button', { name: '保存同步目标' }));
    expect(await screen.findByText('同步目标知识库不可用：旧库（知识库未启用）')).toBeTruthy();
  });
});
