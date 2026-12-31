import type { SearchSelectOption } from '@/components/ui/search-select';

export type EmbedAuthMode = 'key_legacy' | 'hmac';

export const AUTH_MODE_LABELS: Record<EmbedAuthMode, string> = {
  hmac: '后端签名（HMAC + EdDSA）',
  key_legacy: '裸 App Key（旧模式）',
};

export interface EmbedApplication {
  id: number;
  name: string;
  description?: string;
  status: string;
  auth_mode?: EmbedAuthMode;
  app_key_id?: string | null;
  has_app_secret?: boolean;
  enable_chat?: boolean;
  allowed_dashboards: number[] | string[] | string | null;
  allowed_datasets?: number[] | string[] | string | null;
  allowed_tables?: string[] | string | null;
  rate_limit: number;
  rate_limit_per_min?: number | null;
  bound_role_id: number | null;
  bound_role_name?: string | null;
  bound_role_inactive?: boolean;
  last_used_at?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface DashboardOption {
  id: number;
  name: string;
  workspace_name?: string;
}

export interface DatasetOption {
  id: number;
  name: string;
  description?: string;
  visibility?: string;
}

export interface RoleOption {
  id: number;
  name: string;
  display_name: string;
  is_active?: boolean;
}

export const UNBOUND_ROLE = '__unbound__';
export const ALL_FILTER = '__all__';
export const DELETED_DASHBOARD_LABEL = '看板已删除或不在清单';
export const DELETED_DATASET_LABEL = '数据集已删除或不在清单';

function idListOf(rawInput: unknown): number[] {
  let raw: unknown = rawInput;
  if (raw == null) return [];
  if (typeof raw === 'string') {
    if (!raw.trim()) return [];
    try {
      raw = JSON.parse(raw);
    } catch {
      return [];
    }
  }
  if (!Array.isArray(raw)) return [];
  const out: number[] = [];
  for (const v of raw) {
    const n = typeof v === 'number' ? v : (typeof v === 'string' && /^\d+$/.test(v.trim()) ? Number(v) : NaN);
    if (Number.isInteger(n) && n > 0 && !out.includes(n)) out.push(n);
  }
  return out;
}

/** 归一 allowed_dashboards（后端现返回 number[]，兼容历史 JSON 字符串），只保留正整数。 */
export function dashboardIdsOf(app: Pick<EmbedApplication, 'allowed_dashboards'> | null | undefined): number[] {
  return idListOf(app?.allowed_dashboards);
}

/** 归一 allowed_datasets（API 数据集白名单），空/缺省 = 未授权任何数据集。 */
export function datasetIdsOf(app: Pick<EmbedApplication, 'allowed_datasets'> | null | undefined): number[] {
  return idListOf(app?.allowed_datasets);
}

export function dashboardNameOf(
  id: number,
  dashboardOptions: DashboardOption[],
): string {
  const found = dashboardOptions.find(d => d.id === id);
  return found?.name || DELETED_DASHBOARD_LABEL;
}

/** 绑定角色候选（不含「解绑」项）：仅启用中角色可选；已绑定角色若停用/删除，补可读名称项避免裸显 id。 */
export function roleOptionsOf(roles: RoleOption[], app?: EmbedApplication | null): SearchSelectOption[] {
  const active = roles.filter(r => r.is_active !== false);
  const opts: SearchSelectOption[] = active.map(r => ({
    value: String(r.id),
    label: r.display_name || r.name,
    description: (r.display_name || r.name) !== r.name ? `角色标识：${r.name}` : '',
  }));
  if (app?.bound_role_id && !active.some(r => r.id === app.bound_role_id)) {
    opts.unshift({
      value: String(app.bound_role_id),
      label: app.bound_role_name
        ? `${app.bound_role_name}（已停用或已删除）`
        : '角色已删除或已停用',
    });
  }
  return opts;
}

export function apiErrorDetail(err: unknown, fallback: string): string {
  const e = err as { response?: { data?: { detail?: unknown } }; message?: string } | null | undefined;
  const detail = e?.response?.data?.detail;
  if (typeof detail === 'string' && detail.trim()) return detail;
  return fallback;
}

export function formatDateTime(v?: string | null): string {
  if (!v) return '—';
  const d = new Date(v);
  return Number.isNaN(d.getTime()) ? String(v) : d.toLocaleString('zh-CN', { hour12: false });
}
