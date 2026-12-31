import { useCallback, useEffect, useState } from 'react';
import { toast } from '@/lib/toast';
import PaginationBar, { DEFAULT_PAGE_SIZE } from '@/components/PaginationBar';
import { Plus, Copy, RefreshCw, Edit, Key, Trash2, Check } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Badge } from '@/components/ui/badge';
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogFooter, DialogDescription } from '@/components/ui/dialog';
import { SearchSelect } from '@/components/ui/search-select';
import { Spinner } from '@/components/ui/spinner';
import client from '../../api/client';
import { useHasPerm } from '@/stores/permissionStore';
import EmbedMultiSelect from './EmbedMultiSelect';
import {
  UNBOUND_ROLE, apiErrorDetail, dashboardIdsOf, dashboardNameOf, datasetIdsOf,
  DELETED_DATASET_LABEL, formatDateTime, roleOptionsOf, AUTH_MODE_LABELS,
  type DashboardOption, type DatasetOption, type EmbedApplication, type EmbedAuthMode, type RoleOption,
} from './embedTypes';

interface AppFormState {
  name: string;
  description: string;
  status: 'active' | 'disabled';
  auth_mode: EmbedAuthMode;
  rate_limit: string;
  bound_role: string;
  dashboards: number[];
  datasets: number[];
}

interface OneTimeSecret {
  appName: string;
  apiKey?: string;
  appKeyId?: string | null;
  appSecret?: string;
}

const EMPTY_FORM: AppFormState = {
  name: '', description: '', status: 'active', auth_mode: 'hmac', rate_limit: '60', bound_role: UNBOUND_ROLE, dashboards: [], datasets: [],
};

export default function IntegrationApps() {
  const canManage = useHasPerm('embed:manage');
  const [apps, setApps] = useState<EmbedApplication[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [searchInput, setSearchInput] = useState('');
  const [appliedSearch, setAppliedSearch] = useState('');
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [optionsError, setOptionsError] = useState<string | null>(null);

  const [dashboards, setDashboards] = useState<DashboardOption[]>([]);
  const [datasetOptions, setDatasetOptions] = useState<DatasetOption[]>([]);
  const [roles, setRoles] = useState<RoleOption[]>([]);

  const [editOpen, setEditOpen] = useState(false);
  const [editingId, setEditingId] = useState<number | null>(null);
  const [form, setForm] = useState<AppFormState>(EMPTY_FORM);
  const [formError, setFormError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  const [secret, setSecret] = useState<OneTimeSecret | null>(null);
  const [copied, setCopied] = useState('');

  const [rotateTarget, setRotateTarget] = useState<EmbedApplication | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<EmbedApplication | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [busyAction, setBusyAction] = useState(false);

  const loadOptions = useCallback(async () => {
    try {
      setOptionsError(null);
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

  const load = useCallback(async (p = page, size = pageSize, kw = appliedSearch) => {
    setLoading(true);
    try {
      setLoadError(null);
      const { data } = await client.get('/embed/applications', {
        params: { page: p, size, ...(kw ? { search: kw } : {}) },
      });
      setApps(Array.isArray(data?.items) ? data.items : []);
      setTotal(Number(data?.total || 0));
    } catch (err) {
      setLoadError(apiErrorDetail(err, '查询集成应用失败，请稍后重试'));
    } finally {
      setLoading(false);
    }
  }, [page, pageSize, appliedSearch]);

  useEffect(() => { void loadOptions(); }, [loadOptions]);
  useEffect(() => { void load(page, pageSize, appliedSearch); }, [page, pageSize, appliedSearch, load]);

  const openCreate = () => {
    setEditingId(null);
    setForm(EMPTY_FORM);
    setFormError(null);
    setEditOpen(true);
  };

  const openEdit = (app: EmbedApplication) => {
    setEditingId(app.id);
    setForm({
      name: app.name || '',
      description: app.description || '',
      status: app.status === 'disabled' ? 'disabled' : 'active',
      auth_mode: app.auth_mode === 'hmac' ? 'hmac' : 'key_legacy',
      rate_limit: String(app.rate_limit_per_min || app.rate_limit || 60),
      bound_role: app.bound_role_id ? String(app.bound_role_id) : UNBOUND_ROLE,
      dashboards: dashboardIdsOf(app),
      datasets: datasetIdsOf(app),
    });
    setFormError(null);
    setEditOpen(true);
  };

  const saveForm = async () => {
    if (!form.name.trim()) {
      setFormError('请填写应用名称');
      return;
    }
    const rl = Number(form.rate_limit);
    if (!Number.isInteger(rl) || rl < 1 || rl > 100000) {
      setFormError('每分钟限流需为 1 ~ 100000 的整数');
      return;
    }
    setSaving(true);
    setFormError(null);
    try {
      const body = {
        name: form.name.trim(),
        description: form.description,
        status: form.status,
        auth_mode: form.auth_mode,
        enable_chat: false,
        // 显式传数组与 null：清空看板/数据集或解绑角色也必须生效（后端按 model_fields_set 部分更新）
        allowed_dashboards: form.dashboards,
        allowed_datasets: form.datasets,
        bound_role_id: form.bound_role === UNBOUND_ROLE ? null : Number(form.bound_role),
        rate_limit: rl,
        rate_limit_per_min: rl,
      };
      if (editingId == null) {
        const { data } = await client.post('/embed/applications', body);
        setEditOpen(false);
        if (data?.app_secret) {
          setSecret({ appName: body.name, appKeyId: data.app_key_id, appSecret: data.app_secret });
        } else {
          const key = data?.api_key || data?.app_key;
          if (key) setSecret({ appName: body.name, apiKey: key, appKeyId: data?.app_key_id });
        }
        setPage(1);
        await load(1, pageSize, appliedSearch);
      } else {
        const { data } = await client.put(`/embed/applications/${editingId}`, body);
        setEditOpen(false);
        if (data?.app_secret) {
          setSecret({ appName: body.name, appKeyId: data.app_key_id, appSecret: data.app_secret });
        }
        await load();
      }
    } catch (err) {
      setFormError(apiErrorDetail(err, '保存应用失败，请检查填写内容后重试'));
    } finally {
      setSaving(false);
    }
  };

  const doRotate = async () => {
    if (!rotateTarget) return;
    setBusyAction(true);
    setActionError(null);
    try {
      const { data } = await client.post(`/embed/applications/${rotateTarget.id}/rotate-key`);
      const key = data?.api_key || data?.app_key;
      setRotateTarget(null);
      if (data?.app_secret) {
        setSecret({ appName: rotateTarget.name, appKeyId: data.app_key_id, appSecret: data.app_secret });
      } else if (key) {
        setSecret({ appName: rotateTarget.name, apiKey: key, appKeyId: data?.app_key_id });
      }
      void load();
    } catch (err) {
      setActionError(apiErrorDetail(err, '轮换密钥失败，请稍后重试'));
    } finally {
      setBusyAction(false);
    }
  };

  const doDelete = async () => {
    if (!deleteTarget) return;
    setBusyAction(true);
    setActionError(null);
    try {
      await client.delete(`/embed/applications/${deleteTarget.id}`);
      setDeleteTarget(null);
      void load();
    } catch (err) {
      setActionError(apiErrorDetail(err, '删除应用失败，请稍后重试'));
    } finally {
      setBusyAction(false);
    }
  };

  const copyText = async (text: string, field: string) => {
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      setCopied(field);
      setTimeout(() => setCopied(''), 2000);
    } catch {
      toast.error('复制失败，请手动选中密钥复制');
    }
  };

  const dashSelectOptions = dashboards.map(d => ({ value: d.id, label: d.name, hint: d.workspace_name }));
  const dsSelectOptions = datasetOptions.map(d => ({ value: d.id, label: d.name, hint: d.description || '' }));
  const editingApp = editingId == null ? null : (apps.find(a => a.id === editingId) || null);
  const boundOptions = [
    { value: UNBOUND_ROLE, label: '暂不绑定（启用取数前必须绑定）' },
    ...roleOptionsOf(roles, editingApp),
  ];

  return (
    <div className="space-y-4" data-testid="integration-apps">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Input
            placeholder="按应用名称搜索"
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
            onKeyDown={(e) => { if (e.key === 'Enter') { setPage(1); setAppliedSearch(searchInput.trim()); } }}
            className="w-56"
          />
          <Button variant="outline" size="sm" onClick={() => { setPage(1); setAppliedSearch(searchInput.trim()); }}>查询</Button>
          <Button variant="outline" size="sm" onClick={() => void load()} title="刷新">
            <RefreshCw className="h-4 w-4" />
          </Button>
        </div>
        {canManage && (
          <Button size="sm" onClick={openCreate}><Plus className="mr-1 h-4 w-4" />新建应用</Button>
        )}
      </div>

      {!canManage && (
        <p className="rounded-md bg-muted/50 px-3 py-2 text-xs text-muted-foreground">
          当前账号仅具 embed:read 查看权限，新建、修改、轮换密钥与删除应用需 embed:manage 权限。
        </p>
      )}

      {(loadError || optionsError || actionError) && (
        <div role="alert" className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive">
          <span>{loadError || optionsError || actionError}</span>
          <Button size="sm" variant="outline" onClick={() => { setActionError(null); void load(); void loadOptions(); }}>重试</Button>
        </div>
      )}

      {loading ? (
        <div className="flex justify-center py-12"><Spinner /></div>
      ) : (
        <div className="overflow-x-auto rounded-lg border">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b bg-muted/50">
                <th className="p-3 text-left">应用名称</th>
                <th className="p-3 text-left">状态</th>
                <th className="p-3 text-left">认证方式</th>
                <th className="p-3 text-left">授权看板</th>
                <th className="p-3 text-left">绑定角色</th>
                <th className="p-3 text-left">每分钟限流</th>
                <th className="p-3 text-left">最近使用</th>
                {canManage && <th className="p-3 text-left">操作</th>}
              </tr>
            </thead>
            <tbody>
              {apps.map(app => {
                const ids = dashboardIdsOf(app);
                const names = ids.map(id => dashboardNameOf(id, dashboards));
                return (
                  <tr key={app.id} className="border-b hover:bg-muted/30">
                    <td className="p-3">
                      <div className="font-medium">{app.name}</div>
                      {app.description && <div className="mt-0.5 text-xs text-muted-foreground">{app.description}</div>}
                      <div className="mt-0.5 text-xs text-muted-foreground">API 数据集 {datasetIdsOf(app).length} 个</div>
                    </td>
                    <td className="p-3">
                      <Badge variant={app.status === 'active' ? 'default' : 'secondary'}>
                        {app.status === 'active' ? '启用中' : '已停用'}
                      </Badge>
                    </td>
                    <td className="p-3 text-xs">
                      <Badge variant={app.auth_mode === 'hmac' ? 'default' : 'outline'}>
                        {app.auth_mode === 'hmac' ? AUTH_MODE_LABELS.hmac : AUTH_MODE_LABELS.key_legacy}
                      </Badge>
                      {app.app_key_id && (
                        <div className="mt-1 font-mono text-[11px] text-muted-foreground" title={app.app_key_id}>{app.app_key_id}</div>
                      )}
                    </td>
                    <td className="max-w-[260px] p-3 text-xs" title={names.join('、')}>
                      {names.length === 0 ? <span className="text-muted-foreground">未配置</span> : (
                        <div className="flex flex-wrap gap-1">
                          {names.slice(0, 3).map((n, i) => <Badge key={i} variant="outline">{n}</Badge>)}
                          {names.length > 3 && <Badge variant="secondary">等 {names.length} 个</Badge>}
                        </div>
                      )}
                    </td>
                    <td className="p-3 text-xs">
                      {app.bound_role_id ? (app.bound_role_name
                        ? `${app.bound_role_name}${app.bound_role_inactive ? '（已停用或已删除）' : ''}`
                        : '角色已删除或已停用') : <span className="text-muted-foreground">未绑定</span>}
                    </td>
                    <td className="p-3 text-xs">{app.rate_limit_per_min || app.rate_limit || 60} 次/分</td>
                    <td className="p-3 text-xs text-muted-foreground">{formatDateTime(app.last_used_at)}</td>
                    {canManage && (
                      <td className="p-3">
                        <div className="flex items-center gap-1">
                          <Button variant="ghost" size="sm" onClick={() => openEdit(app)}><Edit className="mr-1 h-3.5 w-3.5" />编辑</Button>
                          <Button variant="ghost" size="sm" onClick={() => { setActionError(null); setRotateTarget(app); }}><Key className="mr-1 h-3.5 w-3.5" />轮换密钥</Button>
                          <Button variant="ghost" size="sm" className="text-destructive" onClick={() => { setActionError(null); setDeleteTarget(app); }}><Trash2 className="h-3.5 w-3.5" /></Button>
                        </div>
                      </td>
                    )}
                  </tr>
                );
              })}
              {apps.length === 0 && (
                <tr><td colSpan={canManage ? 8 : 7} className="p-8 text-center text-muted-foreground">暂无集成应用</td></tr>
              )}
            </tbody>
          </table>
        </div>
      )}

      <PaginationBar
        page={page}
        pageSize={pageSize}
        total={total}
        busy={loading}
        onChange={(p) => setPage(p)}
        onPageSizeChange={(n) => { setPageSize(n); setPage(1); }}
      />

      <Dialog open={editOpen} onOpenChange={(o) => { if (!saving) setEditOpen(o); }}>
        <DialogContent className="max-w-xl max-h-[85vh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>{editingId == null ? '新建嵌入应用' : '编辑嵌入应用'}</DialogTitle>
            <DialogDescription>App Key / App Secret 只在生成或轮换成功时展示一次，平台仅保存哈希或加密密文。</DialogDescription>
          </DialogHeader>
          <div className="space-y-4">
            <div className="space-y-1.5">
              <Label>应用名称 *</Label>
              <Input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} placeholder="如：集团经营分析门户" />
            </div>
            <div className="space-y-1.5">
              <Label>描述</Label>
              <Input value={form.description} onChange={(e) => setForm({ ...form, description: e.target.value })} placeholder="接入系统与用途说明" />
            </div>
            <div className="space-y-1.5">
              <Label>允许嵌入的看板</Label>
              <EmbedMultiSelect
                options={dashSelectOptions}
                selected={form.dashboards}
                onChange={(vals) => setForm({ ...form, dashboards: vals })}
              />
            </div>
            <div className="space-y-1.5 min-w-0">
              <Label>允许 API 调用的数据集（不嵌 iframe 直接取数）</Label>
              <EmbedMultiSelect
                options={dsSelectOptions}
                selected={form.datasets}
                onChange={(vals) => setForm({ ...form, datasets: vals })}
                placeholder="从数据集清单中选择允许 API 查询的数据集"
                emptyLabel={DELETED_DATASET_LABEL}
                itemNoun="数据集"
                searchPlaceholder="搜索数据集名称或描述"
              />
              <p className="text-xs text-muted-foreground">默认不选 = 不允许该应用通过 API 查任何数据集；查询仍按绑定角色的数据权限与脱敏规则出数。</p>
            </div>
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              <div className="space-y-1.5">
                <Label>绑定角色（决定数据权限与脱敏）</Label>
                <SearchSelect
                  value={form.bound_role}
                  onValueChange={(v) => setForm({ ...form, bound_role: v })}
                  options={boundOptions}
                  ariaLabel="绑定角色"
                  placeholder="选择绑定角色"
                />
              </div>
              <div className="space-y-1.5">
                <Label>每分钟限流（次）</Label>
                <Input type="number" min={1} max={100000} value={form.rate_limit} onChange={(e) => setForm({ ...form, rate_limit: e.target.value })} />
              </div>
            </div>
            <div className="space-y-1.5">
              <Label>认证模式</Label>
              <select
                aria-label="认证模式"
                className="h-9 w-full rounded-md border bg-background px-3 text-sm"
                value={form.auth_mode}
                onChange={(e) => setForm({ ...form, auth_mode: e.target.value as EmbedAuthMode })}
              >
                <option value="hmac">后端签名（HMAC-SHA256 换受限 EdDSA 令牌，推荐）</option>
                <option value="key_legacy">裸 App Key 换 token（兼容旧模式）</option>
              </select>
              <p className="text-xs text-muted-foreground">
                {form.auth_mode === 'hmac'
                  ? '集成方后端用 App Secret 签名调 /api/embed/auth/token 换短期令牌（不发 refresh token，可限定本次看板/数据集/锁定参数）；关闭裸 App Key 换 token 与普通 refresh 续期。身份恒为上方绑定角色，只能在授权范围内收窄。'
                  : '凭裸 App Key 调 /api/embed/auth/verify 换 token 并可 refresh 续期。App Key 泄露即可换取全量授权看板令牌，建议仅可信后端过渡使用。'}
              </p>
            </div>
            <div className="space-y-1.5">
              <Label>应用状态</Label>
              <select
                className="h-9 w-full rounded-md border bg-background px-3 text-sm"
                value={form.status}
                onChange={(e) => setForm({ ...form, status: e.target.value as 'active' | 'disabled' })}
              >
                <option value="active">启用中</option>
                <option value="disabled">已停用</option>
              </select>
            </div>
            {formError && <p role="alert" className="text-sm text-destructive">{formError}</p>}
          </div>
          <DialogFooter>
            <Button variant="outline" disabled={saving} onClick={() => setEditOpen(false)}>取消</Button>
            <Button disabled={saving} onClick={() => void saveForm()}>{saving ? '保存中…' : '保存'}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={!!secret} onOpenChange={(o) => { if (!o) { setSecret(null); setCopied(''); } }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{secret?.appSecret ? '请立即保存 App Key ID 与 App Secret' : '请立即保存 App Key'}</DialogTitle>
            <DialogDescription>应用「{secret?.appName}」的密钥仅显示这一次，关闭后平台无法找回（仅可轮换）。</DialogDescription>
          </DialogHeader>
          {secret?.appKeyId && (
            <div className="space-y-1.5">
              <p className="text-xs font-medium">App Key ID（非敏感标识，放在请求头 X-App-Key-Id）</p>
              <div className="flex items-center gap-2 rounded-md border bg-muted/50 p-3">
                <code className="flex-1 break-all text-sm" data-testid="one-time-app-key-id">{secret.appKeyId}</code>
                <Button size="sm" variant="outline" onClick={() => void copyText(secret.appKeyId || '', 'kid')}>
                  {copied === 'kid' ? <Check className="mr-1 h-4 w-4" /> : <Copy className="mr-1 h-4 w-4" />}{copied === 'kid' ? '已复制' : '复制'}
                </Button>
              </div>
            </div>
          )}
          {secret?.appSecret ? (
            <div className="space-y-1.5">
              <p className="text-xs font-medium">App Secret（HMAC 签名密钥，仅放集成方后端）</p>
              <div className="flex items-center gap-2 rounded-md border bg-muted/50 p-3">
                <code className="flex-1 break-all text-sm" data-testid="one-time-app-secret">{secret.appSecret}</code>
                <Button size="sm" variant="outline" onClick={() => void copyText(secret.appSecret || '', 'secret')}>
                  {copied === 'secret' ? <Check className="mr-1 h-4 w-4" /> : <Copy className="mr-1 h-4 w-4" />}{copied === 'secret' ? '已复制' : '复制'}
                </Button>
              </div>
            </div>
          ) : (
            <div className="flex items-center gap-2 rounded-md border bg-muted/50 p-3">
              <code className="flex-1 break-all text-sm" data-testid="one-time-app-key">{secret?.apiKey}</code>
              <Button size="sm" variant="outline" onClick={() => void copyText(secret?.apiKey || '', 'key')}>
                {copied === 'key' ? <Check className="mr-1 h-4 w-4" /> : <Copy className="mr-1 h-4 w-4" />}{copied === 'key' ? '已复制' : '复制'}
              </Button>
            </div>
          )}
          <p className="text-xs text-muted-foreground">
            {secret?.appSecret
              ? '安全提示：App Secret 绝不可放进浏览器、App 或 WebView URL；只能在集成方后端用于 HMAC 请求签名换取受限令牌。'
              : '安全提示：App Key 只能放在宿主系统后端调用 /api/embed/auth/verify，切勿放进浏览器或 WebView URL。'}
          </p>
          <DialogFooter>
            <Button onClick={() => { setSecret(null); setCopied(''); }}>我已妥善保存</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={!!rotateTarget} onOpenChange={(o) => { if (!o && !busyAction) setRotateTarget(null); }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>轮换应用密钥</DialogTitle>
            <DialogDescription>
              {rotateTarget?.auth_mode === 'hmac'
                ? `确认轮换「${rotateTarget?.name}」的 App Secret？轮换后旧 Secret 立即无法通过 HMAC 验签，集成方后端需同步更新（已签发令牌到期自然失效）。`
                : `确认轮换「${rotateTarget?.name}」的 App Key？轮换后旧密钥立即失效，宿主后端需同步更新。`}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" disabled={busyAction} onClick={() => setRotateTarget(null)}>取消</Button>
            <Button disabled={busyAction} onClick={() => void doRotate()}>{busyAction ? '处理中…' : '确认轮换'}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={!!deleteTarget} onOpenChange={(o) => { if (!o && !busyAction) setDeleteTarget(null); }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>删除集成应用</DialogTitle>
            <DialogDescription>确认删除「{deleteTarget?.name}」？删除后该应用的密钥与嵌入令牌将全部失效。</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" disabled={busyAction} onClick={() => setDeleteTarget(null)}>取消</Button>
            <Button variant="destructive" disabled={busyAction} onClick={() => void doDelete()}>{busyAction ? '处理中…' : '确认删除'}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

