/**
 * setAuthSession（嵌入无登录态会话覆写层）契约测试：
 * - 覆写时注入内存 token 并按 rewriteUrl 改写请求地址，不碰 localStorage；
 * - 并发 401 单飞刷新后重试；
 * - 刷新失败只回调 onAuthFailure 且不跳 /login、不清 localStorage；
 * - setAuthSession(null) 后完全恢复站内 localStorage + 跳登录行为。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import client, { setAuthSession } from '../client';
import { rewriteEmbedApiUrl } from '@/lib/embedSession';

function make401(config: any, code = 'token_expired') {
  const err: any = new Error('Request failed with status code 401');
  err.config = config;
  err.response = { status: 401, data: { code, detail: '嵌入令牌已过期' }, headers: {}, config };
  return Promise.reject(err);
}

describe('setAuthSession 覆写层', () => {
  const realAdapter = client.defaults.adapter;
  const realLocation = window.location;
  let assignedHref = '';

  beforeEach(() => {
    localStorage.clear();
    assignedHref = '';
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: {
        ...realLocation,
        pathname: '/embed/view/12',
        origin: 'http://localhost',
        get href() { return assignedHref || 'http://localhost/embed/view/12'; },
        set href(v: string) { assignedHref = v; },
      },
    });
  });

  afterEach(() => {
    setAuthSession(null);
    client.defaults.adapter = realAdapter;
    Object.defineProperty(window, 'location', { configurable: true, value: realLocation });
    vi.restoreAllMocks();
  });

  it('注入内存 token + 改写刷新地址，不发送 localStorage 站内 token；取消覆写后恢复', async () => {
    localStorage.setItem('token', 'site-token');
    const seen: Array<{ url?: string; auth?: string }> = [];
    client.defaults.adapter = async (config: any) => {
      seen.push({ url: config.url, auth: config.headers?.Authorization });
      return { data: { ok: true }, status: 200, statusText: 'OK', headers: {}, config };
    };
    setAuthSession({
      getToken: () => 'embed-at-1',
      refresh: async () => null,
      onAuthFailure: vi.fn(),
      rewriteUrl: rewriteEmbedApiUrl,
    });
    await client.post('/dashboard/12/charts/34/refresh', {});
    expect(seen[0]).toEqual({ url: '/embed/dashboards/12/charts/34/refresh', auth: 'Bearer embed-at-1' });
    expect(localStorage.getItem('token')).toBe('site-token');

    setAuthSession(null);
    await client.get('/dashboard/12');
    expect(seen[1]).toEqual({ url: '/dashboard/12', auth: 'Bearer site-token' });
  });

  it('并发 401 共享一次单飞刷新，两个请求都用新 token 重试成功', async () => {
    let currentToken = 'old-at';
    const refresh = vi.fn(async () => {
      await new Promise(r => setTimeout(r, 10));
      currentToken = 'new-at';
      return currentToken;
    });
    const onAuthFailure = vi.fn();
    setAuthSession({
      getToken: () => currentToken,
      refresh,
      onAuthFailure,
      rewriteUrl: rewriteEmbedApiUrl,
    });
    const calls: string[] = [];
    client.defaults.adapter = (config: any) => {
      calls.push(`${config.url}|${config.headers?.Authorization}`);
      if (config.headers?.Authorization === 'Bearer new-at') {
        return Promise.resolve({ data: { ok: true }, status: 200, statusText: 'OK', headers: {}, config });
      }
      return make401(config);
    };

    const [r1, r2] = await Promise.all([
      client.post('/dashboard/12/charts/1/refresh', {}),
      client.post('/dashboard/12/charts/2/refresh', {}),
    ]);
    expect(r1.data.ok).toBe(true);
    expect(r2.data.ok).toBe(true);
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(onAuthFailure).not.toHaveBeenCalled();
    expect(calls.filter(c => c.includes('Bearer new-at'))).toHaveLength(2);
    expect(calls.some(c => c.startsWith('/embed/dashboards/12/charts/1/refresh|'))).toBe(true);
  });

  it('刷新失败只回调 onAuthFailure（带后端 code），不跳 /login、不清站内 token', async () => {
    localStorage.setItem('token', 'site-token');
    const onAuthFailure = vi.fn();
    const refresh = vi.fn(async () => null);
    setAuthSession({ getToken: () => 'expired-at', refresh, onAuthFailure });

    client.defaults.adapter = (config: any) => make401(config, 'app_disabled');
    await expect(client.get('/embed/dashboards/12')).rejects.toBeTruthy();
    expect(refresh).toHaveBeenCalledTimes(1);
    expect(onAuthFailure).toHaveBeenCalledTimes(1);
    expect(onAuthFailure.mock.calls[0][0]).toBe('app_disabled');
    expect(assignedHref).toBe('');
    expect(localStorage.getItem('token')).toBe('site-token');
  });
});
