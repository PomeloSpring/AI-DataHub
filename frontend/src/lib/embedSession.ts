import { parseParamsQuery } from './paramQuery';
import type { ThemeId } from '@/stores/themeStore';

/** 嵌入页纯函数工具：URL hash token 解析与抹除、API URL 重写、postMessage 来源校验。 */

export const EMBED_MSG_SOURCE = 'ai-datahub-embed';

const TOKEN_HASH_KEYS = ['token', 'access_token', 'embed_token', 'rt', 'refresh_token'];

const THEME_IDS: readonly ThemeId[] = [
  'dark', 'light', 'tech', 'finance', 'bento', 'glass', 'ainative', 'medical', 'datafoundry', 'executive',
];

export function isEmbedThemeId(v: unknown): v is ThemeId {
  return typeof v === 'string' && (THEME_IDS as readonly string[]).includes(v);
}

export interface EmbedHashTokens {
  token: string;
  refreshToken: string;
}

export function parseEmbedHash(hash: string): EmbedHashTokens {
  const raw = hash.startsWith('#') ? hash.slice(1) : hash;
  const usp = new URLSearchParams(raw);
  return {
    token: usp.get('token') || usp.get('access_token') || usp.get('embed_token') || '',
    refreshToken: usp.get('rt') || usp.get('refresh_token') || '',
  };
}

/**
 * 从地址栏与浏览历史里抹掉 #token / #rt（保留 ?params= 与其它非敏感 hash 参数）。
 * 必须在任何异步等待前同步调用，防止 token 经 Referer 或后退历史外泄。
 */
export function scrubEmbedHashFromUrl(win: Window): void {
  const hash = win.location.hash || '';
  if (!hash || hash.length <= 1) return;
  const usp = new URLSearchParams(hash.slice(1));
  const hasToken = TOKEN_HASH_KEYS.some(k => usp.has(k));
  if (!hasToken) return;
  for (const k of TOKEN_HASH_KEYS) usp.delete(k);
  const rest = usp.toString();
  const nextUrl = `${win.location.pathname}${win.location.search}${rest ? `#${rest}` : ''}`;
  win.history.replaceState(win.history.state, '', nextUrl);
}

/** '/embed/view/123' → 123；非嵌入看板路径 → null */
export function dashboardIdFromPath(pathname: string): number | null {
  const m = /^\/embed\/view\/(\d+)(?:\/|$)/.exec(pathname || '');
  if (!m) return null;
  const id = Number(m[1]);
  return Number.isSafeInteger(id) && id > 0 ? id : null;
}

/**
 * 把 dashboardStore 内部的图表刷新地址改写到嵌入运行时白名单端点。
 * axios 的 baseURL 为 '/api'，故这里返回 '/embed/...' 形式；非刷新地址原样返回。
 */
export function rewriteEmbedApiUrl(url: string): string {
  if (!url) return url;
  const m = /^\/(?:api\/)?dashboard\/(\d+)\/charts\/(\d+)\/refresh(\?.*)?$/.exec(url);
  if (!m) return url;
  return `/embed/dashboards/${m[1]}/charts/${m[2]}/refresh${m[3] || ''}`;
}

export type EmbedLocale = 'zh-CN' | 'en-US';

/** 嵌入 locale 归一（支持 zh-CN/en-US/en/zh 与下划线写法），非法值返回 undefined 不猜测 */
export function normalizeEmbedLocale(v: unknown): EmbedLocale | undefined {
  if (typeof v !== 'string') return undefined;
  const s = v.trim().replace(/_/g, '-').toLowerCase();
  if (s === 'zh' || s.startsWith('zh-')) return 'zh-CN';
  if (s === 'en' || s.startsWith('en-')) return 'en-US';
  return undefined;
}

export interface EmbedQueryConfig {
  headerVisible: boolean;
  initialParams: Record<string, any>;
  refreshIntervalSec: number | null;
  theme?: ThemeId;
  locale?: EmbedLocale;
}

export function readEmbedQueryConfig(search: string): EmbedQueryConfig {
  const usp = new URLSearchParams(search.startsWith('?') ? search.slice(1) : search);
  const rawInterval = Number(usp.get('refresh_interval') || usp.get('refreshInterval') || '');
  const themeRaw = usp.get('theme');
  return {
    headerVisible: usp.get('header') !== '0',
    initialParams: parseParamsQuery(search),
    refreshIntervalSec: Number.isFinite(rawInterval) && rawInterval >= 30 ? Math.floor(rawInterval) : null,
    theme: isEmbedThemeId(themeRaw) ? themeRaw : undefined,
    locale: normalizeEmbedLocale(usp.get('locale')),
  };
}

/** 从 JWT payload 读 exp（毫秒），解析失败返回 0（仅用于临期预判，鉴权仍由服务端验签） */
export function tokenExpiryMs(token: string): number {
  try {
    const part = (token || '').split('.')[1];
    if (!part) return 0;
    const b64 = part.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (part.length % 4)) % 4);
    const payload = JSON.parse(atob(b64));
    return typeof payload?.exp === 'number' && payload.exp > 0 ? payload.exp * 1000 : 0;
  } catch {
    return 0;
  }
}

/**
 * 无 refresh token 的后端签名 grant 令牌：临期（默认剩余 ≤90 秒且尚未过期）是否应通知宿主换新令牌。
 * 有 refresh token 的会话走内部 /auth/refresh 自动续期，不发该通知。
 */
export function shouldNotifyEmbedExpiring(
  expiresAtMs: number,
  hasRefreshToken: boolean,
  nowMs: number,
  leadMs = 90_000,
): boolean {
  if (hasRefreshToken || !Number.isFinite(expiresAtMs) || expiresAtMs <= 0) return false;
  const remain = expiresAtMs - nowMs;
  return remain > 0 && remain <= leadMs;
}

/** iframe 场景从 document.referrer 推导宿主 origin；非 iframe 或 referrer 不可用时返回 null */
export function resolveExpectedHostOrigin(referrer: string, isFramed: boolean): string | null {
  if (!isFramed || !referrer) return null;
  try {
    const u = new URL(referrer);
    if (u.protocol !== 'http:' && u.protocol !== 'https:') return null;
    return u.origin;
  } catch {
    return null;
  }
}

export function hostTargetOrigin(expectedOrigin: string | null, selfOrigin: string): string {
  return expectedOrigin || selfOrigin;
}

/**
 * 入站宿主消息校验：
 * - 忽略本页自身 postMessage 回声（带 source === 'ai-datahub-embed'）；
 * - iframe 中必须来自 window.parent，且 origin 匹配 expectedOrigin（无 referrer 时回退同源）；
 * - 非 iframe 允许同源或已识别的宿主 origin。
 */
export function isAllowedHostMessage(
  eventLike: { origin: string; source: unknown; data: unknown },
  ctx: { isFramed: boolean; expectedOrigin: string | null; selfOrigin: string; parentRef: unknown },
): boolean {
  const data = eventLike.data as any;
  if (data && typeof data === 'object' && data.source === EMBED_MSG_SOURCE) return false;
  if (ctx.isFramed) {
    if (ctx.parentRef == null || eventLike.source !== ctx.parentRef) return false;
    return ctx.expectedOrigin ? eventLike.origin === ctx.expectedOrigin : eventLike.origin === ctx.selfOrigin;
  }
  if (eventLike.origin === ctx.selfOrigin) return true;
  return !!(ctx.expectedOrigin && eventLike.origin === ctx.expectedOrigin);
}
