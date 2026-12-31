import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AlertTriangle, Loader2, RefreshCw } from 'lucide-react';
import client, { setAuthSession } from '@/api/client';
import { useDashboardStore, type Dashboard } from '@/stores/dashboardStore';
import { ResponsiveDashboardCanvas } from '@/components/DashboardCanvas';
import { DashboardRuntimeParams } from '@/components/DashboardParams';
import { Button } from '@/components/ui/button';
import { useVisLibrary } from '@/hooks/useVisLibrary';
import { filterBarConfigOf, resolveDashboardDesign } from '@/lib/dashboardDesign';
import { parseParamsQuery, stringifyParamsQuery } from '@/lib/paramQuery';
import { applyTheme, setThemeOverride, useEffectiveTheme, type ThemeId } from '@/stores/themeStore';
import {
  EMBED_MSG_SOURCE, dashboardIdFromPath, hostTargetOrigin, isAllowedHostMessage,
  isEmbedThemeId, normalizeEmbedLocale, parseEmbedHash, readEmbedQueryConfig, resolveExpectedHostOrigin,
  rewriteEmbedApiUrl, scrubEmbedHashFromUrl, shouldNotifyEmbedExpiring, tokenExpiryMs,
} from '@/lib/embedSession';
import i18n from '@/i18n';

type Phase = 'loading' | 'waiting_token' | 'ready' | 'error';

interface EmbedError {
  code: string;
  detail: string;
}

type BoardWithMeta = Dashboard & { data_updated_at?: string | null; locked_params?: Record<string, any> };

const ERROR_INFO: Record<string, { title: string; hint: string }> = {
  missing_token: {
    title: '缺少嵌入访问令牌',
    hint: '请由宿主系统后端获取短期令牌后传入（postMessage setToken 或 URL #token=…）：后端签名模式调 /api/embed/auth/token，旧版裸 Key 模式调 /api/embed/auth/verify。不要把 App Key / App Secret 放到浏览器或 URL 中。',
  },
  app_disabled: {
    title: '嵌入应用已停用',
    hint: '该集成应用已被管理员停用，请联系管理员在「系统 → 集成配置 → 看板嵌入」中启用后再试。',
  },
  token_expired: {
    title: '嵌入令牌已过期',
    hint: '短期访问令牌已过期且刷新失败，请由宿主系统重新签发令牌并通过 setToken 消息传入。',
  },
  auth_expired: {
    title: '嵌入会话已失效',
    hint: '嵌入令牌刷新失败，请由宿主系统重新获取并传入新令牌。',
  },
  dashboard_not_allowed: {
    title: '无权访问该看板',
    hint: '该看板不在当前嵌入应用的授权范围内，或绑定角色对该看板不可见，请联系管理员调整授权看板或角色权限。',
  },
  forbidden: {
    title: '嵌入访问被拒绝',
    hint: '令牌无效、应用未绑定有效角色或角色已停用，或令牌类型不允许访问此资源，请联系管理员检查嵌入应用配置。',
  },
  rate_limited: {
    title: '请求过于频繁',
    hint: '已触发嵌入应用的限流上限，请稍后重试。',
  },
  no_dashboard: {
    title: '暂无可嵌入看板',
    hint: '当前嵌入应用未配置可访问的看板，请联系管理员在「看板嵌入」页勾选允许嵌入的看板。',
  },
  load_failed: {
    title: '看板加载失败',
    hint: '获取看板或数据时发生错误，请稍后重试；若持续失败请联系管理员查看服务端日志。',
  },
};

function applyEmbedTheme(t: ThemeId): void {
  // 只写内存 surfaceOverride（不 setTheme），避免同域下覆盖用户在主站持久化的主题偏好
  setThemeOverride(t);
  applyTheme(t);
}

// 嵌入切语言只改 i18n 内存语言（i18n.changeLanguage 不写 localStorage adh_locale），不污染主站持久化偏好
function applyEmbedLocale(loc: 'zh-CN' | 'en-US'): Promise<unknown> {
  return i18n.changeLanguage(loc);
}

function formatTime(v?: string | null): string {
  if (!v) return '';
  const d = new Date(v);
  if (Number.isNaN(d.getTime())) return String(v);
  return d.toLocaleString('zh-CN', { hour12: false });
}

function readError(err: any, fallbackCode = 'load_failed'): EmbedError {
  const data = err?.response?.data;
  const rawCode = err?.code && !err?.response ? String(err.code) : (data?.code || err?.code);
  const code = ERROR_INFO[rawCode]
    ? rawCode
    : err?.response?.status === 401 ? 'token_expired'
      : err?.response?.status === 403 ? 'forbidden'
        : err?.response?.status === 429 ? 'rate_limited'
          : fallbackCode;
  const info = ERROR_INFO[code] || ERROR_INFO.load_failed;
  let detail = '';
  if (typeof err?.detail === 'string') detail = err.detail;
  else if (typeof data?.detail === 'string') detail = data.detail;
  else if (!err?.response && err?.message) detail = String(err.message);
  return { code, detail: detail || info.hint };
}

export default function EmbedPage() {
  const queryConfig = useMemo(() => readEmbedQueryConfig(window.location.search), []);
  const [phase, setPhase] = useState<Phase>('loading');
  const phaseRef = useRef<Phase>('loading');
  const [error, setError] = useState<EmbedError | null>(null);
  const [board, setBoard] = useState<BoardWithMeta | null>(null);
  const library = useVisLibrary();
  const effectiveTheme = useEffectiveTheme();

  // 令牌只存内存 ref，绝不写 localStorage / sessionStorage
  const sessionRef = useRef({ accessToken: '', refreshToken: '', expiresAtMs: 0 });
  const refreshInFlightRef = useRef<Promise<string | null> | null>(null);
  const lastAuthCodeRef = useRef('');
  const boardIdRef = useRef<number | null>(null);
  const targetIdRef = useRef<number | null>(dashboardIdFromPath(window.location.pathname));
  const hostParamsRef = useRef<Record<string, any>>({});
  const expiringNotifiedForRef = useRef('');
  const expectedOriginRef = useRef<string | null>(null);
  const isFramedRef = useRef(false);
  const abortRef = useRef<AbortController | null>(null);
  const loadSeqRef = useRef(0);
  const mountedRef = useRef(true);
  const authNotifiedRef = useRef(false);
  const waitingTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const updatePhase = useCallback((p: Phase) => {
    phaseRef.current = p;
    if (mountedRef.current) setPhase(p);
  }, []);

  const postToHost = useCallback((type: string, payload: Record<string, unknown> = {}) => {
    try {
      const target = hostTargetOrigin(expectedOriginRef.current, window.location.origin);
      window.parent.postMessage({ source: EMBED_MSG_SOURCE, type, ...payload }, target);
    } catch {
      // 宿主窗口已关闭/跨源策略拒绝 postMessage 时不影响嵌入页自身渲染
    }
  }, []);

  const showError = useCallback((err: EmbedError) => {
    if (!mountedRef.current) return;
    updatePhase('error');
    setError(err);
    postToHost('error', { code: err.code, message: err.detail });
  }, [postToHost, updatePhase]);

  const handleAuthFailure = useCallback((reason?: string) => {
    const code = lastAuthCodeRef.current || (reason && ERROR_INFO[reason] ? reason : 'token_expired');
    if (authNotifiedRef.current && phaseRef.current === 'error') return;
    authNotifiedRef.current = true;
    if (!mountedRef.current) return;
    const info = ERROR_INFO[code] || ERROR_INFO.auth_expired;
    updatePhase('error');
    setError({ code, detail: info.hint });
    postToHost('auth_expired', { reason: code });
    postToHost('error', { code, message: info.title });
  }, [postToHost, updatePhase]);

  // 用原生 fetch 调刷新口：不经 axios 拦截器，杜绝 401 → refresh → 401 递归
  const refreshTokens = useCallback((): Promise<string | null> => {
    if (refreshInFlightRef.current) return refreshInFlightRef.current;
    const rt = sessionRef.current.refreshToken;
    if (!rt) {
      lastAuthCodeRef.current = 'token_expired';
      return Promise.resolve(null);
    }
    const p = fetch('/api/embed/auth/refresh', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ refresh_token: rt }),
    }).then(async (res) => {
      const data = await res.json().catch(() => ({} as any));
      if (!res.ok) {
        lastAuthCodeRef.current = data?.code || (res.status === 429 ? 'rate_limited' : 'token_expired');
        return null;
      }
      const at = data?.embed_access_token || data?.embed_token;
      if (typeof at !== 'string' || !at) {
        lastAuthCodeRef.current = 'token_expired';
        return null;
      }
      sessionRef.current = {
        accessToken: at,
        refreshToken: data.embed_refresh_token || rt,
        expiresAtMs: tokenExpiryMs(at) || (Date.now() + Number(data.expires_in || 900) * 1000),
      };
      lastAuthCodeRef.current = '';
      return at;
    }).catch(() => {
      lastAuthCodeRef.current = 'token_expired';
      return null;
    }).finally(() => {
      refreshInFlightRef.current = null;
    });
    refreshInFlightRef.current = p;
    return p;
  }, []);

  const applyValuesToParams = useCallback((values: Record<string, any>) => {
    if (!values || typeof values !== 'object' || Array.isArray(values)) return;
    const st = useDashboardStore.getState();
    const cur = st.dashboards.find(d => d.id === boardIdRef.current);
    const pageNames = new Set((cur?.page_params || st.pageParams || []).map(p => p.name));
    for (const [k, v] of Object.entries(values)) {
      if (pageNames.has(k)) st.setPageParamValue(k, v);
      else st.setParamValue(k, v);
    }
  }, []);

  const loadBoard = useCallback(async (explicitId?: number | null) => {
    const seq = ++loadSeqRef.current;
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    updatePhase('loading');
    setError(null);
    try {
      if (sessionRef.current.accessToken && sessionRef.current.refreshToken
          && sessionRef.current.expiresAtMs && sessionRef.current.expiresAtMs - Date.now() < 30_000) {
        await refreshTokens();
      }
      if (!sessionRef.current.accessToken) {
        throw { code: lastAuthCodeRef.current || 'token_expired', detail: ERROR_INFO.token_expired.hint };
      }
      let dashId = explicitId ?? targetIdRef.current ?? dashboardIdFromPath(window.location.pathname);
      if (!dashId) {
        const listRes = await client.get('/embed/dashboards', { signal: ctrl.signal });
        const items = Array.isArray(listRes.data?.items) ? listRes.data.items : [];
        dashId = items.length ? Number(items[0]?.id) : null;
        if (!dashId) throw { code: 'no_dashboard', detail: ERROR_INFO.no_dashboard.hint };
      }
      const { data } = await client.get(`/embed/dashboards/${dashId}`, { signal: ctrl.signal });
      if (ctrl.signal.aborted || seq !== loadSeqRef.current || !mountedRef.current) return;
      const payload = data as BoardWithMeta;
      useDashboardStore.getState().adoptDashboard(payload as Dashboard);

      // 显式按「声明默认值 + URL ?params= + 宿主待应用参数」覆盖参数（setCurrent 对同 id 会早退不重置）
      const pageParams = Array.isArray(payload.page_params) ? payload.page_params : [];
      const pageNames = new Set(pageParams.map(p => p.name));
      const paramValues: Record<string, any> = {};
      const pageParamValues: Record<string, any> = {};
      for (const p of payload.params || []) paramValues[p.name] = p.default ?? '';
      for (const p of pageParams) pageParamValues[p.name] = p.default ?? '';
      const overrides = { ...parseParamsQuery(window.location.search), ...hostParamsRef.current };
      for (const [k, v] of Object.entries(overrides)) {
        if (pageNames.has(k)) pageParamValues[k] = v;
        else paramValues[k] = v;
      }
      // 后端签名授权锁定的参数盖在 URL/host 参数之后：保证筛选栏显示值与服务端强制口径一致（服务端 refresh 也会强制合并/拒冲突）
      const lockedParams = payload.locked_params && typeof payload.locked_params === 'object' ? payload.locked_params : {};
      for (const [k, v] of Object.entries(lockedParams)) {
        if (pageNames.has(k)) pageParamValues[k] = v;
        else paramValues[k] = v;
      }
      useDashboardStore.setState({ paramValues, pageParamValues, pageParams });

      const adopted = useDashboardStore.getState().dashboards.find(d => d.id === payload.id) || payload;
      const viewBoard: BoardWithMeta = { ...adopted, data_updated_at: payload.data_updated_at };
      boardIdRef.current = payload.id;
      targetIdRef.current = payload.id;
      const canonicalPath = `/embed/view/${payload.id}`;
      if (window.location.pathname !== canonicalPath) {
        window.history.replaceState(window.history.state, '', canonicalPath + window.location.search + window.location.hash);
      }
      authNotifiedRef.current = false;
      setBoard(viewBoard);
      setError(null);
      updatePhase('ready');
      postToHost('ready', { dashboardId: payload.id });
      // 不使用属主落库缓存：实时按绑定角色的 RLS/脱敏上下文取数，骨架屏承接加载态
      void useDashboardStore.getState().refreshCharts(payload.id);
    } catch (err: any) {
      if (ctrl.signal.aborted || seq !== loadSeqRef.current || !mountedRef.current) return;
      showError(readError(err));
    }
  }, [postToHost, refreshTokens, showError, updatePhase]);

  const loadBoardRef = useRef(loadBoard);
  loadBoardRef.current = loadBoard;
  const handleParamsChange = useCallback((values: Record<string, any>) => {
    hostParamsRef.current = { ...hostParamsRef.current, ...values };
    window.history.replaceState(
      window.history.state,
      '',
      `${window.location.pathname}${stringifyParamsQuery(window.location.search, values)}${window.location.hash}`,
    );
    postToHost('paramsChange', { dashboardId: boardIdRef.current, values });
  }, [postToHost]);

  useEffect(() => {
    mountedRef.current = true;
    isFramedRef.current = window.parent !== window;
    expectedOriginRef.current = resolveExpectedHostOrigin(document.referrer, isFramedRef.current);

    // 先从 hash 取出令牌，立即抹除地址栏中的 token（StrictMode 重放时 ref 已保留令牌，不会被空 hash 清空）
    const hashTokens = parseEmbedHash(window.location.hash);
    if (hashTokens.token) {
      sessionRef.current = {
        accessToken: hashTokens.token,
        refreshToken: hashTokens.refreshToken || sessionRef.current.refreshToken,
        expiresAtMs: tokenExpiryMs(hashTokens.token),
      };
    } else if (hashTokens.refreshToken && !sessionRef.current.refreshToken) {
      sessionRef.current.refreshToken = hashTokens.refreshToken;
    }
    scrubEmbedHashFromUrl(window);

    applyEmbedTheme(queryConfig.theme || 'light');
    const prevLocale = i18n.language || 'zh-CN';
    setAuthSession({
      getToken: () => sessionRef.current.accessToken || null,
      refresh: refreshTokens,
      onAuthFailure: handleAuthFailure,
      rewriteUrl: rewriteEmbedApiUrl,
    });

    const onMessage = (ev: MessageEvent) => {
      if (!isAllowedHostMessage(ev, {
        isFramed: isFramedRef.current,
        expectedOrigin: expectedOriginRef.current,
        selfOrigin: window.location.origin,
        parentRef: window.parent,
      })) return;
      const raw = ev.data as any;
      if (!raw || typeof raw !== 'object') return;
      const type = String(raw.type || raw.action || '');
      const body = raw.payload && typeof raw.payload === 'object' ? { ...raw, ...raw.payload } : raw;
      switch (type) {
        case 'setToken': {
          const token = body.token || body.accessToken || body.access_token;
          if (typeof token !== 'string' || !token) return;
          const rt = body.refreshToken || body.refresh_token || body.rt || sessionRef.current.refreshToken;
          sessionRef.current = {
            accessToken: token,
            refreshToken: rt,
            expiresAtMs: tokenExpiryMs(token) || (Date.now() + 14 * 60_000),
          };
          lastAuthCodeRef.current = '';
          authNotifiedRef.current = false;
          expiringNotifiedForRef.current = '';
          if (waitingTimerRef.current) { clearTimeout(waitingTimerRef.current); waitingTimerRef.current = null; }
          const rawNextId = Number(body.dashboardId || body.dashboard_id || 0);
          const nextId = Number.isSafeInteger(rawNextId) && rawNextId > 0
            ? rawNextId
            : (boardIdRef.current || targetIdRef.current);
          void loadBoardRef.current(nextId);
          break;
        }
        case 'setDashboard': {
          const id = Number(body.dashboardId ?? body.dashboard_id ?? body.id);
          if (Number.isSafeInteger(id) && id > 0) void loadBoardRef.current(id);
          break;
        }
        case 'setParams': {
          const values = body.values || body.params;
          if (values && typeof values === 'object' && !Array.isArray(values)) {
            hostParamsRef.current = { ...hostParamsRef.current, ...values };
            applyValuesToParams(values);
            window.history.replaceState(
              window.history.state,
              '',
              `${window.location.pathname}${stringifyParamsQuery(window.location.search, values)}${window.location.hash}`,
            );
            const id = boardIdRef.current;
            if (id && phaseRef.current === 'ready') void useDashboardStore.getState().refreshCharts(id);
          }
          break;
        }
        case 'refresh':
        case 'embed:refresh': {
          const id = boardIdRef.current;
          if (id) void useDashboardStore.getState().refreshCharts(id);
          break;
        }
        case 'setTheme': {
          if (isEmbedThemeId(body.theme)) applyEmbedTheme(body.theme);
          break;
        }
        case 'setLocale': {
          const nextLocale = normalizeEmbedLocale(body.locale ?? body.language ?? body.value);
          if (!nextLocale) break;
          void applyEmbedLocale(nextLocale).then(() => {
            if (!mountedRef.current) return;
            // 保留用户当前筛选值（store 实时值优先于历史 hostParams）与宿主参数；locked_params 由 loadBoard 强制覆盖
            const st = useDashboardStore.getState();
            hostParamsRef.current = { ...hostParamsRef.current, ...st.paramValues, ...st.pageParamValues };
            const usp = new URLSearchParams(window.location.search);
            usp.set('locale', nextLocale);
            window.history.replaceState(
              window.history.state,
              '',
              `${window.location.pathname}?${usp.toString()}${window.location.hash}`,
            );
            const id = boardIdRef.current || targetIdRef.current;
            if (id && sessionRef.current.accessToken && phaseRef.current !== 'waiting_token') {
              void loadBoardRef.current(id);
            }
          });
          break;
        }
        default:
          break;
      }
    };
    window.addEventListener('message', onMessage);

    const expiryTimer = setInterval(() => {
      const { accessToken, refreshToken, expiresAtMs } = sessionRef.current;
      if (accessToken && refreshToken && expiresAtMs && expiresAtMs - Date.now() < 90_000) {
        void refreshTokens();
      } else if (accessToken && shouldNotifyEmbedExpiring(expiresAtMs, Boolean(refreshToken), Date.now())
          && expiringNotifiedForRef.current !== accessToken) {
        // 后端签名 grant token 无 refresh token：通知宿主后端用 App Secret 重新签名换 token 后 postMessage setToken
        expiringNotifiedForRef.current = accessToken;
        postToHost('auth_expiring', {
          expiresAtMs,
          expiresInSec: Math.max(0, Math.floor((expiresAtMs - Date.now()) / 1000)),
        });
      }
    }, 15_000);

    const autoRefreshTimer = queryConfig.refreshIntervalSec
      ? setInterval(() => {
        const id = boardIdRef.current;
        if (id && phaseRef.current === 'ready') void useDashboardStore.getState().refreshCharts(id);
      }, queryConfig.refreshIntervalSec * 1000)
      : null;

    void (async () => {
      if (queryConfig.locale) {
        await applyEmbedLocale(queryConfig.locale);
        if (!mountedRef.current) return;
      }
      if (!sessionRef.current.accessToken && sessionRef.current.refreshToken) {
        await refreshTokens();
      }
      if (!mountedRef.current) return;
      if (sessionRef.current.accessToken) {
        void loadBoardRef.current(targetIdRef.current);
      } else if (isFramedRef.current) {
        updatePhase('waiting_token');
        waitingTimerRef.current = setTimeout(() => {
          waitingTimerRef.current = null;
          if (mountedRef.current && phaseRef.current === 'waiting_token' && !sessionRef.current.accessToken) {
            showError({ code: 'missing_token', detail: ERROR_INFO.missing_token.hint });
          }
        }, 2000);
      } else {
        showError({ code: 'missing_token', detail: ERROR_INFO.missing_token.hint });
      }
    })();

    return () => {
      mountedRef.current = false;
      loadSeqRef.current += 1;
      abortRef.current?.abort();
      if (waitingTimerRef.current) clearTimeout(waitingTimerRef.current);
      clearInterval(expiryTimer);
      if (autoRefreshTimer) clearInterval(autoRefreshTimer);
      window.removeEventListener('message', onMessage);
      setAuthSession(null);
      useDashboardStore.getState().cancelChartRefresh();
      setThemeOverride(null);
      // 同窗口 SPA 返回主站时恢复进入嵌入前的内存语言，不污染 localStorage
      if (queryConfig.locale && (i18n.language || 'zh-CN') !== prevLocale) {
        void i18n.changeLanguage(prevLocale);
      }
    };
  }, [applyValuesToParams, handleAuthFailure, postToHost, queryConfig, refreshTokens, showError, updatePhase]);

  useEffect(() => {
    document.title = board?.name || '数据页';
  }, [board?.name]);

  const design = useMemo(
    () => board ? resolveDashboardDesign(board.filters || {}, library.items, { theme: effectiveTheme }) : null,
    [board, library.items, effectiveTheme],
  );

  if (phase === 'loading' || phase === 'waiting_token') {
    return (
      <div
        className="flex min-h-screen items-center justify-center bg-background"
        data-testid="embed-loading"
        role="status"
        aria-label="加载中"
        aria-busy="true"
      >
        <Loader2 className="h-6 w-6 animate-spin text-primary" />
      </div>
    );
  }

  if (phase === 'error' || !board || !design) {
    const err = error || { code: 'load_failed', detail: ERROR_INFO.load_failed.hint };
    const info = ERROR_INFO[err.code] || ERROR_INFO.load_failed;
    return (
      <div className="flex min-h-screen items-center justify-center bg-background p-6" data-testid="embed-error-page">
        <div className="w-full max-w-lg rounded-xl border bg-card p-6 shadow-sm" role="alert">
          <div className="flex items-start gap-3">
            <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-destructive" />
            <div className="min-w-0 flex-1">
              <h1 className="text-base font-semibold text-foreground">{info.title}</h1>
              <p className="mt-2 text-sm text-muted-foreground">{info.hint}</p>
              {err.detail && err.detail !== info.hint && (
                <p className="mt-3 rounded-md bg-muted/60 px-3 py-2 text-xs text-foreground break-words" data-testid="embed-error-detail">{err.detail}</p>
              )}
            </div>
          </div>
          <div className="mt-5 flex justify-end">
            <Button size="sm" variant="outline" onClick={() => void loadBoard(targetIdRef.current)}>
              <RefreshCw className="mr-1.5 h-3.5 w-3.5" />重试
            </Button>
          </div>
        </div>
      </div>
    );
  }

  const fb = filterBarConfigOf(board.filters);
  const headerSubtitle = (typeof board.filters?.pageHeader?.subtitle === 'string' && board.filters.pageHeader.subtitle)
    || board.description
    || fb.subtitle;
  const updatedText = formatTime(board.data_updated_at || board.updated_at);

  return (
    <div
      className="min-h-screen w-full text-foreground"
      data-testid="embed-page"
      style={{ backgroundColor: design.background.backgroundColor || 'hsl(var(--background))' }}
    >
      {queryConfig.headerVisible && (
        <header className="flex flex-wrap items-center justify-between gap-2 border-b bg-card px-5 py-3" data-testid="embed-header">
          <div className="min-w-0">
            <h1 className="truncate text-lg font-semibold leading-tight text-foreground">{board.name}</h1>
            {headerSubtitle && <p className="mt-1 text-xs text-muted-foreground">{headerSubtitle}</p>}
          </div>
          {updatedText && (
            <div className="text-xs text-muted-foreground" data-testid="embed-header-updated-at">
              数据更新时间：{updatedText}
            </div>
          )}
        </header>
      )}
      {library.error && (
        <div role="alert" className="flex flex-wrap items-center justify-between gap-2 border-b border-destructive/30 bg-destructive/10 px-5 py-2 text-xs text-destructive">
          <span>字模样式库加载失败：{library.error}（当前页面样式可能不完整，不会静默当作已按主题渲染）</span>
          <Button size="sm" variant="outline" className="h-7 text-xs" onClick={() => void library.refresh()}>重试字模库</Button>
        </div>
      )}
      <DashboardRuntimeParams dashboard={board} onParamsChange={handleParamsChange} />
      <div className="p-3">
        <ResponsiveDashboardCanvas dashboard={board} items={library.items} variant="embed" />
      </div>
    </div>
  );
}
