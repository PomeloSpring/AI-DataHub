import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import EmbedIntegrationPage from '../EmbedIntegrationPage';
import IntegrationApps from '../IntegrationApps';
import IntegrationLogs from '../IntegrationLogs';
import { roleOptionsOf } from '../embedTypes';
import client from '@/api/client';
import { TooltipProvider } from '@/components/ui/tooltip';

const mockUseHasPerm = vi.fn((code: string) => code === 'embed:manage');
vi.mock('@/stores/permissionStore', () => ({
  useHasPerm: (code: string) => mockUseHasPerm(code),
}));

vi.mock('@/api/client', () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));

const APPS = [{
  id: 7,
  name: '宿主经营门户',
  description: '集团门户嵌入',
  status: 'active',
  enable_chat: false,
  allowed_dashboards: [101, 999],
  allowed_datasets: [201, 888],
  allowed_tables: [],
  rate_limit: 60,
  rate_limit_per_min: 60,
  bound_role_id: 88,
  bound_role_name: '嵌入只读角色',
  bound_role_inactive: false,
  last_used_at: '2026-12-30T09:00:00',
  created_at: '2026-12-01T09:00:00',
}];

const DASH_OPTIONS = [{ id: 101, name: '经营总览数据页', workspace_name: '默认空间' }];
const DS_OPTIONS = [{ id: 201, name: '销售日报数据集', description: '按天汇总销售额', visibility: 'workspace' }];
const ROLE_OPTIONS = [
  { id: 88, name: 'embed_ro', display_name: '嵌入只读角色', is_active: true },
  { id: 89, name: 'ops_ro', display_name: '运营角色', is_active: true },
  { id: 90, name: 'disabled_r', display_name: '停用角色', is_active: false },
];

function renderWithProviders(ui: React.ReactElement) {
  return render(<TooltipProvider>{ui}</TooltipProvider>);
}

describe('看板嵌入管理页与集成组件', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    mockUseHasPerm.mockImplementation((code: string) => code === 'embed:manage');
    vi.mocked(client.get).mockImplementation(async (url: string, config?: any) => {
      if (url === '/embed/applications') return { data: { items: APPS, total: APPS.length } } as any;
      if (url === '/embed/options/dashboards') return { data: { items: DASH_OPTIONS } } as any;
      if (url === '/embed/options/datasets') return { data: { items: DS_OPTIONS } } as any;
      if (url === '/embed/options/roles') return { data: { items: ROLE_OPTIONS } } as any;
      if (url === '/embed/logs') return {
        data: {
          total: 2,
          page: 1,
          page_size: 20,
          items: [
            { id: 1, app_id: 7, app_name: '宿主经营门户', user_name: 'readonly', action: 'dashboard_view', detail: '加载嵌入看板「经营总览数据页」', status: 'success', error_message: null, created_at: '2026-12-30T10:00:00' },
            { id: 2, app_id: 0, app_name: null, user_name: '', action: 'auth_verify', detail: 'App Key 校验失败', status: 'failed', error_message: 'forbidden', created_at: '2026-12-30T10:01:00' },
          ],
        },
      } as any;
      throw new Error(`unexpected GET ${url} ${JSON.stringify(config?.params)}`);
    });
    vi.mocked(client.put).mockResolvedValue({ data: { success: true } } as any);
    vi.mocked(client.post).mockResolvedValue({
      data: {
        id: 99, api_key: 'ak-onetime-secret-123', app_key: 'ak-onetime-secret-123', success: true,
        embed_access_token: 'preview-at-xyz', embed_refresh_token: 'preview-rt-xyz', dashboard_id: 101,
      },
    } as any);
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  it('持 embed:manage：嵌入配置显示名称/地址/保存与 iframe 预览按钮；预览走后端签发且不暴露 App Key', async () => {
    renderWithProviders(<EmbedIntegrationPage />);
    expect(await screen.findByTestId('embed-address-input')).toHaveValue(`${window.location.origin}/embed/view/101`);

    // 已选看板 Badge 显示名称；清单缺失的 999 显示可读提示而非裸数字
    const group = screen.getByRole('group', { name: /看板/ });
    expect(within(group).getByText('经营总览数据页')).toBeInTheDocument();
    expect(within(group).getByText('看板已删除或不在清单')).toBeInTheDocument();

    // API 数据集白名单：显示名称，缺失数据集显示可读标注而非裸 id
    const dsGroup = screen.getByRole('group', { name: /数据集清单/ });
    expect(within(dsGroup).getByText('销售日报数据集')).toBeInTheDocument();
    expect(within(dsGroup).getByText('数据集已删除或不在清单')).toBeInTheDocument();

    // API 调用说明卡：包含三步接口路径，不泄露真实 App Key
    const usageCard = screen.getByTestId('embed-api-usage-card');
    expect(usageCard).toHaveTextContent('/api/embed/auth/verify');
    expect(usageCard).toHaveTextContent('/api/embed/datasets');
    expect(usageCard).not.toHaveTextContent('ak-onetime-secret');

    expect(screen.getByRole('button', { name: '保存配置' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'iframe 预览' }));

    await waitFor(() => expect(client.post).toHaveBeenCalledWith('/embed/applications/7/preview-token', { dashboard_id: 101 }));
    const iframe = await screen.findByTestId('embed-preview-iframe') as HTMLIFrameElement;
    expect(iframe.getAttribute('src')).toContain('/embed/view/101#token=preview-at-xyz');
    expect(iframe.getAttribute('src')).not.toContain('ak-onetime-secret');
  });

  it('保存配置显式传 allowed_dashboards（可清空）与 bound_role_id（解绑传 null）', async () => {
    renderWithProviders(<EmbedIntegrationPage />);
    await screen.findByTestId('embed-address-input');
    const combo = await screen.findByRole('combobox', { name: '绑定角色' });
    expect(combo).toHaveTextContent('嵌入只读角色');
    expect(screen.getByText('绑定角色（按其看板/数据集授权、行级过滤与脱敏出数）')).toBeInTheDocument();
    expect(screen.queryByText(/绑定嵌入用户/)).not.toBeInTheDocument();

    // 切换为另一启用角色后保存
    fireEvent.click(combo);
    fireEvent.click(await screen.findByRole('option', { name: /运营角色/ }));
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(client.put).toHaveBeenCalledTimes(1));
    let [url, body] = vi.mocked(client.put).mock.calls[0];
    expect(url).toBe('/embed/applications/7');
    expect(body).toMatchObject({
      allowed_dashboards: [101, 999],
      allowed_datasets: [201, 888],
      bound_role_id: 89,
      rate_limit: 60,
      rate_limit_per_min: 60,
      status: 'active',
    });
    expect(body).not.toHaveProperty('bound_user_id');

    // 解绑后保存传 bound_role_id = null
    fireEvent.click(screen.getByRole('combobox', { name: '绑定角色' }));
    fireEvent.click(await screen.findByRole('option', { name: '不绑定（解绑）' }));
    fireEvent.click(screen.getByRole('button', { name: '保存配置' }));
    await waitFor(() => expect(client.put).toHaveBeenCalledTimes(2));
    [, body] = vi.mocked(client.put).mock.calls[1];
    expect(body).toMatchObject({ bound_role_id: null });
    expect(body).not.toHaveProperty('bound_user_id');
  });

  it('仅持 embed:read 无 manage 码：不渲染保存/iframe 预览/新建/编辑按钮，显示只读说明', async () => {
    mockUseHasPerm.mockReturnValue(false);
    renderWithProviders(<EmbedIntegrationPage />);
    expect(await screen.findByTestId('readonly-notice')).toHaveTextContent('embed:read');
    expect(screen.queryByRole('button', { name: '保存配置' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'iframe 预览' })).not.toBeInTheDocument();

    cleanup();
    renderWithProviders(<IntegrationApps />);
    const appsPanel = await screen.findByTestId('integration-apps');
    await within(appsPanel).findByText('宿主经营门户');
    expect(within(appsPanel).queryByRole('button', { name: /新建应用/ })).not.toBeInTheDocument();
    expect(within(appsPanel).queryByRole('button', { name: '编辑' })).not.toBeInTheDocument();
    expect(within(appsPanel).queryByRole('button', { name: '轮换密钥' })).not.toBeInTheDocument();
  });

  it('集成应用 CRUD：显示看板名称而非裸 id；创建后密钥仅一次性弹窗展示且不写 localStorage', async () => {
    renderWithProviders(<IntegrationApps />);
    expect(await screen.findByText('宿主经营门户')).toBeInTheDocument();
    expect(screen.getByText('经营总览数据页')).toBeInTheDocument();
    expect(screen.getByText('看板已删除或不在清单')).toBeInTheDocument();
    expect(screen.getByText('API 数据集 2 个')).toBeInTheDocument();
    expect(screen.getByText('嵌入只读角色')).toBeInTheDocument();
    expect(screen.getByText('绑定角色')).toBeInTheDocument();
    expect(screen.queryByText('绑定嵌入用户')).not.toBeInTheDocument();

    // 编辑弹窗：角色用选择框（不手输 ID），停用角色不在候选中
    fireEvent.click(screen.getByRole('button', { name: '编辑' }));
    expect(await screen.findByText('绑定角色（决定数据权限与脱敏）')).toBeInTheDocument();
    const editCombo = screen.getByRole('combobox', { name: '绑定角色' });
    expect(editCombo).toHaveTextContent('嵌入只读角色');
    fireEvent.click(editCombo);
    fireEvent.click(await screen.findByRole('option', { name: /运营角色/ }));
    expect(screen.queryByRole('option', { name: /停用角色/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '保存' }));
    await waitFor(() => expect(client.put).toHaveBeenCalledWith('/embed/applications/7', expect.objectContaining({ bound_role_id: 89 })));

    fireEvent.click(screen.getByRole('button', { name: /新建应用/ }));
    fireEvent.change(screen.getByPlaceholderText('如：集团经营分析门户'), { target: { value: '新门户应用' } });
    fireEvent.click(screen.getByRole('button', { name: '保存' }));

    await waitFor(() => expect(client.post).toHaveBeenCalledWith('/embed/applications', expect.objectContaining({ name: '新门户应用', allowed_dashboards: [], allowed_datasets: [], bound_role_id: null })));
    expect(await screen.findByTestId('one-time-app-key')).toHaveTextContent('ak-onetime-secret-123');
    expect(localStorage.getItem('chatbi_app_keys')).toBeNull();
    expect(JSON.stringify(localStorage)).not.toContain('ak-onetime-secret-123');
  });

  it('角色候选显示 display_name，已绑定停用/删除角色回显可读标注不裸显 id', () => {
    const activeOnly = roleOptionsOf(ROLE_OPTIONS);
    expect(activeOnly.map(o => o.value)).toEqual(['88', '89']);
    expect(activeOnly[0].label).toBe('嵌入只读角色');

    const withDeleted = roleOptionsOf(ROLE_OPTIONS, { id: 1, bound_role_id: 999, bound_role_name: '' } as any);
    expect(withDeleted[0]).toMatchObject({ value: '999', label: '角色已删除或已停用' });

    const withInactive = roleOptionsOf(ROLE_OPTIONS, { id: 1, bound_role_id: 90, bound_role_name: '停用角色', bound_role_inactive: true } as any);
    expect(withInactive[0]).toMatchObject({ value: '90', label: '停用角色（已停用或已删除）' });
  });

  it('访问日志：渲染应用名/用户名/中文事件/详情与结果，不显示裸 id、无 IP 列、无手输用户 ID', async () => {
    renderWithProviders(<IntegrationLogs />);
    expect(await screen.findByText('加载嵌入看板「经营总览数据页」')).toBeInTheDocument();
    expect(screen.getAllByText('宿主经营门户').length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText('无效密钥或应用已删除')).toBeInTheDocument();
    expect(screen.getByText('查看看板')).toBeInTheDocument();
    expect(screen.getByText('令牌认证')).toBeInTheDocument();
    expect(screen.getByText('forbidden')).toBeInTheDocument();
    expect(screen.queryByText('IP')).not.toBeInTheDocument();
    expect(screen.queryByPlaceholderText(/用户ID|用户 ID/)).not.toBeInTheDocument();
    // status=success / failed 均非 error
    expect(screen.queryByText('error')).not.toBeInTheDocument();
  });
});
