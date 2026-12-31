import { renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const themeState = { theme: 'executive' };
const libState = { items: [] as any[] };

vi.mock('@/stores/themeStore', async (importOriginal) => {
  const orig: any = await importOriginal();
  return { ...orig, useEffectiveTheme: () => themeState.theme };
});
vi.mock('../useVisLibrary', () => ({
  useVisLibrary: () => ({ items: libState.items, loading: false, error: null, loaded: true, refresh: vi.fn() }),
}));
vi.mock('@/lib/brand', () => ({ applyDocumentBrand: vi.fn() }));

import { useThemePackShell } from '../useThemePackShell';

describe('useThemePackShell：主题包 shell 段动态驱动系统外壳并在切换/卸载时精确还原', () => {
  afterEach(() => {
    document.documentElement.removeAttribute('style');
    document.querySelectorAll('link[data-test-shell="1"]').forEach(el => el.remove());
  });

  it('生效主题为 executive 且包在用：写入 --sidebar/--primary HSL 三元组与字体变量、去重加载字体 link；卸载时清理', () => {
    themeState.theme = 'executive';
    libState.items = [{
      id: 178, code: 'tp_executive', category: 'theme_pack', is_active: 1, is_enabled: 1,
      updated_at: '2026-12-31',
      style_config: {
        shell: {
          colors: { primary: '#003ac5', sidebar: '#07153a' },
          vars: { '--font-sans': 'Sora, sans-serif', '--bg-hero': 'linear-gradient(135deg, #061b64, #003ac5)' },
          fontUrl: 'https://fonts.googleapis.com/css2?family=Sora:wght@600&display=swap',
        },
      },
    }];
    const { unmount, rerender } = renderHook(() => useThemePackShell());
    const root = document.documentElement;
    expect(root.style.getPropertyValue('--primary')).toBe('222.3 100% 38.6%');
    expect(root.style.getPropertyValue('--sidebar')).toBeTruthy();
    expect(root.style.getPropertyValue('--font-sans')).toBe('Sora, sans-serif');
    const links = Array.from(document.head.querySelectorAll('link[rel="stylesheet"]'))
      .filter(l => l.getAttribute('href')?.includes('fonts.googleapis.com/css2?family=Sora'));
    expect(links.length).toBe(1);
    // 重渲染不重复插入同一 fontUrl
    rerender();
    expect(Array.from(document.head.querySelectorAll('link[rel="stylesheet"]'))
      .filter(l => l.getAttribute('href')?.includes('fonts.googleapis.com/css2?family=Sora')).length).toBe(1);

    unmount();
    expect(root.style.getPropertyValue('--primary')).toBe('');
    expect(root.style.getPropertyValue('--font-sans')).toBe('');
    expect(document.head.contains(links[0])).toBe(false);
  });

  it('切到无对应在用主题包的主题：不写残留变量', () => {
    themeState.theme = 'dark';
    libState.items = [];
    const { unmount } = renderHook(() => useThemePackShell());
    expect(document.documentElement.style.getPropertyValue('--primary')).toBe('');
    unmount();
  });
});
