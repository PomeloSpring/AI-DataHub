import { create } from 'zustand';
import { persist } from 'zustand/middleware';
import { applyDocumentBrand } from '../lib/brand';

export type ThemeId = 'dark' | 'light' | 'tech' | 'finance' | 'bento' | 'glass' | 'ainative' | 'medical' | 'datafoundry' | 'executive';

/**
 * 表面 id = 用户可选主题 + **模式专属外壳**。
 * `studio` 不是用户能在主题菜单里选的第十个主题（不污染 THEMES 与 tp_<theme> 可用性裁决），
 * 只由 `setThemeOverride` 在 Studio 模式里临时挂上；样式在 globals.css `.studio` 块。
 */
export type SurfaceId = ThemeId | 'studio';

/** Whether a theme uses a dark color scheme */
export const IS_DARK: Record<SurfaceId, boolean> = {
  dark: true,
  light: false,
  tech: true,
  finance: true,
  bento: false,
  glass: true,
  ainative: true,
  medical: false,
  datafoundry: false,
  executive: false,
  studio: true,
};

interface ThemeState {
  theme: ThemeId;
  isDark: boolean;
  /**
   * 表面主题覆盖（**不落 persist**）：某些模式要求整页临时换肤（Studio = 暗色系），
   * 但绝不能改掉用户自己选的主题 —— 覆盖只活在内存里，离开该模式/页面即清。
   */
  surfaceOverride: SurfaceId | null;
  setTheme: (t: ThemeId) => void;
  toggle: () => void;
  setThemeOverride: (id: SurfaceId | null) => void;
}

export const useThemeStore = create<ThemeState>()(
  persist(
    (set, get) => ({
      // 默认主题:亮色(仅影响未持久化过主题的用户,已保存的选择由 persist 恢复)
      theme: 'light',
      isDark: false,
      surfaceOverride: null,
      setTheme: (t) => set({ theme: t, isDark: IS_DARK[t] ?? false }),
      toggle: () => {
        const cur = get().theme;
        const next = cur === 'dark' ? 'light' : 'dark';
        set({ theme: next, isDark: IS_DARK[next] });
      },
      setThemeOverride: (id) => {
        if (get().surfaceOverride === id) return;
        set({ surfaceOverride: id });
        applyTheme(get().theme);
      },
    }),
    {
      name: 'chatbi-theme',
      // 覆盖值绝不能进 persist：落库后刷新一次就把用户的主题永久顶掉了
      partialize: (s) => ({ theme: s.theme, isDark: s.isDark }),
    }
  )
);

/**
 * 为什么覆盖必须收在 applyTheme 这一个入口：布局挂载、用户切主题、AS-BOT 面板挂载都会
 * 再调一次 applyTheme(theme)，页面自己 add/remove 的 class 会被下一次调用冲掉，
 * 出现「切个主题整页又亮回去」的半截状态。覆盖在这里生效，谁重调都不丢。
 *
 * 覆盖期间**不写 store.theme**：用户保存的主题、主题切换器显示、persist 里的值都不动，
 * 只是 <html> 上实际落的主题类换成覆盖值（'dark' = 不挂任何主题类，走 :root 暗色调色板）。
 */

/** 设置/清除表面主题覆盖；null = 回到用户自己的主题。 */
export function setThemeOverride(id: SurfaceId | null) {
  useThemeStore.getState().setThemeOverride(id);
}

/** 当前真正生效的主题（覆盖优先）。非渲染场景（读一次即可）用它。 */
export function effectiveTheme(): SurfaceId {
  const s = useThemeStore.getState();
  return s.surfaceOverride ?? s.theme;
}

/**
 * 响应式生效主题：**渲染面必须用它**，别用 `useThemeStore(s => s.theme)` ——
 * 覆盖生效时页面是暗色，图表主题包/明暗判定还按用户保存的主题算，就会出现
 * 「页面暗、图表卡片还是浅色」的割裂。
 */
export function useEffectiveTheme(): SurfaceId {
  return useThemeStore((s) => s.surfaceOverride ?? s.theme);
}

/** Apply theme class to <html>. Called from Layout. */
export function applyTheme(theme: ThemeId) {
  const root = document.documentElement;
  const effective = useThemeStore.getState().surfaceOverride ?? theme;
  root.classList.remove('light', 'tech', 'finance', 'bento', 'glass', 'ainative', 'medical', 'datafoundry', 'executive', 'studio');
  if (effective !== 'dark') {
    root.classList.add(effective);
  }
  // 浏览器标签图标与页内品牌方块同源（都读 --primary）：主题类刚落盘就按新主色重算 favicon，
  // 否则换主题后侧栏跟着变、标签图标仍停在旧配色（实现唯一入口 lib/brand.applyDocumentBrand）。
  applyDocumentBrand();
}
