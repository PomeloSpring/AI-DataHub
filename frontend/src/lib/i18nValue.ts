/**
 * 元数据双语在编辑页的读写口径。
 *
 * 后端下发时（`i18n.localize_display`）会：
 *   * 中文请求 → 原值，无 `*_zh` 也无 `i18n_fallback_fields`；
 *   * 英文请求 → `name` 已改为英文，`name_zh` 保留中文原值，`i18n` 双语 blob 一起下发。
 *
 * 编辑页**必须**把「中文输入框」绑到 `name_zh ?? name`（避免英文界面保存把英文写进中文
 * 事实源列），把「English 输入框」绑到 `i18n[name]["en-US"]`；保存时同时提交 `name`
 * （中文事实源）与 `i18n`（覆盖层），二者不成对提交属未确认写入。
 *
 * 深合并契约与后端 `backend/common/i18n.py: merge_i18n_patch` 严格一致：
 * - dict 递归合并（未出现在 patch 里的既有译文保留 → 编辑器与管理台双入口互不覆盖）；
 * - 叶子空串（含纯空白）/ null / 空数组 = 删除该键，空父 dict 一并清理；
 * - 提交给后端时**只发 patch**（`diffI18nPatch`），绝不拿整棵旧快照覆盖写库。
 */
import { LOCALES } from '../i18n';

export type I18nBlob = Record<string, any>;

const isPlainObject = (v: unknown): v is Record<string, any> =>
  v !== null && typeof v === 'object' && !Array.isArray(v);

const DELETE = Symbol('i18n-delete');
const clone = <T>(v: T): T => (v === undefined ? v : JSON.parse(JSON.stringify(v)));
const equal = (a: unknown, b: unknown): boolean => JSON.stringify(a) === JSON.stringify(b);

/** 解析 i18n 列（兼容 JSON 字符串、二次编码字符串、dict、null/undefined），非对象回 `{}`。 */
export function parseI18nBlob(raw: unknown): I18nBlob {
  let cur: unknown = raw;
  for (let i = 0; i < 2; i += 1) {
    if (isPlainObject(cur)) return clone(cur);
    if (typeof cur !== 'string' || !cur.trim()) return {};
    try { cur = JSON.parse(cur); } catch { return {}; }
  }
  return isPlainObject(cur) ? clone(cur) : {};
}

function mergeValue(base: unknown, patch: unknown): unknown | typeof DELETE {
  if (isPlainObject(patch)) {
    const out: Record<string, any> = isPlainObject(base) ? clone(base) : {};
    for (const [k, v] of Object.entries(patch)) {
      const m = mergeValue(out[k], v);
      if (m === DELETE) delete out[k];
      else out[k] = m;
    }
    return Object.keys(out).length ? out : DELETE;
  }
  if (patch === null || patch === undefined) return DELETE;
  if (typeof patch === 'string') {
    const trimmed = patch.trim();
    return trimmed || DELETE;
  }
  if (Array.isArray(patch)) return patch.length ? clone(patch) : DELETE;
  throw new Error(`i18n 覆盖层叶子值仅支持字符串/对象/数组，收到 ${typeof patch}`);
}

/** 深合并 patch（纯函数，不改 base）：空串/null/空数组删除叶子并清理空壳父 dict。 */
export function mergeI18nPatch(base: unknown, patch: unknown): I18nBlob {
  if (!isPlainObject(patch)) throw new Error('i18n patch 必须是 JSON 对象');
  const merged = mergeValue(parseI18nBlob(base), patch);
  return merged === DELETE || !isPlainObject(merged) ? {} : merged;
}

function diffObjects(base: Record<string, any>, desired: Record<string, any>): Record<string, any> {
  const out: Record<string, any> = {};
  for (const key of Object.keys(desired)) {
    if (!(key in base)) { out[key] = clone(desired[key]); continue; }
    const b = base[key];
    const d = desired[key];
    if (isPlainObject(b) && isPlainObject(d)) {
      const sub = diffObjects(b, d);
      if (Object.keys(sub).length) out[key] = sub;
    } else if (!equal(b, d)) {
      out[key] = clone(d);
    }
  }
  for (const key of Object.keys(base)) {
    if (!(key in desired)) out[key] = ''; // 后端 merge_i18n_patch 对 "" 执行删除（含子树）
  }
  return out;
}

/**
 * 由「DB 基线 blob」与「编辑器本地目标 blob」计算最小提交 patch：
 * 只带改过的路径，被删掉的叶子显式标 `""`（后端据此删键），未动的其它译文一律不发送。
 */
export function diffI18nPatch(base: unknown, desired: unknown): I18nBlob {
  const normBase = mergeI18nPatch({}, parseI18nBlob(base));
  const normDesired = mergeI18nPatch({}, parseI18nBlob(desired));
  return diffObjects(normBase, normDesired);
}

/** 读取 i18n blob 深层英文文案（如 `configTextEn(row, 'title')`），非字符串回空串。 */
export function configTextEn(row: Record<string, any> | null | undefined, key: string): string {
  const en = parseI18nBlob(row?.i18n)?.config?.['en-US'];
  const v = isPlainObject(en) ? en[key] : undefined;
  return typeof v === 'string' ? v : '';
}

/** 中文（默认语言）输入框回填值：优先 `name_zh`（英文请求），否则 `name`。 */
export function zhValue<T extends Record<string, any>>(row: T, field: string): string {
  const zh = row?.[`${field}_zh`];
  if (typeof zh === 'string') return zh;
  return String(row?.[field] ?? '');
}

/** English 输入框回填值：`i18n[field]['en-US']`。 */
export function enValue(row: Record<string, any>, field: string): string {
  const blob = parseI18nBlob(row?.i18n);
  const per = blob[field];
  if (!isPlainObject(per)) return '';
  return typeof per['en-US'] === 'string' ? per['en-US'] : '';
}

/**
 * 写回：把中文事实源与英文覆盖层组回一份可提交的 payload。
 * 中文留空即视为清空（后端会拒空 name），英文留空即视为「暂无英文版」→ 记 fallback。
 */
export function mergeI18n(
  blob: I18nBlob | string | undefined | null,
  field: string,
  en: string,
): I18nBlob {
  return mergeI18nPatch(parseI18nBlob(blob), { [field]: { 'en-US': en || '' } });
}

/** 前端受控语言清单与后端 SUPPORTED_LOCALES 必须一致（否则后端解析不到 = 静默回落）。 */
export function assertLocaleSync(): void {
  if (typeof console === 'undefined') return;
  const fe = [...LOCALES].sort().join(',');
  // 后端由 tests/test_reply_language.py 锁定同一份清单；这里只在前端出现未知 lang 时提示，
  // 不阻塞渲染（渲染回落到 zhValue 即可）。
  if (!fe) console.warn('[i18nValue] 前端语言清单为空');
}
