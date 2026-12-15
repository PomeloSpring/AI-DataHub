/**
 * 对外 MCP 网关令牌面板（`McpTokensPanel`）契约：
 *
 * 1. 显隐按**权限码** `mcp:token`：无码者整块不渲染，且**不发请求**（不白跑 403）；
 * 2. 展示一律用后端随行给的可读名 —— 裸 id 只能出现在 title 里，不得当名称渲染；
 * 3. 录入一律从资源清单里选（SearchSelect），不手输 id；工作空间只列所选用户名下的；
 * 4. 选项加载失败必须显式可见 + 可重试，不得伪装成「暂无可选项」（no-silent-degradation）；
 * 5. 预览与签发走真实端点，签发明文**只此一次**显示，关掉即不可再见；
 * 6. 网关不设令牌范围档位：签发/预览**不传 `tool_scope`**（后端 `extra="forbid"`，传了会 422），
 *    清单也**不渲染范围列** —— 能力面由身份授权决定，显示「只读/读写」 是把真实授权面说成
 *    固定档位的空承诺；历史 full 令牌同样不显示；
 * 7. **已失效的令牌可删除**（走 `/permanent`，二次确认带令牌名），仍生效的只能吊销；
 *    删除失败必须显式报错且行不消失，不得伪装成已删除；
 * 8. **AS-BOT 候选按所选用户收窄**：只列角色绑定 + 额外授权，不给全库清单（选了用户
 *    不可达的 bot 只会签出一枚签发时就被拒的令牌）；已授权但配置不可用的项显式列出。
 */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import McpTokensPanel from '../McpTokensPanel';
import client from '@/api/client';
import { toast } from '@/lib/toast';
import { usePermissionStore } from '@/stores/permissionStore';

vi.mock('@/api/client', () => ({
  default: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
}));

vi.mock('@/lib/toast', () => ({
  toast: {
    success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn(),
    dismiss: vi.fn(), custom: vi.fn(), promise: vi.fn(),
  },
}));

const USER_ID = 1791022918038;
const ADMIN_ID = 1778154925;
/** 真实缺陷样本：display_name（伍志伟）顶掉了登录名 wuzhiwei —— 只给 name 时搜不到人 */
const ENGINEER_ID = 1794879356998;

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

const EXPIRED_ROW = {
  ...TOKEN_ROW,
  id: 6,
  name: '过期令牌',
  effective_status: 'expired',
  expires_at: '2026-01-01 00:00:00',
};

const OPTIONS = {
  users: [
    { id: USER_ID, name: 'zhangsan', username: 'zhangsan', role: 'analyst',
      role_name: '数据分析师', status: 'active' },
    { id: ENGINEER_ID, name: '伍志伟', username: 'wuzhiwei', role: 'dataEngine',
      role_name: '数据工程师', status: 'active' },
  ],
  workspaces: [
    { id: 100, name: '华东数据', owner_id: USER_ID, owner_name: 'zhangsan' },
    { id: 200, name: '华南数据', owner_id: 999, owner_name: 'lisi' },
  ],
  // AS-BOT 候选**不在** options 里：它取决于所选用户（见 BOTS_BY_USER）
};

/** 按用户收窄的 AS-BOT 候选（含不可用项），与后端 `/options/as-bots` 同形 */
const BOTS_BY_USER: Record<number, unknown> = {
  [USER_ID]: {
    as_bots: [{ as_bot_key: 'analyst', name: '数据分析师', grant_source: 'role' }],
    role_default_available: true,
    unavailable: [],
  },
  [ENGINEER_ID]: {
    as_bots: [
      { as_bot_key: 'dataEngine', name: '数据工程师', grant_source: 'role' },
      { as_bot_key: 'studio', name: 'Studio', grant_source: 'extra' },
    ],
    role_default_available: true,
    unavailable: [{ as_bot_key: 'broken', name: '坏配置', grant_source: 'extra', reason: '模型未配置' }],
  },
};

const grant = (perms: string[]) =>
  usePermissionStore.setState({ perms, unrestricted: false, loaded: true });

const mockList = (rows: unknown[] = [TOKEN_ROW, REVOKED_ROW]) =>
  vi.mocked(client.get).mockImplementation(async (url: string, config?: any) => {
    if (url === '/admin/mcp-tokens') return { data: { items: rows } } as never;
    if (url === '/admin/mcp-tokens/options') return { data: OPTIONS } as never;
    if (url === '/admin/mcp-tokens/options/as-bots') {
      return { data: BOTS_BY_USER[Number(config?.params?.user_id)] ?? { as_bots: [], role_default_available: false, unavailable: [] } } as never;
    }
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

  it('清单不渲染范围档位列：能力面由身份授权决定，历史 full 令牌也不显示「读写/只读」', async () => {
    mockList([TOKEN_ROW, LEGACY_FULL_ROW]);
    render(<McpTokensPanel />);
    expect(await screen.findByText('历史读写令牌')).toBeTruthy();
    // 后端仍随行回历史列 tool_scope，但面板不得把它渲染成档位（那是空承诺）
    expect(screen.queryByText('范围')).toBeNull();
    expect(screen.queryByText('只读')).toBeNull();
    expect(screen.queryByText('读写')).toBeNull();
    expect(screen.queryByText(/网关已不再提供写动作/)).toBeNull();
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

  it('已失效（已吊销/已过期）的令牌给删除入口并走 /permanent，仍生效的只能吊销', async () => {
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true);
    mockList([TOKEN_ROW, REVOKED_ROW, EXPIRED_ROW]);
    render(<McpTokensPanel />);
    // 这批行里 zhangsan 出现多次（过期行沿用同一用户），用唯一的令牌名等清单到位
    await screen.findByText('旧令牌');
    expect(screen.getAllByRole('button', { name: /吊销/ })).toHaveLength(1);
    const del = screen.getAllByRole('button', { name: /删除/ });
    expect(del).toHaveLength(2);
    fireEvent.click(del[0]);
    // 硬删除与吊销是两个端点：同一个 DELETE 动词承载两种范围会让人分不清删掉了什么
    await waitFor(() => expect(client.delete).toHaveBeenCalledWith('/admin/mcp-tokens/4/permanent'));
    // 二次确认必须带令牌名（不是 id）并说明不可恢复
    expect(confirmSpy).toHaveBeenCalledWith(expect.stringContaining('旧令牌'));
    expect(confirmSpy).toHaveBeenCalledWith(expect.stringContaining('不可恢复'));
  });

  it('删除二次确认取消时不发请求', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(false);
    mockList([REVOKED_ROW]);
    render(<McpTokensPanel />);
    await screen.findByText('旧令牌');
    fireEvent.click(screen.getByRole('button', { name: /删除/ }));
    await waitFor(() => expect(client.delete).not.toHaveBeenCalled());
  });

  it('删除失败必须显式报错且行不消失，不得伪装成已删除', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    vi.mocked(client.delete).mockRejectedValue(Object.assign(new Error('boom'), {
      response: { data: { detail: '令牌仍可用，请先吊销再删除' } },
    }));
    mockList([REVOKED_ROW]);
    render(<McpTokensPanel />);
    await screen.findByText('旧令牌');
    fireEvent.click(screen.getByRole('button', { name: /删除/ }));
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(
      expect.stringContaining('令牌仍可用，请先吊销再删除'),
    ));
    expect(screen.getByText('旧令牌')).toBeTruthy();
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

  it('签发表单不提供范围选项：网关不设档位，能力面由所绑身份决定', async () => {
    render(<McpTokensPanel />);
    await screen.findByText('zhangsan');
    await openForm();
    expect(screen.getByText(/网关不设令牌范围档位/)).toBeTruthy();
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
            site_labels: ['华东'],
            tools: [{ name: 'run_semantic_query', description: '语义查询' }],
            not_exposed: [{
              name: 'check_sql',
              reason: '裸 SQL 入口不开放：外部走语义层与预制数据集',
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
    // 请求体不得带 tool_scope（网关不设档位，后端 extra="forbid" 会 422）
    await waitFor(() => expect(client.post).toHaveBeenCalledWith(
      '/admin/mcp-tokens/preview',
      { user_id: USER_ID, workspace_id: 100, as_bot_key: '' },
    ));
    expect(await screen.findByText('run_semantic_query')).toBeTruthy();
    expect(screen.getByText(/裸 SQL 入口不开放/)).toBeTruthy();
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

  it('用户搜索按登录名/角色命中，展示用可读名（display_name 顶掉 username 的历史缺陷）', async () => {
    render(<McpTokensPanel />);
    await screen.findByText('zhangsan');
    await openForm();
    fireEvent.click(screen.getByRole('combobox', { name: '绑定用户' }));
    const search = await screen.findByPlaceholderText('输入关键词过滤…');
    // 实测缺陷：伍志伟的 label/description/value 都不含 wuzhiwei，搜登录名只出 wuzhiwei2
    fireEvent.change(search, { target: { value: 'wuzhiwei' } });
    const opt = await screen.findByRole('option', { name: /伍志伟/ });
    expect(opt.textContent).toContain('数据工程师');
    expect(screen.queryByRole('option', { name: /zhangsan/ })).toBeNull();
    // 搜角色可读名与内部名同样命中
    fireEvent.change(search, { target: { value: '数据工程师' } });
    expect(await screen.findByRole('option', { name: /伍志伟/ })).toBeTruthy();
    fireEvent.change(search, { target: { value: 'dataEngine' } });
    expect(await screen.findByRole('option', { name: /伍志伟/ })).toBeTruthy();
  });

  it('AS-BOT 候选只列所选用户可达的，不给全库清单；不可用项显式列出', async () => {
    render(<McpTokensPanel />);
    await screen.findByText('zhangsan');
    await openForm();
    // 未选用户时不可选：候选取决于用户，不能先摆一份全库清单
    expect(screen.getByRole('combobox', { name: 'AS-BOT' }).hasAttribute('disabled')).toBe(true);
    fireEvent.click(screen.getByRole('combobox', { name: '绑定用户' }));
    fireEvent.click(await screen.findByRole('option', { name: /伍志伟/ }));
    await waitFor(() => expect(client.get).toHaveBeenCalledWith(
      '/admin/mcp-tokens/options/as-bots', { params: { user_id: ENGINEER_ID } },
    ));
    fireEvent.click(screen.getByRole('combobox', { name: 'AS-BOT' }));
    const names = (await screen.findAllByRole('option')).map((o) => o.textContent || '');
    expect(names.some((n) => n.includes('按角色默认'))).toBe(true);
    expect(names.some((n) => n.includes('数据工程师'))).toBe(true);
    expect(names.some((n) => n.includes('Studio'))).toBe(true);
    // 全库清单里的其他 bot（管理员助手/销售/查看者…）不得出现：选了必被拒签
    expect(names.some((n) => n.includes('管理员助手'))).toBe(false);
    // 已授权但配置不可用的项：不进候选（选了必被拒签），也不静默消失
    expect(screen.queryByRole('option', { name: /坏配置/ })).toBeNull();
    expect(screen.getByText('以下 AS-BOT 已授权给该用户，但配置不可用，未列入候选：')).toBeTruthy();
    expect(screen.getByText('坏配置：模型未配置')).toBeTruthy();
  });

  it('该用户没有任何可用 AS-BOT 时显式说明，且不给「按角色默认」', async () => {
    vi.mocked(client.get).mockImplementation(async (url: string) => {
      if (url === '/admin/mcp-tokens') return { data: { items: [TOKEN_ROW] } } as never;
      if (url === '/admin/mcp-tokens/options') return { data: OPTIONS } as never;
      if (url === '/admin/mcp-tokens/options/as-bots') {
        return { data: { as_bots: [], role_default_available: false, unavailable: [] } } as never;
      }
      return { data: [] } as never;
    });
    render(<McpTokensPanel />);
    await screen.findByText('zhangsan');
    await openForm();
    fireEvent.click(screen.getByRole('combobox', { name: '绑定用户' }));
    fireEvent.click(await screen.findByRole('option', { name: /zhangsan/ }));
    fireEvent.click(await screen.findByRole('combobox', { name: 'AS-BOT' }));
    expect(await screen.findByText('该用户没有可用的 AS-BOT（角色未绑定，也没有额外授权）')).toBeTruthy();
    // 留空（按角色默认）在无角色绑定项时会被 resolve_profile 拒，不能摆在候选里
    expect(screen.queryByRole('option', { name: /按角色默认/ })).toBeNull();
    expect(screen.queryByText('暂无可选项')).toBeNull();
  });

  it('AS-BOT 候选加载失败必须显式可见 + 可重试，不得伪装成「该用户没有可用 AS-BOT」', async () => {
    vi.mocked(client.get).mockImplementation(async (url: string) => {
      if (url === '/admin/mcp-tokens') return { data: { items: [TOKEN_ROW] } } as never;
      if (url === '/admin/mcp-tokens/options') return { data: OPTIONS } as never;
      if (url === '/admin/mcp-tokens/options/as-bots') {
        throw Object.assign(new Error('boom'), { response: { data: { detail: 'AS-BOT 配置表不可用' } } });
      }
      return { data: [] } as never;
    });
    render(<McpTokensPanel />);
    await screen.findByText('zhangsan');
    await openForm();
    fireEvent.click(screen.getByRole('combobox', { name: '绑定用户' }));
    fireEvent.click(await screen.findByRole('option', { name: /zhangsan/ }));
    fireEvent.click(await screen.findByRole('combobox', { name: 'AS-BOT' }));
    expect(await screen.findByText('加载签发选项失败：AS-BOT 配置表不可用')).toBeTruthy();
    expect(screen.getByRole('button', { name: /重试/ })).toBeTruthy();
    expect(screen.queryByText('该用户没有可用的 AS-BOT（角色未绑定，也没有额外授权）')).toBeNull();
  });
});
