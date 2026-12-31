import { useCallback, useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Ban, Copy, KeyRound, Plus, RefreshCw, Trash2 } from 'lucide-react';
import client from '@/api/client';
import { toast } from '@/lib/toast';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { SearchSelect } from '@/components/ui/search-select';
import {
  Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/ui/dialog';
import {
  Table, TableBody, TableCell, TableHead, TableHeader, TableRow,
} from '@/components/ui/table';
import { useHasPerm } from '@/stores/permissionStore';

/**
 * 对外 MCP 网关的访问令牌（PAT）管理面板，挂在「MCP 服务」页（菜单 system:mcp）。
 *
 * 显隐口径：按权限码 `mcp:token`（**不是**菜单 key）—— 同一菜单下持不同码的人
 * 看到的动作不同；无码者整块不渲染，也**不发请求**（不白跑 403）。
 *
 * 展示口径：用户 / 工作空间 / AS-BOT 一律显示后端随行给的 name，id 只放 title 供排查；
 * 录入一律从资源清单里选（SearchSelect），不手输 id（ui-resource-display §1/§2）。
 *
 * 能力口径：网关给「查询 + 建设」—— 语义检索/查询、元数据/本体/血缘、受治理只读 SQL
 * （check_sql 预检 → execute_sql 执行，与 Chat 同一条治理链），以及授权范围内的
 * 本体 / 指标 / 维度 / 知识 / 看板建设；不提供会话工作区与个人记忆。能不能写**不
 * 由令牌档位决定**（网关不设范围档位，`tool_scope` 是历史遗留列），全看所绑身份的角色权限码
 * 与 AS-BOT 授权，因此签发表单**不提供范围选项**、清单也**不显示「只读/读写」列** —— 那会把
 * 真实授权面说成一枚固定档位（空承诺）。实际能力面以「预览可调用工具」的结果为准。
 */

interface TokenRow {
  id: number;
  name: string;
  token_prefix: string;
  user_id: number;
  user_name: string;
  workspace_id: number;
  workspace_name: string;
  as_bot_key: string;
  as_bot_name: string;
  effective_status: string;
  expires_at: string;
  last_used_at: string;
  created_at: string;
  created_by: number;
  created_by_name: string;
}

interface OptionUser {
  id: number;
  name: string;
  /** 登录名：只参与搜索匹配，不展示（展示一律 name 优先） */
  username: string;
  role: string;
  /** 可读角色名（adh_roles.display_name）；角色行缺失时后端回退内部名 */
  role_name: string;
  status: string;
}
interface OptionWorkspace { id: number; name: string; owner_id: number; owner_name: string }
/** `grant_source`：role = 角色绑定（可作「按角色默认」），extra = 额外授权（仅显式可选）。 */
interface OptionBot { as_bot_key: string; name: string; grant_source: string }
interface UnavailableBot { as_bot_key: string; name: string; reason: string }

interface PreviewResult {
  as_bot_key: string;
  as_bot_name?: string;
  union_as_bots?: Array<{ as_bot_key: string; name: string; grant_source?: string }>;
  knowledge_base_names?: string[];
  user_role: string;
  site_labels: string[];
  tools: Array<{ name: string; description?: string }>;
  not_exposed: Array<{ name: string; reason: string }>;
  unavailable_tools: Array<{ name: string; reason: string }>;
}

/** AS-BOT 留空 = 按角色默认绑定；SearchSelect 用哨兵值承载「空选项」。 */
const AS_BOT_DEFAULT = '__role_default__';
const EXPIRY_CHOICES: Array<{ value: string; key: string }> = [
  { value: '30', key: 'k_9401eee769' },
  { value: '90', key: 'k_3bf6f8e1f1' },
  { value: '365', key: 'k_496a7c3050' },
  { value: 'never', key: 'k_0070ca2601' },
];
const EMPTY_FORM = {
  name: '', userId: '', workspaceId: '', asBotKey: AS_BOT_DEFAULT, expires: '90',
};

const detailOf = (err: unknown): string => {
  const anyErr = err as { response?: { data?: { detail?: unknown } }; message?: string };
  const detail = anyErr?.response?.data?.detail;
  if (typeof detail === 'string' && detail) return detail;
  return anyErr?.message || '';
};

export default function McpTokensPanel() {
  const { t } = useTranslation('ui');
  const canManage = useHasPerm('mcp:token');

  const [tokens, setTokens] = useState<TokenRow[]>([]);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState('');
  const [users, setUsers] = useState<OptionUser[]>([]);
  const [workspaces, setWorkspaces] = useState<OptionWorkspace[]>([]);
  const [bots, setBots] = useState<OptionBot[]>([]);
  const [unavailableBots, setUnavailableBots] = useState<UnavailableBot[]>([]);
  const [roleDefaultAvailable, setRoleDefaultAvailable] = useState(false);
  const [botsLoading, setBotsLoading] = useState(false);
  const [botsError, setBotsError] = useState('');
  const [optionsError, setOptionsError] = useState('');
  const [formOpen, setFormOpen] = useState(false);
  const [form, setForm] = useState({ ...EMPTY_FORM });
  const [preview, setPreview] = useState<PreviewResult | null>(null);
  const [previewError, setPreviewError] = useState('');
  const [previewing, setPreviewing] = useState(false);
  const [issuing, setIssuing] = useState(false);
  const [issued, setIssued] = useState<{ name: string; token: string } | null>(null);

  const loadTokens = useCallback(async () => {
    setLoading(true);
    setLoadError('');
    try {
      const { data } = await client.get('/admin/mcp-tokens');
      setTokens(Array.isArray(data?.items) ? data.items : []);
    } catch (err) {
      // 加载失败必须显式可见 + 可重试，不得伪装成「暂无令牌」
      setLoadError(`${t('k_720c5add78')}${detailOf(err) ? `：${detailOf(err)}` : ''}`);
    } finally {
      setLoading(false);
    }
  }, [t]);

  const loadOptions = useCallback(async () => {
    setOptionsError('');
    try {
      const { data } = await client.get('/admin/mcp-tokens/options');
      setUsers(Array.isArray(data?.users) ? data.users : []);
      setWorkspaces(Array.isArray(data?.workspaces) ? data.workspaces : []);
    } catch (err) {
      setUsers([]);
      setWorkspaces([]);
      setOptionsError(`${t('k_c9e47579d4')}${detailOf(err) ? `：${detailOf(err)}` : ''}`);
    }
  }, [t]);

  // AS-BOT 候选按**所选用户**收窄（角色绑定 + 额外授权），不列全库 active 清单：令牌身份是
  // 「用户 + 工作空间 + AS-BOT」，选了用户不可达的 bot 只会签出一枚签发时就被拒的令牌 ——
  // 把配置缺口推迟到外部客户端首次连接才暴露（no-silent-degradation）。候选随用户变化重拉，
  // 角色与工作空间无关（后端口径），所以换空间不必重拉。
  const loadBots = useCallback(async (userId: string) => {
    // 先清空：不能让上一个用户的候选在请求在途时接着可选（那会签出别人能力的令牌）。
    setBotsError('');
    setBots([]);
    setUnavailableBots([]);
    setRoleDefaultAvailable(false);
    setBotsLoading(true);
    try {
      const { data } = await client.get('/admin/mcp-tokens/options/as-bots', {
        params: { user_id: Number(userId) },
      });
      setBots(Array.isArray(data?.as_bots) ? data.as_bots : []);
      setUnavailableBots(Array.isArray(data?.unavailable) ? data.unavailable : []);
      setRoleDefaultAvailable(data?.role_default_available === true);
    } catch (err) {
      // 失败不得伪装成「该用户没有可用的 AS-BOT」（那是把故障说成配置事实）
      setBotsError(`${t('k_c9e47579d4')}${detailOf(err) ? `：${detailOf(err)}` : ''}`);
    } finally {
      setBotsLoading(false);
    }
  }, [t]);

  useEffect(() => {
    if (!canManage) return;
    void loadTokens();
    void loadOptions();
  }, [canManage, loadTokens, loadOptions]);

  const userOptions = useMemo(() => users.map((u) => ({
    value: String(u.id),
    label: u.name || t('k_1622dc9b6b'),
    description: `${u.role_name || u.role}${u.status === 'active' ? '' : ` · ${t('k_6c7dcbb73a')}`}`,
    // 登录名 / 角色内部名只参与搜索、不展示：展示一律 name 优先（ui-resource-display §1），
    // 但只拿 name 的话 display_name 会顶掉 username，管理员按登录名就搜不到人
    // （实测：搜 wuzhiwei 找不到伍志伟）；角色同理，搜「数据工程师」/「dataEngine」都要命中。
    keywords: [u.username, u.role, u.role_name].filter(Boolean).join(' '),
  })), [users, t]);

  // 工作空间只列所选用户名下的：网关侧 authorize_workspace 对非 admin 只放行属主，
  // 把选不中的空间放进来只会让人签出一枚调不通的令牌。
  // 已知收窄（不扩权、但功能不可达）：后端对 admin 身份是放行任意空间的，这里对 admin
  // 也只列名下空间，也不提供「全局（workspace_id=0）」候选。要放开需后端按
  // authorize_workspace 口径给出该用户可用空间清单，前端不自行判定角色（不造第二套裁决）。
  const workspaceOptions = useMemo(() => workspaces
    .filter((w) => String(w.owner_id) === form.userId)
    .map((w) => ({ value: String(w.id), label: w.name, description: w.owner_name })),
  [workspaces, form.userId]);

  // 「按角色默认」在存在任一可达 AS-BOT 时给：MCP 能力面取角色可达 bot 并集，不再被单 bot 收窄。
  const botOptions = useMemo(() => [
    ...(roleDefaultAvailable ? [{ value: AS_BOT_DEFAULT, label: t('k_42d81abbeb') }] : []),
    ...bots.map((b) => ({ value: b.as_bot_key, label: b.name || b.as_bot_key })),
  ], [bots, roleDefaultAvailable, t]);

  const resetPreview = () => { setPreview(null); setPreviewError(''); };

  const openForm = () => {
    setForm({ ...EMPTY_FORM });
    resetPreview();
    // 候选与不可用项随用户而来：重开表单时一并清掉，不能把上一个用户的清单接着摆
    setBots([]);
    setUnavailableBots([]);
    setRoleDefaultAvailable(false);
    setBotsError('');
    setFormOpen(true);
  };

  const closeForm = () => {
    setFormOpen(false);
    resetPreview();
  };

  const identityPayload = () => ({
    user_id: Number(form.userId),
    workspace_id: Number(form.workspaceId),
    as_bot_key: form.asBotKey === AS_BOT_DEFAULT ? '' : form.asBotKey,
    // 不传 tool_scope：网关不设范围档位，后端对多余字段 `extra="forbid"`（传了会 422）。
  });

  const runPreview = async () => {
    if (!form.userId || !form.workspaceId) { toast.error(t('k_dd22ce12b6')); return; }
    setPreviewing(true);
    resetPreview();
    try {
      const { data } = await client.post('/admin/mcp-tokens/preview', identityPayload());
      setPreview({
        as_bot_key: data?.as_bot_key || '',
        as_bot_name: data?.as_bot_name || '',
        union_as_bots: Array.isArray(data?.union_as_bots) ? data.union_as_bots : [],
        knowledge_base_names: Array.isArray(data?.knowledge_base_names) ? data.knowledge_base_names : [],
        user_role: data?.user_role || '',
        site_labels: Array.isArray(data?.site_labels) ? data.site_labels : [],
        tools: Array.isArray(data?.tools) ? data.tools : [],
        not_exposed: Array.isArray(data?.not_exposed) ? data.not_exposed : [],
        unavailable_tools: Array.isArray(data?.unavailable_tools) ? data.unavailable_tools : [],
      });
    } catch (err) {
      setPreviewError(`${t('k_6a3a5ef00d')}${detailOf(err) ? `：${detailOf(err)}` : ''}`);
    } finally {
      setPreviewing(false);
    }
  };

  const issue = async () => {
    if (!form.name.trim()) { toast.error(t('k_16861ac2cd')); return; }
    if (!form.userId || !form.workspaceId) { toast.error(t('k_dd22ce12b6')); return; }
    setIssuing(true);
    try {
      const { data } = await client.post('/admin/mcp-tokens', {
        name: form.name.trim(),
        ...identityPayload(),
        expires_in_days: form.expires === 'never' ? null : Number(form.expires),
      });
      setIssued({ name: data?.name || form.name.trim(), token: String(data?.token || '') });
      closeForm();
      await loadTokens();
    } catch (err) {
      toast.error(`${t('k_47df3ce4f2')}${detailOf(err) ? `：${detailOf(err)}` : ''}`);
    } finally {
      setIssuing(false);
    }
  };

  const revoke = async (row: TokenRow) => {
    if (!window.confirm(t('k_eb0d5d6ea3', { p0: row.name }))) return;
    try {
      await client.delete(`/admin/mcp-tokens/${row.id}`);
      toast.success(t('k_f75e75ed57'));
      await loadTokens();
    } catch (err) {
      toast.error(`${t('k_7669f4021c')}${detailOf(err) ? `：${detailOf(err)}` : ''}`);
    }
  };

  // 删除只对已失效（已吊销 / 已过期）的令牌开放：仍可用的必须先吊销，后端 400 显式拒。
  const remove = async (row: TokenRow) => {
    if (!window.confirm(t('k_8ee03a36bc', { p0: row.name }))) return;
    try {
      await client.delete(`/admin/mcp-tokens/${row.id}/permanent`);
      toast.success(t('k_9a7960b26d'));
      await loadTokens();
    } catch (err) {
      toast.error(`${t('k_acf0664a54')}${detailOf(err) ? `：${detailOf(err)}` : ''}`);
    }
  };

  const copyToken = async () => {
    if (!issued) return;
    try {
      await navigator.clipboard.writeText(issued.token);
      toast.success(t('k_4fb42e6eb1'));
    } catch (err) {
      toast.error(detailOf(err) || t('k_1622dc9b6b'));
    }
  };

  if (!canManage) return null;

  const statusBadge = (row: TokenRow) => {
    if (row.effective_status === 'revoked') return <Badge variant="destructive">{t('k_7fdb5ab387')}</Badge>;
    if (row.effective_status === 'expired') return <Badge variant="outline">{t('k_5d1e9a7c4d')}</Badge>;
    return <Badge>{t('k_ad385d382a')}</Badge>;
  };

  return (
    <section className="border border-border rounded-xl p-4 space-y-3" aria-label={t('k_fe5d2bcf3e')}>
      <div className="flex items-start justify-between gap-3">
        <div className="space-y-1">
          <h2 className="text-lg font-semibold flex items-center gap-2">
            <KeyRound className="h-4 w-4" />
            {t('k_fe5d2bcf3e')}
          </h2>
          <p className="text-xs text-muted-foreground max-w-3xl">{t('k_ff7cdd381b')}</p>
          <p className="text-xs font-mono text-muted-foreground break-all">
            {t('k_5c602717ea', { p0: typeof window === 'undefined' ? '' : window.location.origin })}
          </p>
        </div>
        <div className="flex gap-2 shrink-0">
          <Button size="sm" variant="outline" onClick={() => void loadTokens()} disabled={loading}>
            <RefreshCw className="h-4 w-4 mr-1" />
            {t('k_38108eaa1d')}
          </Button>
          <Button size="sm" onClick={openForm}>
            <Plus className="h-4 w-4 mr-1" />
            {t('k_484e835db7')}
          </Button>
        </div>
      </div>

      {loadError && (
        <div role="alert" className="flex items-center gap-2 text-sm text-destructive">
          <span>{loadError}</span>
          <Button size="sm" variant="outline" onClick={() => void loadTokens()}>{t('k_e2d53a6d3a')}</Button>
        </div>
      )}

      <div className="overflow-x-auto">
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>{t('k_9c5d49bda7')}</TableHead>
              <TableHead>{t('k_a4beee9b20')}</TableHead>
              <TableHead>{t('k_222d3d9693')}</TableHead>
              <TableHead>{t('k_1bf3defde7')}</TableHead>
              <TableHead>{t('k_1513dcccf1')}</TableHead>
              <TableHead>{t('k_62e951a692')}</TableHead>
              <TableHead>{t('k_222460c095')}</TableHead>
              <TableHead>{t('k_71265fc4cb')}</TableHead>
              <TableHead>{t('k_f5a823126d')}</TableHead>
              <TableHead>{t('k_4fb665e973')}</TableHead>
              <TableHead>{t('k_f3ea6d345e')}</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {tokens.map((row) => (
              <TableRow key={row.id}>
                <TableCell className="font-medium">{row.name}</TableCell>
                <TableCell className="font-mono text-xs" title={String(row.id)}>{row.token_prefix}…</TableCell>
                <TableCell title={String(row.user_id)}>{row.user_name || t('k_fb87dda93c')}</TableCell>
                <TableCell title={String(row.workspace_id)}>
                  {row.workspace_id ? (row.workspace_name || t('k_fb87dda93c')) : '—'}
                </TableCell>
                <TableCell title={row.as_bot_key}>
                  {row.as_bot_key ? (row.as_bot_name || t('k_fb87dda93c')) : t('k_42d81abbeb')}
                </TableCell>
                <TableCell>{statusBadge(row)}</TableCell>
                <TableCell className="text-xs">{row.expires_at || t('k_9554d6fb4a')}</TableCell>
                <TableCell className="text-xs">{row.last_used_at || t('k_0dcba4b674')}</TableCell>
                <TableCell title={String(row.created_by)}>
                  {row.created_by_name || t('k_fb87dda93c')}
                </TableCell>
                <TableCell className="text-xs">{row.created_at}</TableCell>
                <TableCell>
                  {row.effective_status === 'active' ? (
                    <Button size="sm" variant="ghost" onClick={() => void revoke(row)}>
                      <Ban className="h-4 w-4 mr-1" />
                      {t('k_8e3a7bd9af')}
                    </Button>
                  ) : (
                    <Button size="sm" variant="ghost" onClick={() => void remove(row)}>
                      <Trash2 className="h-4 w-4 mr-1" />
                      {t('k_3755f56f2f')}
                    </Button>
                  )}
                </TableCell>
              </TableRow>
            ))}
            {/* 加载失败时不得再渲染「暂无令牌」：那会把故障伪装成“没有数据” */}
            {!loading && !loadError && tokens.length === 0 && (
              <TableRow>
                <TableCell colSpan={11} className="text-center text-sm text-muted-foreground py-8">
                  {t('k_e4a1da5705')}
                </TableCell>
              </TableRow>
            )}
          </TableBody>
        </Table>
      </div>

      {/* 签发表单：资源一律从清单里选，不手输 id */}
      <Dialog open={formOpen} onOpenChange={(open) => { if (!open) closeForm(); }}>
        <DialogContent className="max-w-2xl">
          <DialogHeader>
            <DialogTitle>{t('k_484e835db7')}</DialogTitle>
          </DialogHeader>
          <div className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="mcp-token-name">{t('k_3a1176d75c')}</Label>
              <Input
                id="mcp-token-name"
                value={form.name}
                onChange={(e) => setForm((prev) => ({ ...prev, name: e.target.value }))}
                placeholder={t('k_5f8b463d9d')}
              />
            </div>
            <div className="space-y-1.5">
              <Label>{t('k_222d3d9693')}</Label>
              <SearchSelect
                value={form.userId}
                onValueChange={(v) => {
                  // 换用户 = 换身份：AS-BOT 候选与已选值一并重置，不能留着上一个用户的选项
                  setForm((prev) => ({ ...prev, userId: v, workspaceId: '', asBotKey: AS_BOT_DEFAULT }));
                  resetPreview();
                  void loadBots(v);
                }}
                options={userOptions}
                placeholder={t('k_412af8474e')}
                emptyText={t('k_1622dc9b6b')}
                error={optionsError}
                onRetry={() => void loadOptions()}
                ariaLabel={t('k_222d3d9693')}
              />
            </div>
            <div className="space-y-1.5">
              <Label>{t('k_1bf3defde7')}</Label>
              <SearchSelect
                value={form.workspaceId}
                onValueChange={(v) => { setForm((prev) => ({ ...prev, workspaceId: v })); resetPreview(); }}
                options={workspaceOptions}
                placeholder={t('k_8ed04ed015')}
                emptyText={t('k_b52d861636')}
                disabled={!form.userId}
                error={optionsError}
                onRetry={() => void loadOptions()}
                ariaLabel={t('k_1bf3defde7')}
              />
            </div>
            <div className="space-y-1.5">
              <Label>{t('k_1513dcccf1')}</Label>
              <SearchSelect
                // 哨兵值（按角色默认）只在候选里真有对应项时回显：候选未加载 / 加载失败 /
                // 该用户没有角色绑定项时一律显示占位文案，不把内部哨兵当名称渲染
                // （`ui-resource-display` §1：裸标识不得充当展示名）。
                value={botOptions.some((o) => o.value === form.asBotKey) ? form.asBotKey : ''}
                onValueChange={(v) => { setForm((prev) => ({ ...prev, asBotKey: v })); resetPreview(); }}
                options={botOptions}
                placeholder={t('k_d1f498565c')}
                emptyText={t('k_dc74b51461')}
                loading={botsLoading}
                disabled={!form.userId}
                error={botsError}
                onRetry={() => void loadBots(form.userId)}
                ariaLabel={t('k_1513dcccf1')}
              />
              {/* 已授权但配置不可用的 bot 单独列出：不进候选（选了必被拒签），也不静默消失 */}
              {unavailableBots.length > 0 && (
                <div className="space-y-1 pt-1">
                  <p className="text-xs text-destructive">{t('k_5d8edd775d')}</p>
                  {unavailableBots.map((b) => (
                    <p key={b.as_bot_key} className="text-xs text-muted-foreground">
                      {b.name || b.as_bot_key}：{b.reason}
                    </p>
                  ))}
                </div>
              )}
            </div>
            <p className="text-xs text-muted-foreground">{t('k_1adac5e268')}</p>
            <fieldset className="space-y-1.5">
              <legend className="text-sm font-medium">{t('k_222460c095')}</legend>
              <div className="flex flex-wrap gap-4">
                {EXPIRY_CHOICES.map((choice) => (
                  <label key={choice.value} className="flex items-center gap-2 text-sm cursor-pointer">
                    <input
                      type="radio"
                      name="mcp-token-expiry"
                      value={choice.value}
                      checked={form.expires === choice.value}
                      onChange={() => setForm((prev) => ({ ...prev, expires: choice.value }))}
                    />
                    {t(choice.key)}
                  </label>
                ))}
              </div>
            </fieldset>

            {previewError && <p role="alert" className="text-sm text-destructive">{previewError}</p>}
            {preview && (
              <div className="border rounded-md p-3 space-y-2 bg-muted/30">
                <p className="text-sm font-medium">{t('k_0c33eaabc4', { p0: preview.tools.length })}</p>
                <p className="text-xs text-muted-foreground">
                  {t('k_1513dcccf1')}：{preview.as_bot_name || preview.as_bot_key || t('k_42d81abbeb')} ·{' '}
                  {t('k_6b26695e4d')}：{preview.user_role || t('k_1622dc9b6b')}
                </p>
                {(preview.union_as_bots?.length ?? 0) > 0 && (
                  <p className="text-xs text-muted-foreground">
                    {t('k_bc737d4e')}：{(preview.union_as_bots || []).map((b) => b.name).filter(Boolean).join('、')}
                  </p>
                )}
                {(preview.knowledge_base_names?.length ?? 0) > 0 && (
                  <p className="text-xs text-muted-foreground">
                    {t('k_2a855f3f')}：{(preview.knowledge_base_names || []).join('、')}
                  </p>
                )}
                {preview.site_labels.length > 0 && (
                  <p className="text-xs text-muted-foreground">
                    {t('k_e59494c68a')}：{preview.site_labels.join('、')}
                  </p>
                )}
                <div className="max-h-40 overflow-y-auto text-xs space-y-1">
                  {preview.tools.map((tool) => (
                    <div key={tool.name}>
                      <span className="font-mono text-primary">{tool.name}</span>
                      {tool.description && <span className="ml-2 text-muted-foreground">{tool.description}</span>}
                    </div>
                  ))}
                </div>
                {preview.not_exposed.length > 0 && (
                  <div className="space-y-1">
                    <p className="text-xs font-medium">{t('k_c75ccc664f')}（{preview.not_exposed.length}）</p>
                    <div className="max-h-32 overflow-y-auto text-xs space-y-1">
                      {preview.not_exposed.map((item) => (
                        <div key={item.name}>
                          <span className="font-mono">{item.name}</span>
                          <span className="ml-2 text-muted-foreground">{item.reason}</span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}
                {preview.unavailable_tools.length > 0 && (
                  <div className="space-y-1">
                    <p className="text-xs font-medium">{t('k_3d7caf758b')}（{preview.unavailable_tools.length}）</p>
                    <div className="max-h-32 overflow-y-auto text-xs space-y-1">
                      {preview.unavailable_tools.map((item) => (
                        <div key={item.name}>
                          <span className="font-mono">{item.name}</span>
                          <span className="ml-2 text-muted-foreground">{item.reason}</span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>
          <DialogFooter>
            <Button size="sm" variant="ghost" onClick={closeForm}>{t('k_4d0b4688c7')}</Button>
            <Button size="sm" variant="outline" onClick={() => void runPreview()} disabled={previewing}>
              {t('k_14d2922eaf')}
            </Button>
            <Button size="sm" onClick={() => void issue()} disabled={issuing}>{t('k_e480114579')}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* 明文只此一次：关掉就再也看不到，库里只有哈希 */}
      <Dialog open={!!issued} onOpenChange={(open) => { if (!open) setIssued(null); }}>
        <DialogContent className="max-w-xl">
          <DialogHeader>
            <DialogTitle>{t('k_b76f2ed834')}</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-destructive">{t('k_7d8f78c07b')}</p>
          <div className="flex items-center gap-2">
            <code className="flex-1 break-all rounded bg-muted px-2 py-1 text-xs">{issued?.token}</code>
            <Button size="sm" variant="outline" onClick={() => void copyToken()}>
              <Copy className="h-4 w-4 mr-1" />
              {t('k_79d3abe929')}
            </Button>
          </div>
          <DialogFooter>
            <Button size="sm" onClick={() => setIssued(null)}>{t('k_781bd09238')}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </section>
  );
}
