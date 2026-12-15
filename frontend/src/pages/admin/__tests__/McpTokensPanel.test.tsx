/**
 * 对外 MCP 网关令牌面板（`McpTokensPanel`）契约：
 *
 * 1. 显隐按**权限码** `mcp:token`：无码者整块不渲染，且**不发请求**（不白跑 403）；
 * 2. 展示一律用后端随行给的可读名 —— 裸 id 只能出现在 title 里，不得当名称渲染；
 * 3. 录入一律从资源清单里选（SearchSelect），不手输 id；工作空间只列所选用户名下的；
 * 4. 选项加载失败必须显式可见 + 可重试，不得伪装成「暂无可选项」（no-silent-degradation）；
 * 5. 预览与签发走真实端点，签发明文**只此一次**显示，关掉即不可再见；
 * 6. 网关只给查询/检索：签发表单**不提供范围选项**（固定只读），历史读写令牌在清单里
 *    如实标注「网关已不再提供写动作」，不得显示成「读写」的空承诺。
 */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import McpTokensPanel from '../McpTokensPanel';
import client from '@/api/client';
import { usePermissionStore } from '@/stores/permissionStore';

vi.mock('@/api/client', () => ({
  default: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));

const USER_ID = 1791022918038;
const ADMIN_ID = 1778154925;

const TOKEN_ROW = {
  id: 3,
  name: 'codex 本地调试',
  token_prefix: 'adh_mcp_ab12cd34',
  user_id: USER_ID,
  user_name: 'zhangsan',
  workspace_id: 100,
  workspace_name: '华东数据',
  as_bot_key: 'analyst',
  as_bot_name: '数据分析师',
  tool_scope: 'readonly',
  effective_status: 'active',
  expires_at: '2027-03-15 10:00:00',
  last_used_at: '',
  created_at: '2026-12-15 10:00:00',
  created_by: ADMIN_ID,
  created_by_name: 'admin',
};

const REVOKED_ROW = {
  ...TOKEN_ROW,
  id: 4,
  name: '旧令牌',
  user_id: 999,
  user_name: 'lisi',
  as_bot_key: '',
  as_bot_name: '',
  effective_status: 'revoked',
  last_used_at: '2026-12-10 09:00:00',
  workspace_id: 0,
  workspace_name: '',
  created_by: 999,
  created_by_name: 'operator',
};

const LEGACY_FULL_ROW = {
  ...TOKEN_ROW,
  id: 5,
  name: '历史读写令牌',
  tool_scope: 'full',
};

const OPTIONS = {
  users: [{ id: USER_ID, name: 'zhangsan', role: 'analyst', status: 'active' }],
  workspaces: [
    { id: 100, name: '华东数据', owner_id: USER_ID, owner_name: 'zhangsan' },
    { id: 200, name: '华南数据', owner_id: 999, owner_name: 'lisi' },
  ],
  as_bots: [{ as_bot_key: 'analyst', name: '数据分析师' }],
};

const grant = (perms: string[]) =>
  usePermissionStore.setState({ perms, unrestricted: false, loaded: true });

const mockList = (rows: unknown[] = [TOKEN_ROW, REVOKED_ROW]) =>
  vi.mocked(client.get).mockImplementation(async (url: string) => {
    if (url === '/admin/mcp-tokens') return { data: { items: rows } } as never;
    if (url === '/admin/mcp-tokens/options') return { data: OPTIONS } as never;
    return { data: [] } as never;
  });

const openForm = async () => {
  fireEvent.click(screen.getByRole('button', { name: '签发令牌' }));
  return screen.findByRole('combobox', { name: '绑定用户' });
};

const pickUserAndWorkspace = async () => {
  fireEvent.click(await screen.findByRole('combobox', { name: '绑定用户' }));
  fireEvent.click(await screen.findByRole('option', { name: /zhangsan/ }));
  fireEvent.click(await screen.findByRole('combobox', { name: '工作空间' }));
  fireEvent.click(await screen.findByRole('option', { name: /华东数据/ }));
};

beforeEach(() => {
  vi.clearAllMocks();
  grant(['mcp:token']);
  mockList();
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('MCP 网关令牌面板 — 显隐与展示口径', () => {
  it('没有 mcp:token 权限码时整块不渲染，也不发任何请求', () => {
    grant(['mcp:read']);
    const { container } = render(<McpTokensPanel />);
    expect(container.firstChild).toBeNull();
    expect(vi.mocked(client.get)).not.toHaveBeenCalled();
  });

  it('清单显示可读名，id 只留在 title 里不当作名称渲染', async () => {
    render(<McpTokensPanel />);
    expect(await screen.findByText('zhangsan')).toBeTruthy();
    expect(screen.getByText('华东数据')).toBeTruthy();
    expect(screen.getByText('数据分析师')).toBeTruthy();
    expect(screen.getByText('admin')).toBeTruthy();
    expect(screen.queryByText(String(USER_ID))).toBeNull();
    expect(screen.queryByText(String(ADMIN_ID))).toBeNull();
    // 未绑 AS-BOT 的行显示「按角色默认」，不渲染空值
    expect(screen.getByText('按角色默认')).toBeTruthy();
    expect(screen.getByText('从未使用')).toBeTruthy();
  });

  it('历史读写令牌不显示成「读写」：能力面与只读相同，必须如实标注', async () => {
    mockList([TOKEN_ROW, LEGACY_FULL_ROW]);
    render(<McpTokensPanel />);
    expect(await screen.findByText('历史读写令牌')).toBeTruthy();
    expect(screen.getByText(/网关已不再提供写动作/)).toBeTruthy();
    // 不得出现「读写」这种签了也拿不到能力的空承诺
    expect(screen.queryByText('读写')).toBeNull();
  });

  it('只有仍生效的令牌给吊销入口，吊销走 DELETE', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    render(<McpTokensPanel />);
    await screen.findByText('zhangsan');
    const buttons = screen.getAllByRole('button', { name: /吊销/ });
    expect(buttons).toHaveLength(1);
    fireEvent.click(buttons[0]);
    await waitFor(() => expect(client.delete).toHaveBeenCalledWith('/admin/mcp-tokens/3'));
  });

  it('清单加载失败必须显式可见 + 可重试，不得伪装成「暂无令牌」', async () => {
    vi.mocked(client.get).mockImplementation(async (url: string) => {
      if (url === '/admin/mcp-tokens/options') return { data: OPTIONS } as never;
      throw Object.assign(new Error('boom'), { response: { data: { detail: '令牌表不可用' } } });
    });
    render(<McpTokensPanel />);
    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toContain('加载令牌清单失败');
    expect(alert.textContent).toContain('令牌表不可用');
    expect(screen.queryByText('暂无令牌')).toBeNull();
  });

  it('选项加载失败在选择框里显示原因与重试，不伪装成「暂无可选项」', async () => {
    vi.mocked(client.get).mockImplementation(async (url: string) => {
      if (url === '/admin/mcp-tokens') return { data: { items: [] } } as never;
      throw Object.assign(new Error('boom'), { response: { data: { detail: '用户清单不可用' } } });
    });
    render(<McpTokensPanel />);
    await screen.findByText('暂无令牌');
    fireEvent.click(await openForm());
    expect(await screen.findByText(/加载签发选项失败/)).toBeTruthy();
    expect(screen.getByRole('button', { name: /重试/ })).toBeTruthy();
    expect(screen.queryByText('暂无可选项')).toBeNull();
  });
});

describe('MCP 网关令牌面板 — 预览与签发', () => {
  it('工作空间只列所选用户名下的，别人的空间不进候选', async () => {
    render(<McpTokensPanel />);
    await screen.findByText('zhangsan');
    await openForm();
    fireEvent.click(screen.getByRole('combobox', { name: '绑定用户' }));
    fireEvent.click(await screen.findByRole('option', { name: /zhangsan/ }));
    fireEvent.click(await screen.findByRole('combobox', { name: '工作空间' }));
    expect(await screen.findByRole('option', { name: /华东数据/ })).toBeTruthy();
    expect(screen.queryByRole('option', { name: /华南数据/ })).toBeNull();
  });

  it('签发表单不提供范围选项：网关没有写动作，一律固定只读', async () => {
    render(<McpTokensPanel />);
    await screen.findByText('zhangsan');
    await openForm();
    expect(screen.getByText('网关只提供查询与检索能力，令牌固定为只读。')).toBeTruthy();
    expect(screen.queryByText('工具范围')).toBeNull();
    expect(screen.queryByRole('radio', { name: /读写/ })).toBeNull();
    expect(screen.queryByRole('radio', { name: /只读/ })).toBeNull();
  });

  it('预览按所选身份解析查询工具，并显示未暴露原因', async () => {
    vi.mocked(client.post).mockImplementation(async (url: string) => {
      if (url === '/admin/mcp-tokens/preview') {
        return {
          data: {
            as_bot_key: 'analyst',
            user_role: 'analyst',
            tool_scope: 'readonly',
            site_labels: ['华东'],
            tools: [{ name: 'run_semantic_query', description: '语义查询' }],
            not_exposed: [{
              name: 'save_ontology_draft',
              reason: '网关只提供查询与检索能力（不暴露工作空间、AI 层与写动作）',
            }],
            unavailable_tools: [],
          },
        } as never;
      }
      return { data: {} } as never;
    });
    render(<McpTokensPanel />);
    await screen.findByText('zhangsan');
    await openForm();
    await pickUserAndWorkspace();
    fireEvent.click(screen.getByRole('button', { name: '预览可调用工具' }));
    await waitFor(() => expect(client.post).toHaveBeenCalledWith(
      '/admin/mcp-tokens/preview',
      { user_id: USER_ID, workspace_id: 100, as_bot_key: '', tool_scope: 'readonly' },
    ));
    expect(await screen.findByText('run_semantic_query')).toBeTruthy();
    expect(screen.getByText(/不暴露工作空间/)).toBeTruthy();
  });

  it('签发明文只显示一次：请求体把 AS-BOT 哨兵转空串，关掉后清单里不残留明文', async () => {
    vi.mocked(client.post).mockImplementation(async (url: string, body: unknown) => {
      if (url === '/admin/mcp-tokens') {
        const name = (body as { name: string }).name;
        return { data: { id: 9, name, token: 'adh_mcp_PLAINTEXT', token_prefix: 'adh_mcp_PLAIN' } } as never;
      }
      return { data: {} } as never;
    });
    render(<McpTokensPanel />);
    await screen.findByText('zhangsan');
    await openForm();
    fireEvent.change(screen.getByLabelText('用途备注'), { target: { value: 'codex' } });
    await pickUserAndWorkspace();
    fireEvent.click(screen.getByRole('button', { name: '签发' }));
    await waitFor(() => expect(client.post).toHaveBeenCalledWith('/admin/mcp-tokens', {
      name: 'codex',
      user_id: USER_ID,
      workspace_id: 100,
      as_bot_key: '',
      tool_scope: 'readonly',
      expires_in_days: 90,
    }));
    expect(await screen.findByText('adh_mcp_PLAINTEXT')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '我已保存' }));
    await waitFor(() => expect(screen.queryByText('adh_mcp_PLAINTEXT')).toBeNull());
  });

  it('缺用户或工作空间时拒签并提示，不发请求', async () => {
    render(<McpTokensPanel />);
    await screen.findByText('zhangsan');
    await openForm();
    fireEvent.change(screen.getByLabelText('用途备注'), { target: { value: 'codex' } });
    fireEvent.click(screen.getByRole('button', { name: '签发' }));
    await waitFor(() => expect(client.post).not.toHaveBeenCalled());
  });
});
