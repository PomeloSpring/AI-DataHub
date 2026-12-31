import { useEffect, useMemo } from 'react';
import { isVisUsable } from '@/api/visLibrary';
import { sanitizeShell, themePackExact, type ThemePackShell } from '@/lib/dashboardDesign';
import { applyDocumentBrand } from '@/lib/brand';
import { useEffectiveTheme } from '@/stores/themeStore';
import { useVisLibrary } from './useVisLibrary';

/** #rgb / #rrggbb → CSS `H S% L%` 三元组（Tailwind `hsl(var(--x))` 消费口径；非 hex 原样返回） */
export function hexToHslTriple(hex: string): string {
  const m = /^#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/.exec(hex.trim());
  if (!m) return hex;
  const raw = m[1];
  const full = raw.length === 3 ? raw.split('').map(c => c + c).join('') : raw;
  const r = parseInt(full.slice(0, 2), 16) / 255;
  const g = parseInt(full.slice(2, 4), 16) / 255;
  const b = parseInt(full.slice(4, 6), 16) / 255;
  const max = Math.max(r, g, b), min = Math.min(r, g, b);
  const l = (max + min) / 2;
  const d = max - min;
  let h = 0, s = 0;
  if (d > 1e-9) {
    s = d / (1 - Math.abs(2 * l - 1));
    if (max === r) h = ((g - b) / d) % 6;
    else if (max === g) h = (b - r) / d + 2;
    else h = (r - g) / d + 4;
    h *= 60;
    if (h < 0) h += 360;
  }
  const round1 = (n: number) => Math.round(n * 10) / 10;
  return `${round1(h)} ${round1(s * 100)}% ${round1(l * 100)}%`;
}

/** 颜色值统一转 HSL 三元组：支持 `#hex`（在写 vars 以外的 colors 键时使用） */
export function toHslTripleValue(value: string): string {
  const v = value.trim();
  return v.startsWith('#') ? hexToHslTriple(v) : v;
}

/** shell 段 → `<html>` inline style 键值表：`colors` 补 `--` 并转 HSL 三元组，`vars` 原样写 */
export function shellCssVars(shell: ThemePackShell): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(shell.colors || {})) out[`--${k}`] = toHslTripleValue(v);
  for (const [k, v] of Object.entries(shell.vars || {})) out[k] = v;
  return out;
}

/**
 * 主题包 `shell` 段 → 系统外壳（侧栏、页面底、主色、字体、圆角）。
 *
 * 真值源 = UI 字模库里的在用主题包（`tp_<当前生效主题>`）：
 * - 字模库管理页保存主题包后 `refreshVisLibrary()` 更新 store，这里立即重算并写 `<html>` inline 变量，
 *   不需要手动刷新浏览器；
 * - 切到无 `shell` 的主题或包被禁用/下架时，cleanup 精确撤掉本次写入的内联变量与新增字体 link，
 *   回到该主题 `globals.css` 的默认调色板，不残留上一套主题的侧栏/字体。
 */
export function useThemePackShell(): void {
  const theme = useEffectiveTheme();
  const { items } = useVisLibrary();
  const pack = themePackExact(theme, items);
  const usable = !!pack && isVisUsable(pack);
  const shell = useMemo(() => {
    if (!usable || !pack) return null;
    const s = sanitizeShell((pack.style_config as Record<string, any> | undefined)?.shell);
    return s.colors || s.vars || s.fontUrl ? s : null;
  }, [usable, pack?.id, pack?.updated_at, pack?.style_config]);

  useEffect(() => {
    if (typeof document === 'undefined' || !shell) return;
    const root = document.documentElement;
    const applied: string[] = [];
    for (const [k, v] of Object.entries(shellCssVars(shell))) {
      root.style.setProperty(k, v);
      applied.push(k);
    }
    let createdLink: HTMLLinkElement | null = null;
    if (shell.fontUrl) {
      const existed = Array.from(document.querySelectorAll<HTMLLinkElement>('link[rel="stylesheet"]'))
        .some(l => l.getAttribute('href') === shell.fontUrl);
      if (!existed) {
        createdLink = document.createElement('link');
        createdLink.rel = 'stylesheet';
        createdLink.href = shell.fontUrl;
        document.head.appendChild(createdLink);
      }
    }
    applyDocumentBrand();
    return () => {
      for (const k of applied) root.style.removeProperty(k);
      if (createdLink?.parentNode) createdLink.parentNode.removeChild(createdLink);
      applyDocumentBrand();
    };
  }, [shell]);
}
