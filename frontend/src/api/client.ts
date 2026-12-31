import axios from 'axios';
import { localeHeaders } from '@/i18n';

const client = axios.create({ baseURL: '/api' });

// ── 错误详情归一化 ──────────────────────────────────────────────
// FastAPI 422 的 detail 是对象数组({type,loc,msg,input,ctx}[]), 全站 100+ 处
// `err.response.data.detail` 直传渲染会整页崩("Objects are not valid as a React child")。
// 在拦截器里把 detail 压成可读字符串, 所有调用点一次性变安全(含裸 axios 如 graphStore)。
function normalizeErrorDetail(data: any): any {
  if (!data || !Array.isArray(data.detail)) return data;
  data.detail = data.detail
    .map((d: any) => {
      if (typeof d === 'string') return d;
      if (d && typeof d === 'object') {
        const loc = Array.isArray(d.loc) ? d.loc.filter((x: any) => x !== 'body').join('.') : '';
        return [loc, d.msg].filter(Boolean).join(': ') || JSON.stringify(d);
      }
      return String(d);
    })
    .join('; ');
  return data;
}

axios.interceptors.response.use(
  (res) => res,
  (err) => { normalizeErrorDetail(err.response?.data); return Promise.reject(err); },
);
client.interceptors.response.use(
  (res) => res,
  (err) => { normalizeErrorDetail(err.response?.data); return Promise.reject(err); },
);

// ── Token refresh state ──────────────────────────────────────────
let isRefreshing = false;
let refreshSubscribers: ((token: string) => void)[] = [];

function subscribeTokenRefresh(cb: (token: string) => void) {
  refreshSubscribers.push(cb);
}

function onTokenRefreshed(newToken: string) {
  refreshSubscribers.forEach(cb => cb(newToken));
  refreshSubscribers = [];
}

async function doRefreshToken(): Promise<string | null> {
  const refreshToken = localStorage.getItem('refresh_token');
  if (!refreshToken) return null;

  try {
    // 后端 /api/auth/refresh 期望 JSON body: { refresh_token: string }
    const { data } = await client.post('/auth/refresh', { refresh_token: refreshToken });
    const newToken = data.access_token;
    const newRefresh = data.refresh_token;
    localStorage.setItem('token', newToken);
    if (newRefresh) localStorage.setItem('refresh_token', newRefresh);
    return newToken;
  } catch (err) {
    console.warn('[auth] Token refresh failed:', err);
    return null;
  }
}

// 401 且刷新失败时回登录页——但若此刻已在 /login，绝不能再 location.href='/login'：
// 那会触发整页重载，登录页重新挂载又发出同一个 401 请求（fetchBrand / 陈旧 token 的
// refreshUser），刷新仍失败再跳 /login —— 形成无限重载循环（历史缺陷）。
// 已在登录页时只清凭据、把错误原样抛回（调用方自行提示），不重载。
function toLoginIfNotAlready(): void {
  localStorage.removeItem('token');
  localStorage.removeItem('refresh_token');
  if (window.location.pathname !== '/login') {
    window.location.href = '/login';
  }
}

// ── Auth session override（看板独立嵌入 /embed 等无登录态页面）───────────────
// 缺省为 null：站内完全沿用 localStorage token + 刷新 + 跳 /login 的既有口径，零变化。
export interface AuthSessionOverride {
  getToken: () => string | null;
  refresh: () => Promise<string | null>;
  onAuthFailure: (reason?: string) => void;
  rewriteUrl?: (url: string) => string;
}

let authSessionOverride: AuthSessionOverride | null = null;
let overrideRefreshPromise: Promise<string | null> | null = null;

export function setAuthSession(session: AuthSessionOverride | null): void {
  authSessionOverride = session;
  overrideRefreshPromise = null;
}

// ── Request interceptor: attach token ────────────────────────────
client.interceptors.request.use((config) => {
  if (authSessionOverride?.rewriteUrl && typeof config.url === 'string') {
    config.url = authSessionOverride.rewriteUrl(config.url);
  }
  const token = authSessionOverride ? authSessionOverride.getToken() : localStorage.getItem('token');
  if (token) config.headers.Authorization = `Bearer ${token}`;
  else if (authSessionOverride) delete (config.headers as any).Authorization;
  // 界面语言随每个请求下发：后端据此定 LLM 回复语言与文档 <html lang>
  // （口径：提问语言优先 → 界面语言兜底，见 backend/common/i18n）。
  Object.entries(localeHeaders()).forEach(([k, v]) => { config.headers[k] = v; });
  return config;
});

// ── Response interceptor: auto-refresh on 401 ───────────────────
client.interceptors.response.use(
  (res) => res,
  async (err) => {
    const originalRequest = err.config;

    if (err.response?.headers?.['x-datahub-error-source'] === 'mysql-partner') {
      const data = err.response.data;
      if (data?.message) data.detail = `${data.message} [${data.request_id}]`;
      return Promise.reject(err);
    }
    // 覆写会话（嵌入模式）：用局部单飞 Promise 刷新并重试；失败只回调 onAuthFailure，
    // 绝不触碰 localStorage 登录态或跳 /login（跨源 iframe 跳登录会把宿主页面带跑）。
    if (err.response?.status === 401 && authSessionOverride && originalRequest) {
      const session = authSessionOverride;
      const reason = err.response?.data?.code || err.response?.data?.detail || 'unauthorized';
      if (!originalRequest._retry && !String(originalRequest.url || '').includes('/auth/refresh')) {
        originalRequest._retry = true;
        if (!overrideRefreshPromise) {
          overrideRefreshPromise = Promise.resolve()
            .then(() => session.refresh())
            .catch(() => null)
            .finally(() => { overrideRefreshPromise = null; });
        }
        const newToken = await overrideRefreshPromise;
        if (newToken && authSessionOverride === session) {
          originalRequest.headers = originalRequest.headers || {};
          originalRequest.headers.Authorization = `Bearer ${newToken}`;
          return client(originalRequest);
        }
      }
      if (authSessionOverride === session) session.onAuthFailure(String(reason));
      return Promise.reject(err);
    }

    if (err.response?.status === 401 && !originalRequest._retry) {
      originalRequest._retry = true;

      // 刷新请求本身 401 时不再重试，直接跳登录
      if (originalRequest.url?.includes('/auth/refresh')) {
        toLoginIfNotAlready();
        return Promise.reject(err);
      }

      if (isRefreshing) {
        // Wait for the ongoing refresh
        return new Promise((resolve) => {
          subscribeTokenRefresh((newToken: string) => {
            originalRequest.headers.Authorization = `Bearer ${newToken}`;
            resolve(client(originalRequest));
          });
        });
      }

      isRefreshing = true;
      const newToken = await doRefreshToken();
      isRefreshing = false;

      if (newToken) {
        onTokenRefreshed(newToken);
        originalRequest.headers.Authorization = `Bearer ${newToken}`;
        return client(originalRequest);
      }

      // Refresh failed — redirect to login
      toLoginIfNotAlready();
    }

    return Promise.reject(err);
  }
);

// ── 并发同参 GET 合并（in-flight coalescing）───────────────────────────────
// StrictMode 开发期双挂载（以及多组件同时拉同一清单）会让同一个只读请求在网络上跑
// 两次；本项目元数据库在远端（单请求数百 ms～秒级），重复请求不只是浪费，还会互相
// 争抢连接池，把页面拖慢。这里只合并“同时在飞”的完全相同 GET（结果不落缓存、请求
// 结束即释放），因此“改完再拉一次”、轮询刷新等顺序语义不受影响。
const rawGet: (url: string, config?: any) => Promise<any> = client.get.bind(client);
const inflightGets = new Map<string, Promise<any>>();

client.get = ((url: string, config?: any) => {
  // 带 AbortSignal / 二进制流的请求不得共享（取消与进度属于单个调用方）
  if (!url || config?.signal || config?.responseType) return rawGet(url, config);
  let key: string;
  try {
    key = `${url}?${JSON.stringify(config?.params ?? {})}`;
  } catch {
    return rawGet(url, config);
  }
  const pending = inflightGets.get(key);
  if (pending) return pending;
  const p = rawGet(url, config).finally(() => inflightGets.delete(key));
  inflightGets.set(key, p);
  return p;
}) as typeof client.get;

export default client;
