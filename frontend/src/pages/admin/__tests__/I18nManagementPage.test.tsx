import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import I18nManagementPage from '../I18nManagementPage';
import client from '@/api/client';
import { usePermissionStore } from '@/stores/permissionStore';

vi.mock('@/api/client', () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const K0 = 'dashboard:101:name';
const K1 = 'chart:202:name';
const K2 = 'metric:303:name';

const ROWS = [
  {
    key: K0, domain: 'dashboard', domain_label: '看板', resource_id: 101,
    resource_name: '海外经营看板', parent_name: '海外经营看板', field_label: '看板名称',
    zh: '海外经营看板', en: '', domain_perm_ok: true,
  },
  {
    key: K1, domain: 'chart', domain_label: '图表', resource_id: 202,
    resource_name: '转化漏斗图', parent_name: '海外经营看板', field_label: '图表标题（卡片标题）',
    zh: '转化漏斗图', en: '', domain_perm_ok: true,
  },
  {
    key: K2, domain: 'metric', domain_label: '指标', resource_id: 303,
    resource_name: '支付转化率', parent_name: '指标字典', field_label: '指标英文展示名',
    zh: '支付转化率', en: '', domain_perm_ok: false,
  },
];

const GLOSSARY = [
  { id: 1, zh_term: '站点', en_term: 'Site', notes: '初始种子', is_active: 1 },
  { id: 2, zh_term: '推送', en_term: 'Push', notes: '', is_active: 1 },
];

function mockBase(over: { canManage?: boolean } = {}) {
  const canManage = over.canManage !== false;
  usePermissionStore.setState({
    loaded: true,
    unrestricted: false,
    perms: canManage ? ['i18n:read', 'i18n:manage'] : ['i18n:read'],
    allowedMenus: ['system:i18n'],
  } as any);
  vi.mocked(client.get).mockImplementation(async (url: string, config?: any) => {
    if (url === '/i18n-admin/overview') {
      return {
        data: {
          by_domain: {
            dashboard: { total: 1, translated: 0, missing: 1 },
            chart: { total: 1, translated: 0, missing: 1 },
            metric: { total: 1, translated: 0, missing: 1 },
            dimension: { total: 0, translated: 0, missing: 0 },
          },
          total: 3, translated: 0, missing: 3, glossary_total: 27, glossary_active: 27,
          can_manage: canManage, max_batch: 100,
        },
      } as any;
    }
    if (url === '/i18n-admin/items') {
      const list = ROWS.map((r) => ({ ...r }));
      return { data: { total: list.length, page: 1, size: 20, items: list, max_batch: 100 } } as any;
    }
    if (url === '/i18n-admin/glossary') {
      return { data: { total: GLOSSARY.length, items: GLOSSARY } } as any;
    }
    if (url === '/i18n-admin/export') {
      return { data: new Blob(['\ufeffkey,en\n'], { type: 'text/csv' }) } as any;
    }
    throw new Error(`unexpected GET ${url} ${JSON.stringify(config)}`);
  });
  vi.mocked(client.put).mockResolvedValue({ data: { success: true } } as any);
  vi.mocked(client.post).mockResolvedValue({ data: { success: true } } as any);
  vi.mocked(client.delete).mockResolvedValue({ data: { success: true } } as any);
  globalThis.URL.createObjectURL = vi.fn(() => 'blob:mock');
  globalThis.URL.revokeObjectURL = vi.fn();
}

beforeEach(() => { vi.clearAllMocks(); mockBase(); });
afterEach(() => {
  cleanup();
  usePermissionStore.setState({ perms: null, allowedMenus: null, unrestricted: true, loaded: false });
});

describe('多语言管理台 — 文案翻译', () => {
  it('按业务名展示资源与字段（不裸显内部 id），无原域权限的行禁选并明示原因', async () => {
    render(<I18nManagementPage />);
    await screen.findByTestId('i18n-en-0');
    expect(screen.getAllByText('海外经营看板').length).toBeGreaterThan(0);
    expect(screen.getAllByText('转化漏斗图').length).toBeGreaterThan(0);
    expect(screen.getAllByText('支付转化率').length).toBeGreaterThan(0);
    expect(screen.queryByText('303')).not.toBeInTheDocument();
    expect(screen.queryByText('99101')).not.toBeInTheDocument();

    const noPermCheck = screen.getByTestId('i18n-check-2') as HTMLInputElement;
    expect(noPermCheck.disabled).toBe(true);
    expect(screen.getByText('无原域编辑权限')).toBeInTheDocument();
  });

  it('AI 起草只填草稿不自动落库：跳过人工改过的 dirty 行并提示跳过数', async () => {
    const user = userEvent.setup();
    vi.mocked(client.post).mockImplementation(async (url: string) => {
      if (url === '/i18n-admin/ai-draft') {
        return {
          data: {
            drafts: { [K0]: 'AI Overseas Board', [K1]: 'AI Conversion Funnel' },
            missing: [], invalid: [], count: 2, model: 'test-llm',
          },
        } as any;
      }
      throw new Error(`unexpected POST ${url}`);
    });
    render(<I18nManagementPage />);
    await screen.findByTestId('i18n-en-0');

    await user.type(screen.getByTestId('i18n-en-0'), 'My Manual Board');
    await user.click(screen.getByTestId('i18n-check-0'));
    await user.click(screen.getByTestId('i18n-check-1'));
    await user.click(screen.getByTestId('i18n-ai-draft'));

    await waitFor(() => {
      expect(screen.getByTestId('i18n-en-1')).toHaveValue('AI Conversion Funnel');
    });
    expect(screen.getByTestId('i18n-en-0')).toHaveValue('My Manual Board');
    expect(client.put).not.toHaveBeenCalled(); // 不自动落库
    const notice = screen.getByTestId('i18n-notice');
    expect(notice.textContent).toContain('尚未写入数据库');
    expect(notice.textContent).toContain('跳过 1 条你手工改过但未保存的译文');
    expect(notice.textContent).toContain('已填入 1 条草稿');
  });

  it('批量保存单次请求逐条回报：部分失败时成功行清 dirty，失败行保留草稿并显示具体错因', async () => {
    const user = userEvent.setup();
    vi.mocked(client.put).mockImplementation(async (url: string, body: any) => {
      if (url === '/i18n-admin/batch-save') {
        expect(body.items).toHaveLength(2);
        expect(body.items[0]).toEqual({ key: K0, en: 'Saved Board EN' });
        return {
          data: {
            total: 2, succeeded: 1, failed: 1,
            results: [
              { key: K0, ok: true, error: '' },
              { key: K1, ok: false, error: '你不是该看板的属主，无原域编辑权限' },
            ],
          },
        } as any;
      }
      throw new Error(`unexpected PUT ${url}`);
    });
    render(<I18nManagementPage />);
    await screen.findByTestId('i18n-en-0');

    await user.type(screen.getByTestId('i18n-en-0'), 'Saved Board EN');
    await user.type(screen.getByTestId('i18n-en-1'), 'Unsaved Funnel EN');
    await user.click(screen.getByTestId('i18n-save-dirty'));

    await waitFor(() => expect(screen.getByTestId('i18n-row-error-1')).toBeInTheDocument());
    expect(screen.getByTestId('i18n-row-error-1').textContent).toContain('你不是该看板的属主');
    expect(screen.getByTestId('i18n-en-1')).toHaveValue('Unsaved Funnel EN');
    // 成功行已从 dirty 移除（保存修改计数归零）
    await waitFor(() => expect(screen.getByTestId('i18n-save-dirty')).toHaveTextContent('保存修改（1）'));
    const putCalls = vi.mocked(client.put).mock.calls.filter(([u]) => u === '/i18n-admin/batch-save');
    expect(putCalls).toHaveLength(1);
  });

  it('AI 起草遇到 503（术语表读取失败）显式中止并原样提示，不伪造草稿', async () => {
    const user = userEvent.setup();
    vi.mocked(client.post).mockRejectedValueOnce({
      response: { status: 503, data: { detail: '术语表读取失败：OperationalError' } },
    });
    render(<I18nManagementPage />);
    await screen.findByTestId('i18n-en-0');
    await user.click(screen.getByTestId('i18n-check-0'));
    await user.click(screen.getByTestId('i18n-ai-draft'));

    await waitFor(() => expect(screen.getByTestId('i18n-notice')).toHaveTextContent('术语表读取失败'));
    expect(screen.getByTestId('i18n-notice').textContent).toContain('不会静默回退到代码内置术语');
    expect(screen.getByTestId('i18n-en-0')).toHaveValue('');
    expect(client.put).not.toHaveBeenCalled();
  });

  it('CSV 导入超过 100 行前端显式拒绝、不上传服务端', async () => {
    render(<I18nManagementPage />);
    await screen.findByTestId('i18n-en-0');
    const lines = ['key,en', ...Array.from({ length: 101 }, (_, i) => `metric:${i + 1}:name,M${i}`)];
    const csv = lines.join('\n');
    const file = new File([csv], 'many.csv', { type: 'text/csv' });
    Object.defineProperty(file, 'text', { value: () => Promise.resolve(csv) });

    fireEvent.change(screen.getByTestId('i18n-csv-file'), { target: { files: [file] } });
    await waitFor(() => expect(screen.getByTestId('i18n-notice')).toHaveTextContent('单次导入最多 100 条'));
    expect(screen.getByTestId('i18n-notice').textContent).toContain('未上传服务端');
    expect(vi.mocked(client.post).mock.calls.some(([u]) => u === '/i18n-admin/import')).toBe(false);
  });

  it('CSV 导入调用 POST /import 传 csv_text（非 FormData），并透传后端 400 表头错因', async () => {
    vi.mocked(client.post).mockRejectedValueOnce({
      response: { status: 400, data: { detail: 'CSV 表头必须包含 key 与 en 两列（请使用本页导出的文件编辑后再导入）' } },
    });
    render(<I18nManagementPage />);
    await screen.findByTestId('i18n-en-0');
    const csv = 'zh,en\n看板,Board\n';
    const file = new File([csv], 'bad.csv', { type: 'text/csv' });
    Object.defineProperty(file, 'text', { value: () => Promise.resolve(csv) });

    fireEvent.change(screen.getByTestId('i18n-csv-file'), { target: { files: [file] } });
    await waitFor(() => expect(screen.getByTestId('i18n-notice')).toHaveTextContent('CSV 表头必须包含 key 与 en'));
    expect(client.post).toHaveBeenCalledWith('/i18n-admin/import', { csv_text: csv });
  });

  it('仅有 i18n:read 时写操作禁用并提示只读，导出仍可用', async () => {
    mockBase({ canManage: false });
    render(<I18nManagementPage />);
    await screen.findByTestId('i18n-en-0');
    expect(screen.getByText(/当前账号只有查看权限/)).toBeInTheDocument();
    expect(screen.getByTestId('i18n-ai-draft')).toBeDisabled();
    expect(screen.getByTestId('i18n-save-dirty')).toBeDisabled();
    expect(screen.getByTestId('i18n-import-trigger')).toBeDisabled();
    expect(screen.getByRole('button', { name: /导出 CSV/ })).not.toBeDisabled();
  });
});

describe('多语言管理台 — 术语表', () => {
  it('术语表 CRUD：加载列表、重复中文术语 400 原样提示、启停开关调 PUT', async () => {
    const user = userEvent.setup();
    vi.mocked(client.post).mockImplementation(async (url: string) => {
      if (url === '/i18n-admin/glossary') {
        throw { response: { status: 400, data: { detail: '中文术语「站点」已存在，请直接编辑原条目' } } };
      }
      return { data: { success: true } } as any;
    });
    render(<I18nManagementPage />);
    await user.click(await screen.findByTestId('tab-glossary'));
    await screen.findByDisplayValue('Site');
    expect(screen.getByDisplayValue('推送')).toBeInTheDocument();

    await user.type(screen.getByTestId('glossary-new-zh'), '站点');
    await user.type(screen.getByTestId('glossary-new-en'), 'Website');
    await user.click(screen.getByRole('button', { name: '新增术语' }));
    await waitFor(() => expect(screen.getByTestId('glossary-notice')).toHaveTextContent('中文术语「站点」已存在'));

    await user.click(screen.getByRole('switch', { name: '启停术语 站点' }));
    await waitFor(() => {
      expect(client.put).toHaveBeenCalledWith('/i18n-admin/glossary/1', { is_active: 0 });
    });
  });
});
