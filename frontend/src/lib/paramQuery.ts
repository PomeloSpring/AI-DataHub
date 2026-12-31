/**
 * 嵌入页 / 筛选栏共享的参数纯函数：
 *  - 下拉「全部」哨兵（Radix SelectItem 的 value 不允许空串）；
 *  - 逻辑窗口 `time_window` 的预设选择 ↔ 后端 param_plan 认的 `{days}` / `{start,end}` / `''`；
 *  - URL `?params=<urlencoded JSON>` 的解析与合并（坏 JSON 返回 {} 不抛错，写回保留其余 query）。
 */

export const ALL_PARAM_VALUE = '__all__';
export const DEFAULT_WINDOW_PRESET = '__default__';
export const CUSTOM_WINDOW_PRESET = 'custom';
export const PARAMS_QUERY_KEY = 'params';

export function toSelectParamValue(value: unknown): string {
  if (value === undefined || value === null || value === '' || value === ALL_PARAM_VALUE) return ALL_PARAM_VALUE;
  return String(value);
}

export function fromSelectParamValue(value: string): string {
  return value === ALL_PARAM_VALUE ? '' : value;
}

export interface WindowPresetOption {
  key: string;
  days: number;
  label: string;
}

export const TIME_WINDOW_PRESETS: WindowPresetOption[] = [
  { key: '7d', days: 7, label: '近 7 天' },
  { key: '30d', days: 30, label: '近 30 天' },
  { key: '90d', days: 90, label: '近 90 天' },
  { key: '180d', days: 180, label: '近 180 天' },
  { key: '365d', days: 365, label: '近 365 天' },
];

/** 当前窗口值在下拉中对应的预设 key：'' → 默认窗口；有起止日期 → 自定义；{days:n} → 对应天数档 */
export function presetKeyForWindow(value: unknown): string {
  if (value === undefined || value === null || value === '') return DEFAULT_WINDOW_PRESET;
  if (typeof value === 'string') {
    const s = value.trim();
    if (!s) return DEFAULT_WINDOW_PRESET;
    if (s.includes(',')) return CUSTOM_WINDOW_PRESET;
    const m = /^(\d+)d$/.exec(s);
    const n = m ? Number(m[1]) : /^\d+$/.test(s) ? Number(s) : NaN;
    if (Number.isFinite(n) && n > 0) {
      return TIME_WINDOW_PRESETS.find(p => p.days === n)?.key || `days:${n}`;
    }
    return CUSTOM_WINDOW_PRESET;
  }
  if (typeof value === 'object') {
    const obj = value as Record<string, unknown>;
    if (obj.start || obj.end) return CUSTOM_WINDOW_PRESET;
    const days = Number(obj.days);
    if (Number.isFinite(days) && days > 0) {
      return TIME_WINDOW_PRESETS.find(p => p.days === days)?.key || `days:${days}`;
    }
  }
  return DEFAULT_WINDOW_PRESET;
}

/**
 * 预设 key → 下发给 store / 后端的窗口值。
 * 'custom' 返回 undefined（调用方保留当前日期区间，不覆盖）；其余返回明确值。
 */
export function windowValueForPreset(key: string): any | undefined {
  if (key === DEFAULT_WINDOW_PRESET) return '';
  if (key === CUSTOM_WINDOW_PRESET) return undefined;
  const preset = TIME_WINDOW_PRESETS.find(p => p.key === key);
  if (preset) return { days: preset.days };
  const m = /^days:(\d+)$/.exec(key);
  if (m && Number(m[1]) > 0) return { days: Number(m[1]) };
  return undefined;
}

function isPlainObject(v: unknown): v is Record<string, unknown> {
  return !!v && typeof v === 'object' && !Array.isArray(v);
}

/** 从 location.search 读 `?params=<JSON>`；非法 JSON / 数组 / 标量一律回 {}（显式空对象，不抛错） */
export function parseParamsQuery(search: string, paramKey: string = PARAMS_QUERY_KEY): Record<string, any> {
  try {
    const usp = new URLSearchParams(search.startsWith('?') ? search.slice(1) : search);
    const raw = usp.get(paramKey);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return isPlainObject(parsed) ? parsed : {};
  } catch {
    return {};
  }
}

/**
 * 把参数增量 patch 合并进 URL query，返回带前导 `?` 的字符串（空 query 返回 ''）。
 * - `undefined` 删除该参数键；`''` 保留为 `""`（否则清空选择后会回跳数据集非空默认值）；
 * - 其余已有 query 参数原样保留。
 */
export function stringifyParamsQuery(
  currentSearch: string,
  patch: Record<string, unknown>,
  paramKey: string = PARAMS_QUERY_KEY,
): string {
  const usp = new URLSearchParams(currentSearch.startsWith('?') ? currentSearch.slice(1) : currentSearch);
  const next: Record<string, unknown> = { ...parseParamsQuery(currentSearch, paramKey) };
  for (const [k, v] of Object.entries(patch || {})) {
    if (v === undefined) delete next[k];
    else next[k] = v;
  }
  if (Object.keys(next).length) usp.set(paramKey, JSON.stringify(next));
  else usp.delete(paramKey);
  const qs = usp.toString();
  return qs ? `?${qs}` : '';
}
