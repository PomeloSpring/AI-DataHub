import i18n from '@/i18n';

/**
 * locale 感知的格式化层（多语言架构 §五）。
 * 一律在渲染期调用、不做模块级缓存——语言切换后随重渲染自然更新。
 * 本批触碰页面内的裸 toLocaleString()/硬编码 'zh' localeCompare 逐步收口到这里。
 */

const locale = (): string => i18n.language || 'zh-CN';

/** 日期（不含时间）：2026/11/14 */
export function formatDate(value: string | number | Date | null | undefined): string {
  if (value === null || value === undefined || value === '') return '-';
  const d = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(d.getTime())) return '-';
  return new Intl.DateTimeFormat(locale(), { year: 'numeric', month: '2-digit', day: '2-digit' }).format(d);
}

/** 日期 + 时间（到分钟）：2026/11/14 09:30 */
export function formatDateTime(value: string | number | Date | null | undefined): string {
  if (value === null || value === undefined || value === '') return '-';
  const d = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(d.getTime())) return '-';
  return new Intl.DateTimeFormat(locale(), {
    year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
  }).format(d);
}

/** 数字千分位；非法值回 '-'（不编造 0） */
export function formatNumber(value: number | null | undefined, options?: Intl.NumberFormatOptions): string {
  if (value === null || value === undefined || Number.isNaN(value)) return '-';
  return new Intl.NumberFormat(locale(), options).format(value);
}

/** 排序比较器：跟随当前语言（替代硬编码 'zh' 的 localeCompare） */
export function localeCompare(a: string, b: string): number {
  return a.localeCompare(b, locale());
}

/**
 * 本地时区的**无偏移** ISO 串（与后端下发的 DATETIME 串同构）。
 *
 * 后端把库里的 DATETIME 以 `isoformat()` 下发（不带时区偏移），前端按本地时区解析。
 * 乐观更新若写 `toISOString()`（UTC + `Z`），同一字段就混了两种解析口径 ——
 * 在浏览器时区 ≠ 服务器时区时，列表上会出现“刚聊完却显示几小时前”的自相矛盾。
 */
export function toLocalIso(value: Date = new Date()): string {
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${value.getFullYear()}-${pad(value.getMonth() + 1)}-${pad(value.getDate())}`
    + `T${pad(value.getHours())}:${pad(value.getMinutes())}:${pad(value.getSeconds())}`;
}