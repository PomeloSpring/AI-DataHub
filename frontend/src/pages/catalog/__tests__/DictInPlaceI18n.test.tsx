import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import MetricFormDialog from '../MetricFormDialog';
import { EditDimensionDialog, buildDimensionI18nPatch, type DictDimension } from '../DimensionsDictTab';
import { metricsApi } from '@/api/metrics';
import { mergeI18nPatch, parseI18nBlob } from '@/lib/i18nValue';
import { toast } from '@/lib/toast';

vi.mock('@/api/metrics', () => ({
  metricsApi: {
    filters: vi.fn(), create: vi.fn(), update: vi.fn(),
    updateDimension: vi.fn(), createDimension: vi.fn(),
  },
}));

const FACETS: any = {
  metrics: { categories: [{ value: '交易', count: 1 }], tags: [] },
  objects: [{ key: 'orders', display_name: '订单' }],
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(metricsApi.update).mockResolvedValue({ data: { success: true } } as any);
  vi.mocked(metricsApi.updateDimension).mockResolvedValue({ data: { success: true } } as any);
  vi.spyOn(toast, 'success').mockReturnValue(0 as any);
  vi.spyOn(toast, 'error').mockReturnValue(0 as any);
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe('字典就地英文输入 — 双入口同源 patch', () => {
  it('buildDimensionI18nPatch：清空传 "" 删除、已删中文码清理英文残留、不动其它路径译文', () => {
    const prev = {
      name: { 'en-US': 'Old Status' },
      value_labels: { 'en-US': { removed: 'Removed' } },
      other: { 'en-US': 'keep-me' },
    };
    const patch = buildDimensionI18nPatch(prev, '  Order Status ', { '1': '启用', '0': '停用' }, { '1': 'Enabled', '0': '' });
    expect(patch).toEqual({
      name: { 'en-US': 'Order Status' },
      value_labels: { 'en-US': { '1': 'Enabled', '0': '', removed: '' } },
    });
    const merged = mergeI18nPatch(prev, patch);
    expect(merged.name['en-US']).toBe('Order Status');
    expect(merged.value_labels['en-US']).toEqual({ '1': 'Enabled' }); // 空串与空壳被深合并清理
    expect(merged.other['en-US']).toBe('keep-me'); // 管理台写的其它路径不受影响
  });

  it('维度编辑弹窗回填已有英文展示名与枚举英文，保存时提交单路径 patch 且不污染中文 value_labels / name_en', async () => {
    const dim: DictDimension = {
      id: 9, name: '订单状态', name_en: 'order_status', category: '状态枚举', level: 0, hierarchy: '',
      target_table: 't_order', target_column: 'status', bound_object_key: 'order', aliases: [],
      value_labels: { '1': '启用', '0': '停用' },
      certified: 0, is_active: 1, datasource_id: 0, description: '',
      i18n: JSON.stringify({ name: { 'en-US': 'Old Status' }, value_labels: { 'en-US': { '1': 'Old Enabled' } } }),
    };
    render(<EditDimensionDialog dimension={dim} categories={['状态枚举']} onClose={() => {}} onSaved={() => {}} />);

    const nameInput = screen.getByTestId('dim-name-en') as HTMLInputElement;
    expect(nameInput.value).toBe('Old Status');
    expect(screen.getByTestId('dim-vl-en-1')).toHaveValue('Old Enabled');
    expect(screen.getByTestId('dim-vl-en-0')).toHaveValue('');

    const user = userEvent.setup();
    await user.clear(nameInput);
    await user.type(nameInput, 'Order Status');
    await user.clear(screen.getByTestId('dim-vl-en-1'));
    await user.type(screen.getByTestId('dim-vl-en-1'), 'Enabled');
    await user.type(screen.getByTestId('dim-vl-en-0'), 'Disabled');

    const dlg = screen.getByRole('dialog');
    await user.click(within(dlg).getByRole('button', { name: '保存' }));

    await waitFor(() => expect(metricsApi.updateDimension).toHaveBeenCalledTimes(1));
    const [id, body] = vi.mocked(metricsApi.updateDimension).mock.calls[0];
    expect(id).toBe(9);
    expect(body.value_labels).toEqual({ '1': '启用', '0': '停用' }); // 中文事实源原样
    expect(body.name_en).toBe('order_status'); // 标识键不被英文展示名覆盖
    expect(body.i18n).toEqual({
      name: { 'en-US': 'Order Status' },
      value_labels: { 'en-US': { '1': 'Enabled', '0': 'Disabled' } },
    });
  });

  it('维度编辑清空英文展示名与英文枚举后保存传 ""（后端据此删除英文覆盖并回落中文）', async () => {
    const dim: DictDimension = {
      id: 10, name: '状态', name_en: 'status', category: '状态枚举', level: 0, hierarchy: '',
      target_table: 't_order', target_column: 'status', bound_object_key: 'order', aliases: [],
      value_labels: { '1': '启用' }, certified: 0, is_active: 1, datasource_id: 0, description: '',
      i18n: { name: { 'en-US': 'Status' }, value_labels: { 'en-US': { '1': 'Enabled' } } },
    };
    render(<EditDimensionDialog dimension={dim} onClose={() => {}} onSaved={() => {}} />);
    const user = userEvent.setup();
    await user.clear(screen.getByTestId('dim-name-en'));
    await user.clear(screen.getByTestId('dim-vl-en-1'));
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: '保存' }));

    await waitFor(() => expect(metricsApi.updateDimension).toHaveBeenCalledTimes(1));
    const [, body] = vi.mocked(metricsApi.updateDimension).mock.calls[0];
    expect(body.i18n).toEqual({
      name: { 'en-US': '' },
      value_labels: { 'en-US': { '1': '' } },
    });
    const merged = mergeI18nPatch(parseI18nBlob(dim.i18n), body.i18n);
    expect(merged).toEqual({}); // 清理后无残留空壳
  });

  it('指标弹窗英文展示名读写 i18n.name[en-US]，清空保存传 ""，name/display_name 中文事实源不变', async () => {
    const metric: any = {
      id: 7, name: '交易额', display_name: '交易额', name_en: 'gmv',
      calculation_type: 'sum', expression: 'SUM(amount)', unit: '', target_table: 't_order',
      target_column: 'amount', bound_object_key: 'order', category: '交易', tags: [],
      i18n: { name: { 'en-US': 'GMV' } },
    };
    render(<MetricFormDialog metric={metric} facets={FACETS} onClose={() => {}} onSaved={() => {}} />);
    const nameEn = screen.getByTestId('metric-name-en') as HTMLInputElement;
    expect(nameEn.value).toBe('GMV');

    const user = userEvent.setup();
    await user.clear(nameEn);
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: /保存/ }));

    await waitFor(() => expect(metricsApi.update).toHaveBeenCalledTimes(1));
    const [id, body] = vi.mocked(metricsApi.update).mock.calls[0];
    expect(id).toBe(7);
    expect(body.i18n).toEqual({ name: { 'en-US': '' } });
    expect(body.name).toBe('交易额');
    expect(body.display_name).toBe('交易额');
  });
});
