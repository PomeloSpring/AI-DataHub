import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Copy, ExternalLink, MonitorPlay, RefreshCw, Save } from 'lucide-react';
import { toast } from '@/lib/toast';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { SearchSelect } from '@/components/ui/search-select';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import client from '@/api/client';
import { useHasPerm } from '@/stores/permissionStore';
import EmbedMultiSelect from './EmbedMultiSelect';
import IntegrationApps from './IntegrationApps';
import IntegrationLogs from './IntegrationLogs';
import {
  UNBOUND_ROLE, apiErrorDetail, dashboardIdsOf, dashboardNameOf, datasetIdsOf, roleOptionsOf,
  DELETED_DATASET_LABEL,
  type DashboardOption, type DatasetOption, type EmbedApplication, type EmbedAuthMode, type RoleOption,
} from './embedTypes';

interface EmbedConfigForm {
  dashboards: number[];
  datasets: number[];
  boundRole: string;
  rateLimit: string;
  status: 'active' | 'disabled';
  authMode: EmbedAuthMode;
}

const DEFAULT_CONFIG_FORM: EmbedConfigForm = {
  dashboards: [], datasets: [], boundRole: UNBOUND_ROLE, rateLimit: '60', status: 'active', authMode: 'hmac',
};

function EmbedConfigPanel() {
  const canManage = useHasPerm('embed:manage');
  const [apps, setApps] = useState<EmbedApplication[]>([]);
  const [dashboards, setDashboards] = useState<DashboardOption[]>([]);
  const [datasetOptions, setDatasetOptions] = useState<DatasetOption[]>([]);
  const [roles, setRoles] = useState<RoleOption[]>([]);
  const [selectedAppId, setSelectedAppId] = useState('');
  const selectedAppIdRef = useRef('');
  const [form, setForm] = useState<EmbedConfigForm>(DEFAULT_CONFIG_FORM);
  const [issuedSecret, setIssuedSecret] = useState<{ appKeyId?: string; appSecret: string } | null>(null);
  const [copiedSecretField, setCopiedSecretField] = useState('');
  const [previewDashId, setPreviewDashId] = useState('');
  const [previewUrl, setPreviewUrl] = useState('');
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [optionsError, setOptionsError] = useState<string | null>(null);

  const selectedApp = useMemo(
    () => apps.find(a => String(a.id) === selectedAppId) || null,
    [apps, selectedAppId],
  );

  const syncFormFromApp = useCallback((app: EmbedApplication | null) => {
    if (!app) {
      setForm(DEFAULT_CONFIG_FORM);
      setPreviewDashId('');
      setPreviewUrl('');
      return;
    }
    setForm({
      dashboards: dashboardIdsOf(app),
      datasets: datasetIdsOf(app),
      boundRole: app.bound_role_id ? String(app.bound_role_id) : UNBOUND_ROLE,
      rateLimit: String(app.rate_limit_per_min || app.rate_limit || 60),
      status: app.status === 'disabled' ? 'disabled' : 'active',
      authMode: app.auth_mode === 'hmac' ? 'hmac' : 'key_legacy',
    });
    const savedIds = dashboardIdsOf(app);
    setPreviewDashId(savedIds.length ? String(savedIds[0]) : '');
    setPreviewUrl('');
    setPreviewError(null);
  }, []);

  const loadAll = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const { data } = await client.get('/embed/applications', { params: { page: 1, size: 200 } });
      const items: EmbedApplication[] = Array.isArray(data?.items) ? data.items : [];
      const prev = selectedAppIdRef.current;
      const nextId = prev && items.some(a => String(a.id) === prev) ? prev : (items[0] ? String(items[0].id) : '');
      selectedAppIdRef.current = nextId;
      setApps(items);
      setSelectedAppId(nextId);
      syncFormFromApp(items.find(a => String(a.id) === nextId) || null);
    } catch (err) {
      setError(apiErrorDetail(err, '加载集成应用清单失败，请重试'));
    } finally {
      setLoading(false);
    }
  }, [syncFormFromApp]);

  const loadOptions = useCallback(async () => {
    setOptionsError(null);
    try {
      const [dRes, dsRes, rRes] = await Promise.all([
        client.get('/embed/options/dashboards'),
        client.get('/embed/options/datasets'),
        client.get('/embed/options/roles'),
      ]);
      setDashboards(Array.isArray(dRes.data?.items) ? dRes.data.items : []);
      setDatasetOptions(Array.isArray(dsRes.data?.items) ? dsRes.data.items : []);
      setRoles(Array.isArray(rRes.data?.items) ? rRes.data.items : []);
    } catch (err) {
      setOptionsError(apiErrorDetail(err, '加载看板、数据集或角色清单失败，请重试'));
    }
  }, []);

  useEffect(() => { void loadAll(); void loadOptions(); }, [loadAll, loadOptions]);

  // 预览目标看板候选只取「已保存」的授权看板（服务端 preview-token 按库中 allowed_dashboards 校验）
  const savedAllowedIds = useMemo(() => dashboardIdsOf(selectedApp), [selectedApp]);
  const previewCandidates = useMemo(() => savedAllowedIds.map(id => ({
    value: String(id),
    label: dashboardNameOf(id, dashboards),
  })), [savedAllowedIds, dashboards]);

  useEffect(() => {
    if (savedAllowedIds.length && !savedAllowedIds.includes(Number(previewDashId))) {
      setPreviewDashId(String(savedAllowedIds[0]));
    }
  }, [savedAllowedIds, previewDashId]);

  const embedAddress = previewDashId ? `${window.location.origin}/embed/view/${previewDashId}` : '';

  const copyAddress = async () => {
    if (!embedAddress) return;
    try {
      await navigator.clipboard.writeText(embedAddress);
      toast.success('嵌入地址已复制');
    } catch {
      toast.error('复制失败，请手动选中地址复制');
    }
  };

  const openIframePreview = async () => {
    if (!selectedApp || !previewDashId) return;
    setPreviewLoading(true);
    setPreviewError(null);
    try {
      const { data } = await client.post(`/embed/applications/${selectedApp.id}/preview-token`, {
        dashboard_id: Number(previewDashId),
      });
      const at = data?.embed_access_token;
      const rt = data?.embed_refresh_token || '';
      const dashId = data?.dashboard_id || Number(previewDashId);
      if (!at) throw new Error('服务端未返回预览令牌');
      // token 只放 hash，不写 localStorage，不暴露 App Key
      setPreviewUrl(`${window.location.origin}/embed/view/${dashId}#token=${encodeURIComponent(at)}&rt=${encodeURIComponent(rt)}`);
    } catch (err) {
      setPreviewError(apiErrorDetail(err, '签发预览令牌失败，请检查应用启用状态、绑定角色与看板授权'));
      setPreviewUrl('');
    } finally {
      setPreviewLoading(false);
    }
  };

  const saveConfig = async () => {
    if (!selectedApp) return;
    const rl = Number(form.rateLimit);
    if (!Number.isInteger(rl) || rl < 1 || rl > 100000) {
      setError('每分钟限流需为 1 ~ 100000 的整数');
      return;
    }
    setSaving(true);
    setError(null);
    try {
      const { data } = await client.put(`/embed/applications/${selectedApp.id}`, {
        allowed_dashboards: form.dashboards,
        allowed_datasets: form.datasets,
        bound_role_id: form.boundRole === UNBOUND_ROLE ? null : Number(form.boundRole),
        rate_limit: rl,
        rate_limit_per_min: rl,
        status: form.status,
        auth_mode: form.authMode,
      });
      if (data?.app_secret) {
        setIssuedSecret({ appKeyId: data.app_key_id, appSecret: data.app_secret });
      }
      toast.success(`已保存「${selectedApp.name}」的嵌入配置`);
      await loadAll();
    } catch (err) {
      setError(apiErrorDetail(err, '保存嵌入配置失败，请稍后重试'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="space-y-4" data-testid="embed-config-panel">
      <div className="flex flex-wrap items-center gap-2">
        <div className="w-80">
          <SearchSelect
            value={selectedAppId}
            onValueChange={(v) => {
              selectedAppIdRef.current = v;
              setSelectedAppId(v);
              syncFormFromApp(apps.find(a => String(a.id) === v) || null);
            }}
            options={apps.map(a => ({ value: String(a.id), label: a.name, description: a.status === 'active' ? '启用中' : '已停用' }))}
            placeholder="选择集成应用"
            ariaLabel="选择集成应用"
            loading={loading}
          />
        </div>
        <Button variant="outline" size="sm" onClick={() => { void loadAll(); void loadOptions(); }} title="刷新配置">
          <RefreshCw className="h-4 w-4" />
        </Button>
        {canManage && selectedApp && (
          <Button size="sm" className="ml-auto" disabled={saving} onClick={() => void saveConfig()}>
            <Save className="mr-1.5 h-4 w-4" />{saving ? '保存中…' : '保存配置'}
          </Button>
        )}
      </div>

      {!canManage && (
        <p className="rounded-md bg-muted/50 px-3 py-2 text-xs text-muted-foreground" data-testid="readonly-notice">
          当前账号仅具 embed:read 查看权限，保存嵌入配置与签发 iframe 预览令牌需要 embed:manage 权限。
        </p>
      )}

      {(error || optionsError) && (
        <div role="alert" className="flex items-center justify-between gap-2 rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive">
          <span>{error || optionsError}</span>
          <Button size="sm" variant="outline" onClick={() => { setError(null); void loadAll(); void loadOptions(); }}>重试</Button>
        </div>
      )}

      {apps.length === 0 && !loading && !error ? (
        <div className="rounded-lg border border-dashed p-8 text-center text-sm text-muted-foreground">
          暂无集成应用，请先在「集成应用与密钥」页签创建应用。
        </div>
      ) : selectedApp && (
        <>
          <div className="grid min-w-0 grid-cols-1 gap-5 rounded-lg border bg-card p-5 lg:grid-cols-2">
            <div className="space-y-2 lg:col-span-2 min-w-0">
              <Label>允许嵌入的看板（{form.dashboards.length} 个）</Label>
              <EmbedMultiSelect
                options={dashboards.map(d => ({ value: d.id, label: d.name, hint: d.workspace_name }))}
                selected={form.dashboards}
                onChange={(vals) => setForm(f => ({ ...f, dashboards: vals }))}
                disabled={!canManage}
                placeholder="从看板清单中选择允许嵌入的看板"
              />
            </div>
            <div className="space-y-2 lg:col-span-2 min-w-0">
              <Label>允许 API 调用的数据集（{form.datasets.length} 个，不嵌 iframe 直接取数）</Label>
              <EmbedMultiSelect
                options={datasetOptions.map(d => ({ value: d.id, label: d.name, hint: d.description || '' }))}
                selected={form.datasets}
                onChange={(vals) => setForm(f => ({ ...f, datasets: vals }))}
                disabled={!canManage}
                placeholder="从数据集清单中选择允许 API 查询的数据集"
                emptyLabel={DELETED_DATASET_LABEL}
                itemNoun="数据集"
                searchPlaceholder="搜索数据集名称或描述"
              />
              <p className="text-xs text-muted-foreground">
                未勾选任何数据集时，该应用通过 API 查询数据集会被拒绝（默认不开放）。取数仍受下方绑定角色的数据集授权、行级权限与敏感脱敏约束。
              </p>
            </div>
            <div className="space-y-2 min-w-0">
              <Label>认证模式（决定令牌获取方式）</Label>
              <select
                aria-label="认证模式"
                className="h-9 w-full rounded-md border bg-background px-3 text-sm disabled:opacity-60"
                value={form.authMode}
                disabled={!canManage}
                onChange={(e) => setForm(f => ({ ...f, authMode: e.target.value as EmbedAuthMode }))}
              >
                <option value="hmac">后端签名（HMAC 换受限 EdDSA 令牌，推荐）</option>
                <option value="key_legacy">裸 App Key 换 token（旧模式）</option>
              </select>
              <p className="text-xs text-muted-foreground">
                {form.authMode === 'hmac'
                  ? '由集成方后端签名换取短期令牌，只能在授权范围内按次收窄，关闭裸 Key 换 token。'
                  : '兼容旧接入：宿主后端用 App Key 调 /auth/verify 换 token。'}
              </p>
              {selectedApp.app_key_id && (
                <p className="text-xs text-muted-foreground">App Key ID（X-App-Key-Id）：<code className="font-mono text-foreground">{selectedApp.app_key_id}</code></p>
              )}
            </div>
            <div className="space-y-2 min-w-0">
              <Label>绑定角色（按其看板/数据集授权、行级过滤与脱敏出数）</Label>
              <SearchSelect
                value={form.boundRole}
                onValueChange={(v) => setForm(f => ({ ...f, boundRole: v }))}
                options={[
                  { value: UNBOUND_ROLE, label: '不绑定（解绑）' },
                  ...roleOptionsOf(roles, selectedApp),
                ]}
                disabled={!canManage}
                ariaLabel="绑定角色"
                placeholder="选择绑定角色"
              />
              {form.boundRole === UNBOUND_ROLE && (
                <p className="text-xs text-muted-foreground">未绑定角色的应用无法签发令牌取数。</p>
              )}
            </div>
            <div className="grid grid-cols-2 gap-4 min-w-0">
              <div className="space-y-2 min-w-0">
                <Label>每分钟限流（次）</Label>
                <Input
                  type="number"
                  min={1}
                  max={100000}
                  value={form.rateLimit}
                  disabled={!canManage}
                  onChange={(e) => setForm(f => ({ ...f, rateLimit: e.target.value }))}
                />
              </div>
              <div className="space-y-2">
                <Label>应用状态</Label>
                <select
                  aria-label="应用状态"
                  className="h-9 w-full rounded-md border bg-background px-3 text-sm disabled:opacity-60"
                  value={form.status}
                  disabled={!canManage}
                  onChange={(e) => setForm(f => ({ ...f, status: e.target.value as 'active' | 'disabled' }))}
                >
                  <option value="active">启用中</option>
                  <option value="disabled">已停用</option>
                </select>
              </div>
            </div>
          </div>

          {issuedSecret && (
            <div role="status" className="space-y-3 rounded-lg border border-amber-500/50 bg-amber-500/10 p-4" data-testid="issued-app-secret-box">
              <div className="flex items-center justify-between gap-2">
                <h3 className="text-sm font-semibold">请立即保存自动生成的后端签名密钥（仅显示这一次）</h3>
                <Button size="sm" variant="ghost" onClick={() => setIssuedSecret(null)}>关闭</Button>
              </div>
              {issuedSecret.appKeyId && (
                <div className="flex flex-wrap items-center gap-2 text-xs">
                  <span className="w-24 shrink-0">App Key ID：</span>
                  <code className="flex-1 break-all rounded bg-background px-2 py-1">{issuedSecret.appKeyId}</code>
                  <Button size="sm" variant="outline" onClick={() => {
                    void navigator.clipboard.writeText(issuedSecret.appKeyId || '').then(() => {
                      setCopiedSecretField('kid');
                      window.setTimeout(() => setCopiedSecretField(''), 2000);
                    }).catch(() => toast.error('复制失败，请手动复制'));
                  }}><Copy className="mr-1 h-3 w-3" />{copiedSecretField === 'kid' ? '已复制' : '复制'}</Button>
                </div>
              )}
              <div className="flex flex-wrap items-center gap-2 text-xs">
                <span className="w-24 shrink-0">App Secret：</span>
                <code className="flex-1 break-all rounded bg-background px-2 py-1" data-testid="issued-app-secret">{issuedSecret.appSecret}</code>
                <Button size="sm" variant="outline" onClick={() => {
                  void navigator.clipboard.writeText(issuedSecret.appSecret).then(() => {
                    setCopiedSecretField('secret');
                    window.setTimeout(() => setCopiedSecretField(''), 2000);
                  }).catch(() => toast.error('复制失败，请手动复制'));
                }}><Copy className="mr-1 h-3 w-3" />{copiedSecretField === 'secret' ? '已复制' : '复制'}</Button>
              </div>
              <p className="text-xs text-muted-foreground">App Secret 只放在集成方后端，切勿下发到浏览器或 App。</p>
            </div>
          )}

          <div className="space-y-3 rounded-lg border bg-card p-5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h3 className="text-sm font-semibold">嵌入地址与 iframe 预览</h3>
                <p className="mt-0.5 text-xs text-muted-foreground">预览目标看板来自该应用已保存的授权看板；App Key 不会进入预览地址。</p>
              </div>
              <div className="w-64">
                <SearchSelect
                  value={previewDashId}
                  onValueChange={setPreviewDashId}
                  options={previewCandidates}
                  placeholder={previewCandidates.length ? '选择目标看板' : '请先勾选并保存授权看板'}
                  emptyText="该应用尚未配置允许嵌入的看板"
                  ariaLabel="预览目标看板"
                />
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Input readOnly value={embedAddress} placeholder="请先为应用勾选并保存允许嵌入的看板" className="flex-1 font-mono text-xs" data-testid="embed-address-input" />
              <Button variant="outline" size="sm" disabled={!embedAddress} onClick={() => void copyAddress()}>
                <Copy className="mr-1 h-3.5 w-3.5" />复制地址
              </Button>
              {canManage && (
                <Button size="sm" disabled={!previewDashId || previewLoading} onClick={() => void openIframePreview()}>
                  <MonitorPlay className="mr-1 h-3.5 w-3.5" />{previewLoading ? '签发中…' : 'iframe 预览'}
                </Button>
              )}
            </div>
            {previewError && (
              <p role="alert" className="rounded-md bg-destructive/10 px-3 py-2 text-sm text-destructive" data-testid="preview-error">{previewError}</p>
            )}
            {previewUrl && (
              <div className="space-y-2 pt-2" data-testid="embed-iframe-container">
                <div className="flex items-center justify-between text-xs text-muted-foreground">
                  <span>预览地址含一次性内存短期令牌，令牌失效或切换看板请重新点击「iframe 预览」。</span>
                  <div className="flex items-center gap-3">
                    <a href={previewUrl} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 text-primary hover:underline">
                      新窗口打开<ExternalLink className="h-3 w-3" />
                    </a>
                    <Button variant="ghost" size="sm" className="h-6 text-xs" onClick={() => setPreviewUrl('')}>关闭预览</Button>
                  </div>
                </div>
                <iframe
                  title={`嵌入预览-${previewDashId}`}
                  src={previewUrl}
                  className="h-[560px] w-full rounded-md border bg-background"
                  data-testid="embed-preview-iframe"
                />
              </div>
            )}
          </div>

          <ApiUsageCard />
        </>
      )}
    </div>
  );
}

function ApiUsageCard() {
  const origin = window.location.origin;
  const sampleDsId = '123';
  const hmacSignCode = String.raw`import hashlib, hmac, json, secrets, time
import requests

BASE = "${origin}"
APP_KEY_ID = "ak_你的AppKeyId"        # 非敏感标识，请求头 X-App-Key-Id
APP_SECRET = "sk_你的AppSecret"      # 只放集成方后端，绝不下发前端/App

def call_signed(path, payload):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    method, ts = "POST", str(int(time.time()))
    nonce = secrets.token_urlsafe(16)   # 8~128 位随机串，5 分钟内不得重复
    canonical = f"{method}\n{path}\n{ts}\n{nonce}\n{hashlib.sha256(body).hexdigest()}"
    sig = hmac.new(APP_SECRET.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    return requests.post(BASE + path, data=body, timeout=10, headers={
        "Content-Type": "application/json",
        "X-App-Key-Id": APP_KEY_ID,
        "X-Timestamp": ts,            # Unix 秒，允许偏差 ±60s
        "X-Nonce": nonce,
        "X-Signature": sig,           # HMAC-SHA256 hex
    })

# 按次收窄：本次只给看板 101（必须在 key 的 allowed_dashboards 内），锁定 region=华东
resp = call_signed("/api/embed/auth/token", {
    "dashboard_ids": [101],            # 省略 = key 下全部看板；显式 [] = 本次不给看板
    "dataset_ids": [],                 # 需要 API 取数时填（默认空，且须 ⊆ allowed_datasets）
    "locked_params": {"region": "华东"},
    "locked_args": {},                 # 锁定数据集 args 参数（API 取数时生效）
    "ttl_seconds": 600,                # 60~900 秒，默认 600
})
resp.raise_for_status()
token = resp.json()["embed_access_token"]  # EdDSA JWT；不返回 refresh token`;

  const webviewCode = String.raw`// iframe src（只带 #token，不带 rt，也不放 ?params= 里的 token）：
// ${origin}/embed/view/101#token=<embed_access_token>
// 嵌入页会立即抹掉地址栏 token；锁定参数由服务端覆盖筛选栏与取数口径，改 URL 参数越不过服务端。

// 宿主页面监听「临期通知」并热更新令牌（不刷新 iframe）：
window.addEventListener('message', async (ev) => {
  if (ev.origin !== '${origin}') return;
  const msg = ev.data;
  if (!msg || msg.source !== 'ai-datahub-embed') return;
  if (msg.type === 'auth_expiring') {
    // 调自家后端用 App Secret 重新签名换 token，再 postMessage setToken 给 iframe
    const fresh = await fetch('/your-backend/embed-token', { method: 'POST' }).then(r => r.json());
    document.querySelector('iframe').contentWindow.postMessage(
      { type: 'setToken', token: fresh.embed_access_token }, '${origin}');
  }
});`;

  const verifyJwtCode = String.raw`# pip install "PyJWT[cryptography]>=2.8"
import jwt

# 从平台公开 JWKS 拉公钥（PyJWKClient 内置缓存，按 JWT header 的 kid 自动选公钥）
jwks_client = jwt.PyJWKClient("${origin}/api/embed/auth/jwks")
signing_key = jwks_client.get_signing_key_from_jwt(token).key
claims = jwt.decode(
    token, signing_key,
    algorithms=["EdDSA"],               # 固定白名单算法，切勿允许 none/HS256
    audience="ai-datahub-embed",
    issuer="ai-datahub",
)
# claims 可用字段：exp/iat、app_id、grant_dashboards、grant_datasets、locked_params、locked_args
# 注：平台侧身份恒为该 key 绑定的角色（role_id = bound_role_id），数据权限/行过滤/脱敏按该角色实时裁决

# 也可调 HMAC 自省接口实时确认令牌有效性与最新生效范围（接第①段 call_signed）：
# info = call_signed("/api/embed/auth/introspect", {"token": token}).json()
# 有效返回 {"active": True, "scope": {...}, "locked_params": {...}}；无效返回 {"active": False, "reason": "..."}`;

  const apiBlocks = [
    {
      title: '① 旧模式（key_legacy）：宿主后端用 App Key 换访问令牌',
      code: `curl -X POST '${origin}/api/embed/auth/verify' \\
  -H 'Content-Type: application/json' \\
  -d '{"api_key":"ck_你的AppKey"}'`,
      note: '仅 auth_mode=key_legacy 的应用可用（hmac 模式调用会返回 403 auth_mode_mismatch）。取响应中的 embed_access_token（15 分钟有效），过期后调 POST /api/embed/auth/refresh 换新。',
    },
    {
      title: '② 查询本令牌范围内且绑定角色可见的数据集清单（含字段与参数说明）',
      code: `curl '${origin}/api/embed/datasets' \\
  -H 'Authorization: Bearer <embed_access_token>'`,
      note: '返回 items：id、name、fields（字段名/中文名/角色）、params（参数说明，args 键取 params[].vars[].var）、paginable、usable_datasources（可选数据源业务名）。可用集合 = key 的 allowed_datasets ∩ 本次 token 授权范围 ∩ 绑定角色可见范围。',
    },
    {
      title: '③ 查询指定数据集数据（返回 JSON 行列数据，图表由调用方自行绘制）',
      code: `curl -X POST '${origin}/api/embed/datasets/${sampleDsId}/query' \\
  -H 'Authorization: Bearer <embed_access_token>' \\
  -H 'Content-Type: application/json' \\
  -d '{"params":{"args":{},"limit":500}}'`,
      note: 'URL 中的 123 换成第②步返回的数据集 id。返回 columns、rows 以及 truncated/unpaged；paginable=true 的数据集可在 body 顶层加 page_size(1~100)/page_num 翻页。若 token 声明了 locked_args，调用方传同键不同值会被 403 param_locked 拒绝。',
    },
  ];
  const signBlocks = [
    { title: '① 集成方后端 HMAC-SHA256 签名换受限令牌（POST /api/embed/auth/token）', code: hmacSignCode, note: '防重放三要素：时间戳 ±60s、nonce 一次性入库、请求体 SHA256 参与签名；验签不过一律 401，nonce 重放返回 nonce_replayed。' },
    { title: '② WebView / iframe 挂载与临期无感续期', code: webviewCode, note: '锁定参数在嵌入页与服务端双层强制；token 过期前宿主也可主动换 token 后调 setToken。令牌过期且未换新时嵌入页会向宿主发 auth_expired。' },
    { title: '③ 集成方后端离线验签 JWT（EdDSA 公钥）与令牌自省（POST /api/embed/auth/introspect）', code: verifyJwtCode, note: 'JWKS 端点公开可拉取（Cache-Control: max-age=60）；若轮换平台签名密钥，旧公钥会以 verify_only 保留在 JWKS 供存量令牌验签。' },
  ];
  const [copiedIdx, setCopiedIdx] = useState<string | null>(null);
  const copy = async (code: string, key: string) => {
    try {
      await navigator.clipboard.writeText(code);
      setCopiedIdx(key);
      window.setTimeout(() => setCopiedIdx(cur => (cur === key ? null : cur)), 2000);
    } catch {
      toast.error('复制失败，请手动选中代码复制');
    }
  };
  const renderBlock = (b: { title: string; code: string; note: string }, key: string) => (
    <div key={key} className="space-y-1.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs font-medium">{b.title}</span>
        <Button type="button" variant="ghost" size="sm" className="h-6 px-2 text-xs" onClick={() => void copy(b.code, key)}>
          <Copy className="mr-1 h-3 w-3" />{copiedIdx === key ? '已复制' : '复制代码'}
        </Button>
      </div>
      <pre className="overflow-x-auto rounded-md bg-muted/60 p-3 text-xs leading-relaxed"><code>{b.code}</code></pre>
      <p className="text-xs text-muted-foreground">{b.note}</p>
    </div>
  );
  return (
    <div className="space-y-6 rounded-lg border bg-card p-5" data-testid="embed-api-usage-card">
      <div className="space-y-4">
        <div>
          <h3 className="text-sm font-semibold">后端签名接入指南（推荐：防越权 + 离线验签 + 按次收窄）</h3>
          <p className="mt-0.5 text-xs text-muted-foreground">
            适用 auth_mode=hmac 的应用：App Secret 只留在集成方后端；平台令牌用 Ed25519 签名（与平台主密钥隔离），
            终端身份恒为上方绑定的角色（bound_role_id），后端申请的 grant 只能在 key 授权范围内收窄，越界申请直接 403 scope_exceeded。
          </p>
        </div>
        <div className="space-y-3">
          {signBlocks.map((b, i) => renderBlock(b, `sign-${i}`))}
        </div>
      </div>
      <div className="space-y-4 border-t pt-4">
        <div>
          <h3 className="text-sm font-semibold">API 调用说明（不嵌 iframe，直接取数据集数据）</h3>
          <p className="mt-0.5 text-xs text-muted-foreground">
            拿到 embed_access_token 后按②③调用拿 JSON 结果集自行绘图。权限、行级过滤与敏感列脱敏均按绑定角色实时生效；
            接口不接受调用方传入 SQL、datasource_id、user_id 或 offset。
          </p>
        </div>
        <div className="space-y-3">
          {apiBlocks.map((b, i) => renderBlock(b, `api-${i}`))}
        </div>
      </div>
    </div>
  );
}

export default function EmbedIntegrationPage() {
  return (
    <div className="space-y-4 p-6" data-testid="embed-integration-page">
      <div>
        <h1 className="text-xl font-semibold text-foreground">看板嵌入</h1>
        <p className="mt-1 text-sm text-muted-foreground">
          管理外部系统 / WebView 嵌入数据页与 API 数据集取数的授权范围、绑定角色、App Key 与访问审计。
        </p>
      </div>
      <Tabs defaultValue="config">
        <TabsList>
          <TabsTrigger value="config">嵌入配置</TabsTrigger>
          <TabsTrigger value="apps">集成应用与密钥</TabsTrigger>
          <TabsTrigger value="logs">访问日志</TabsTrigger>
        </TabsList>
        <TabsContent value="config" className="mt-4"><EmbedConfigPanel /></TabsContent>
        <TabsContent value="apps" className="mt-4"><IntegrationApps /></TabsContent>
        <TabsContent value="logs" className="mt-4"><IntegrationLogs /></TabsContent>
      </Tabs>
    </div>
  );
}
