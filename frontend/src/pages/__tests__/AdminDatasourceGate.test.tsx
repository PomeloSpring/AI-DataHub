/** 数据源「取数并发闸门」录入（对应 `backend/core/query_gate.py`）。

需求原话是“最大连接数，避免多个图表/多个用户同时查询把资源打爆，耗尽时优雅提醒排队中、
请稍后再试”。落进 UI 就是三件事，这里逐条锁死：
1. **SQL 型也必须能配**：恰恰是 SQL 型每次取数新建连接、根本没有池，
   只给 ES 摆旋钮等于把需求做在了不需要它的那一侧；
2. 已配的值必须回填、改值必须写进 `extra_config`（不新增裸字段），否则“看得见但改不动”；
3. `queue_wait_sec = 0` 是真配置（不排队直接拒），不得被 `if (值)` 那样的真值判断吃掉
   —— 这类“填了 0 结果等于没填”是配置面最隐蔽的缺陷。
*/
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { DatasourceTab } from '../Admin';
import client from '@/api/client';

vi.mock('@/api/client', () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));
vi.mock('@/lib/toast', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }));

const row = (over: Record<string, any> = {}) => ({
  id: 1, name: 'prd-cn', db_type: 'mysql', host: '10.0.0.1', port: 3306,
  username: 'adh', database_name: 'adh', site_code: '', is_default: 0, ssl: 0,
  extra_config: { connect_timeout_sec: 5, read_timeout_sec: 120 },
  ...over,
});

async function renderTab(rows: any[] = [row()]) {
  vi.mocked(client.get).mockImplementation(async (url: any) => {
    if (url === '/datasources') return { data: rows };
    return { data: [] };
  });
  render(<DatasourceTab />);
  await waitFor(() => expect(screen.getByText(rows[0].name)).toBeInTheDocument());
}

async function openEdit(name: string) {
  fireEvent.click(screen.getByRole('button', { name: `编辑数据源 ${name}` }));
  expect(await screen.findByText('编辑数据源')).toBeInTheDocument();
}

const putPayload = (i = 0) => vi.mocked(client.put).mock.calls[i][1] as any;

beforeEach(() => { vi.clearAllMocks(); });
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe('数据源取数并发闸门录入', () => {
  it('新建 MySQL 网关数据源时提交完整 URL 和独立的令牌字段', async () => {
    await renderTab();
    fireEvent.click(screen.getByRole('button', { name: '添加数据源' }));
    fireEvent.keyDown(screen.getByLabelText('连接方式'), { key: 'ArrowDown' });
    fireEvent.click(await screen.findByRole('option', { name: 'HTTP/HTTPS 查询网关' }));
    const url = 'http://127.0.0.1:8899/partner/custom?region=us';
    fireEvent.change(screen.getByPlaceholderText('如：生产环境 MySQL'), { target: { value: 'Sales' } });
    fireEvent.change(screen.getByPlaceholderText('数据库名'), { target: { value: 'sales' } });
    fireEvent.change(screen.getByLabelText('完整请求地址'), { target: { value: url } });
    fireEvent.change(screen.getByLabelText('网关中的数据源名'), { target: { value: 'reporting' } });
    fireEvent.change(screen.getByLabelText('Bearer Token'), { target: { value: 'sample-token' } });
    fireEvent.click(screen.getByRole('button', { name: '创建' }));
    await waitFor(() => expect(client.post).toHaveBeenCalledTimes(1));
    const [path, payload] = vi.mocked(client.post).mock.calls[0] as [string, any];
    expect(path).toBe('/datasources');
    expect(payload.gateway_token).toBe('sample-token');
    expect(JSON.parse(payload.extra_config)).toEqual({
      connection_mode: 'remote_http', gateway_url: url, remote_datasource: 'reporting',
    });
    expect(payload).not.toHaveProperty('password');
  });
  it('远程 MySQL 编辑后保留网关和预算，省去直连凭据', async () => {
    const extra = { connection_mode: 'remote_http', gateway_url: 'http://localhost:8899/custom/query',
      remote_datasource: 'reporting', read_timeout_sec: 45, max_response_bytes: 1048576 };
    await renderTab([row({ extra_config: JSON.stringify(extra) })]);
    await openEdit('prd-cn');
    expect(screen.getByLabelText('完整请求地址')).toHaveValue(extra.gateway_url);
    expect(screen.getByLabelText('Bearer Token')).toHaveValue('');
    expect(screen.getByLabelText('Bearer Token')).toHaveAttribute('type', 'password');
    expect(screen.queryByPlaceholderText('localhost')).toBeNull();
    fireEvent.change(screen.getByLabelText('网关中的数据源名'), { target: { value: 'sales' } });
    vi.mocked(client.put).mockResolvedValue({ data: { success: true } } as any);
    fireEvent.click(screen.getByRole('button', { name: '更新' }));
    await waitFor(() => expect(client.put).toHaveBeenCalled());
    expect(JSON.parse(putPayload().extra_config)).toEqual({ ...extra, remote_datasource: 'sales' });
    expect(putPayload()).not.toHaveProperty('password');
    expect(putPayload()).not.toHaveProperty('gateway_token');
    expect(putPayload()).not.toHaveProperty('host');
  });
  it('旧网关记录可原地补全地址和令牌', async () => {
    const extra = { connection_mode: 'remote_http', gateway_ref: 'us', remote_datasource: 'reporting' };
    await renderTab([row({ extra_config: extra })]);
    await openEdit('prd-cn');
    expect(screen.getByLabelText('完整请求地址')).toHaveValue('');
    const url = 'https://gateway.example.com/custom/path/?region=us';
    fireEvent.change(screen.getByLabelText('完整请求地址'), { target: { value: url } });
    fireEvent.click(screen.getByRole('button', { name: '更新' }));
    expect(client.put).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText('Bearer Token'), { target: { value: 'new-secret' } });
    fireEvent.click(screen.getByRole('button', { name: '更新' }));
    await waitFor(() => expect(client.put).toHaveBeenCalledTimes(1));
    expect(vi.mocked(client.put).mock.calls[0][0]).toBe('/datasources/1');
    expect(putPayload().gateway_token).toBe('new-secret');
    expect(JSON.parse(putPayload().extra_config)).toEqual({
      connection_mode: 'remote_http', gateway_url: url, remote_datasource: 'reporting',
    });
  });
  it('SQL 型：两个旋钮都在，且已配的值回填', async () => {
    await renderTab([row({
      extra_config: { connect_timeout_sec: 5, max_concurrency: 12, queue_wait_sec: 30 },
    })]);
    await openEdit('prd-cn');
    expect(screen.getByText('最大并发查询数')).toBeInTheDocument();
    expect(screen.getByText('排队等待上限（秒）')).toBeInTheDocument();
    expect(screen.getByPlaceholderText('默认 8，按源体量收紧或放宽')).toHaveValue(12);
    expect(screen.getByPlaceholderText('默认 10 秒；填 0 = 不排队直接拒')).toHaveValue(30);
  });

  it('SQL 型：改并发上限写进 extra_config，原有超时键不被抹掉', async () => {
    await renderTab();
    await openEdit('prd-cn');
    vi.mocked(client.put).mockResolvedValue({ data: { success: true } } as any);
    fireEvent.change(screen.getByPlaceholderText('默认 8，按源体量收紧或放宽'), { target: { value: '4' } });
    fireEvent.click(screen.getByRole('button', { name: '更新' }));
    await waitFor(() => expect(client.put).toHaveBeenCalled());
    const extra = JSON.parse(putPayload().extra_config);
    expect(extra).toEqual({ connect_timeout_sec: 5, read_timeout_sec: 120, max_concurrency: 4 });
  });

  it('排队上限填 0 必须真传 0（0 = 不排队直接拒，不是“没填”）', async () => {
    await renderTab();
    await openEdit('prd-cn');
    vi.mocked(client.put).mockResolvedValue({ data: { success: true } } as any);
    fireEvent.change(screen.getByPlaceholderText('默认 10 秒；填 0 = 不排队直接拒'), { target: { value: '0' } });
    fireEvent.click(screen.getByRole('button', { name: '更新' }));
    await waitFor(() => expect(client.put).toHaveBeenCalled());
    expect(JSON.parse(putPayload().extra_config).queue_wait_sec).toBe(0);
  });

  it('两项都留空 = 不写这些键（回到代码缺省，行为零变化）', async () => {
    await renderTab();
    await openEdit('prd-cn');
    vi.mocked(client.put).mockResolvedValue({ data: { success: true } } as any);
    fireEvent.click(screen.getByRole('button', { name: '更新' }));
    await waitFor(() => expect(client.put).toHaveBeenCalled());
    expect(JSON.parse(putPayload().extra_config)).not.toHaveProperty('max_concurrency');
  });

  it('ES 型同样能配并发上限，并与连接池数量并存（池管复用、上限管限流）', async () => {
    await renderTab([row({
      id: 2, name: 'cloud-platform-es', db_type: 'es', port: 9200, database_name: '',
      extra_config: { allowed_aliases: ['t_logs'], pool_size: 20, max_concurrency: 6 },
    })]);
    await openEdit('cloud-platform-es');
    expect(screen.getByText('连接池数量')).toBeInTheDocument();
    expect(screen.getByPlaceholderText('默认 8，按源体量收紧或放宽')).toHaveValue(6);
    expect(screen.getByText(/池只管复用不管限流/)).toBeInTheDocument();

    vi.mocked(client.put).mockResolvedValue({ data: { success: true } } as any);
    fireEvent.change(screen.getByPlaceholderText('默认 8，按源体量收紧或放宽'), { target: { value: '2' } });
    fireEvent.click(screen.getByRole('button', { name: '更新' }));
    await waitFor(() => expect(client.put).toHaveBeenCalled());
    const extra = JSON.parse(putPayload().extra_config);
    expect(extra.max_concurrency).toBe(2);
    expect(extra.pool_size).toBe(20);
    expect(extra.allowed_aliases).toEqual(['t_logs']);
  });
});

// 用户拍板 2026-11-28：列表卡片不呈现连接细节（host:port / 库名），要看去编辑表单。
// 卡片靠名称 + 类型 + 站点就能区分，多两行地址只会把真正要看的字段挤下去。
describe('卡片不列连接细节', () => {
  it('卡片只剩名称/类型/站点行，不出现 host、端口与库名', async () => {
    await renderTab([row({ site_code: 'cn' })]);
    const card = screen.getByText('prd-cn').closest('div.border')!;
    expect(card.textContent).not.toContain('10.0.0.1');
    expect(card.textContent).not.toContain('3306');
    expect(card.textContent).not.toContain('adh');
    // 站点行仍保留（本用例 sites 清单为空 → 显式标注未站点化，不回退成裸 code）
    expect(card.textContent).toContain('未站点化');
  });

  it('编辑表单仍能看到并修改 host / 端口 / 库名（信息没丢，只是换了地方）', async () => {
    // 账号与库名故意不同值：getByDisplayValue 同值会命中多个输入框
    await renderTab([row({ username: 'svc_reader', database_name: 'adh' })]);
    await openEdit('prd-cn');
    expect(screen.getByDisplayValue('10.0.0.1')).toBeInTheDocument();
    expect(screen.getByDisplayValue('3306')).toBeInTheDocument();
    expect(screen.getByDisplayValue('adh')).toBeInTheDocument();
  });
});

// 用户报障 2026-12-01：「新增的站点这里无法选择」。根因是站点候选只在挂载时取一次，
// 而站点清单就在同页「站点管理」页签里维护——新增后归属选择框拿着过期清单，新站点永远缺席。
// 这里锁两条刷新路径：打开编辑弹窗即重取、切回数据源页签即重取。
describe('站点候选不过期（新增站点能被选到）', () => {
  const cn = { site_code: 'cn', display_name: '中国站点', is_aggregate: 0, sort_order: 10, is_active: 1 };
  const us = { site_code: 'us', display_name: '美国站点', is_aggregate: 0, sort_order: 20, is_active: 1 };

  /** 挂载数据源页签；返回改站点清单的口子（模拟同页另一页签新增站点） */
  async function renderWithSites(initial: any[], ds: any = row()) {
    let payload = { items: initial };
    vi.mocked(client.get).mockImplementation(async (url: any) => {
      if (url === '/datasources') return { data: [ds] };
      if (url === '/datasources/sites') return { data: payload };
      return { data: [] };
    });
    render(<DatasourceTab />);
    await waitFor(() => expect(screen.getByText('prd-cn')).toBeInTheDocument());
    return {
      setSites: (items: any[]) => { payload = { items }; },
    };
  }

  it('挂载后新增的站点：打开编辑弹窗即重取候选，能选到新站点', async () => {
    const harness = await renderWithSites([cn]);
    harness.setSites([cn, us]);
    await openEdit('prd-cn');
    // 归属站点选择框（当前值 = 未站点化，数据库类型框显示 MySQL，不会混）
    const trigger = screen.getByText('未站点化（平台库/单站部署）').closest('button')!;
    await userEvent.click(trigger);
    expect(await screen.findByRole('option', { name: '美国站点' })).toBeInTheDocument();
  });

  it('切到「站点管理」再切回：卡片站点名立即更新，不停在「未站点化」', async () => {
    // 数据源归属 us、但清单里还没有 us → 卡片先显式标「未站点化」（不回退成裸 code）
    const harness = await renderWithSites([cn], row({ site_code: 'us' }));
    expect(screen.getByText('prd-cn').closest('div.border')!.textContent).toContain('未站点化');

    harness.setSites([cn, us]);
    // Radix Tabs 在 mousedown 激活页签（fireEvent.click 不派发 mousedown，切不过去）
    await userEvent.click(screen.getByRole('tab', { name: /站点管理/ }));
    await userEvent.click(screen.getByRole('tab', { name: /数据源/ }));

    await waitFor(() => {
      expect(screen.getByText('prd-cn').closest('div.border')!.textContent).toContain('美国站点');
    });
  });
});
