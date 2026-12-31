import { describe, expect, it } from 'vitest';
import {
  EMBED_MSG_SOURCE, dashboardIdFromPath, hostTargetOrigin, isAllowedHostMessage,
  parseEmbedHash, readEmbedQueryConfig, rewriteEmbedApiUrl, scrubEmbedHashFromUrl, tokenExpiryMs,
} from '../embedSession';

describe('embedSession 纯函数安全契约', () => {
  it('解析 hash 中 token/rt 及别名', () => {
    expect(parseEmbedHash('#token=abc&rt=def')).toEqual({ token: 'abc', refreshToken: 'def' });
    expect(parseEmbedHash('access_token=a2&refresh_token=r2')).toEqual({ token: 'a2', refreshToken: 'r2' });
    expect(parseEmbedHash('')).toEqual({ token: '', refreshToken: '' });
  });

  it('scrubEmbedHashFromUrl 立即抹掉 token/rt 并保留 search 与非敏感 hash', () => {
    window.history.replaceState({}, '', '/embed/view/9?header=0#token=secret&rt=secret2&keep=1');
    scrubEmbedHashFromUrl(window);
    expect(window.location.search).toBe('?header=0');
    expect(window.location.hash).toBe('#keep=1');
    expect(window.location.href).not.toContain('secret');

    window.history.replaceState({}, '', '/embed/view/9#section-a');
    scrubEmbedHashFromUrl(window);
    expect(window.location.hash).toBe('#section-a');
  });

  it('dashboardIdFromPath 只认正整数看板路径', () => {
    expect(dashboardIdFromPath('/embed/view/123')).toBe(123);
    expect(dashboardIdFromPath('/embed/view/123/')).toBe(123);
    expect(dashboardIdFromPath('/embed/view/0')).toBeNull();
    expect(dashboardIdFromPath('/embed/view/abc')).toBeNull();
    expect(dashboardIdFromPath('/dashboard/123')).toBeNull();
  });

  it('rewriteEmbedApiUrl 只改写图表刷新地址且幂等', () => {
    expect(rewriteEmbedApiUrl('/dashboard/12/charts/34/refresh')).toBe('/embed/dashboards/12/charts/34/refresh');
    expect(rewriteEmbedApiUrl('/api/dashboard/12/charts/34/refresh')).toBe('/embed/dashboards/12/charts/34/refresh');
    expect(rewriteEmbedApiUrl('/embed/dashboards/12/charts/34/refresh')).toBe('/embed/dashboards/12/charts/34/refresh');
    expect(rewriteEmbedApiUrl('/dashboard/12')).toBe('/dashboard/12');
  });

  it('readEmbedQueryConfig：header=0 隐藏页头，refresh_interval 小于 30 秒不生效', () => {
    const q = readEmbedQueryConfig('?header=0&refresh_interval=10&theme=tech');
    expect(q.headerVisible).toBe(false);
    expect(q.refreshIntervalSec).toBeNull();
    expect(q.theme).toBe('tech');
    expect(readEmbedQueryConfig('?refresh_interval=60').refreshIntervalSec).toBe(60);
    expect(readEmbedQueryConfig('?theme=evil').theme).toBeUndefined();
    expect(readEmbedQueryConfig('?theme=executive').theme).toBe('executive');
  });

  it('readEmbedQueryConfig：locale 支持 en-US/zh-CN/en/zh，非法值回 undefined（不写 localStorage）', () => {
    expect(readEmbedQueryConfig('?locale=en-US').locale).toBe('en-US');
    expect(readEmbedQueryConfig('?locale=en').locale).toBe('en-US');
    expect(readEmbedQueryConfig('?locale=zh_CN').locale).toBe('zh-CN');
    expect(readEmbedQueryConfig('?locale=fr-FR').locale).toBeUndefined();
    expect(readEmbedQueryConfig('').locale).toBeUndefined();
  });

  it('tokenExpiryMs 解析 JWT exp（毫秒），非法串回 0', () => {
    const payload = btoa(JSON.stringify({ exp: 1_800_000_000 })).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
    expect(tokenExpiryMs(`h.${payload}.s`)).toBe(1_800_000_000_000);
    expect(tokenExpiryMs('not-a-jwt')).toBe(0);
  });

  it('isAllowedHostMessage：忽略自身回声；iframe 严格校验 source 与 origin；出站不用 *', () => {
    const parentRef = { fake: 'parent' };
    const base = { isFramed: true, expectedOrigin: 'https://host.example', selfOrigin: 'https://embed.example', parentRef };
    const ev = (origin: string, source: unknown, data: any) => ({ origin, source, data });

    expect(isAllowedHostMessage(ev('https://host.example', parentRef, { source: EMBED_MSG_SOURCE, type: 'refresh' }), base)).toBe(false);
    expect(isAllowedHostMessage(ev('https://host.example', {}, { type: 'setParams', values: { a: 1 } }), base)).toBe(false);
    expect(isAllowedHostMessage(ev('https://evil.example', parentRef, { type: 'setParams', values: { a: 1 } }), base)).toBe(false);
    expect(isAllowedHostMessage(ev('https://host.example', parentRef, { type: 'setParams', values: { a: 1 } }), base)).toBe(true);

    // referrer 缺失时回退同源，但仍要求 source === parent
    const noRef = { ...base, expectedOrigin: null };
    expect(isAllowedHostMessage(ev('https://embed.example', parentRef, { type: 'refresh' }), noRef)).toBe(true);
    expect(isAllowedHostMessage(ev('https://other.example', parentRef, { type: 'refresh' }), noRef)).toBe(false);

    // 非 iframe 不允许未知跨源 origin
    const nonFramed = { ...base, isFramed: false };
    expect(isAllowedHostMessage(ev('https://evil.example', parentRef, { type: 'refresh' }), nonFramed)).toBe(false);
    expect(isAllowedHostMessage(ev('https://embed.example', {}, { type: 'refresh' }), nonFramed)).toBe(true);

    expect(hostTargetOrigin(null, 'https://embed.example')).toBe('https://embed.example');
    expect(hostTargetOrigin('https://host.example', 'https://embed.example')).toBe('https://host.example');
  });
});
