import { describe, expect, it } from 'vitest';
import { firstAllowedMenuPath, matchMenuItem, pruneEmptySections, resolveMenuGuard } from '@/lib/menuUtils';
import type { GlobalMenuFallback } from '@/lib/menuRegistry';

const item = (key: string) => ({ key });
const section = (name: string) => ({ section: name });

describe('pruneEmptySections — 无菜单权限就不渲染一级分组', () => {
  it('分组下有可见项时保留分组标题', () => {
    const out = pruneEmptySections([section('数据源'), item('/data/datasources')]);
    expect(out).toEqual([section('数据源'), item('/data/datasources')]);
  });

  it('分组下无可见项时不渲染该分组标题', () => {
    const out = pruneEmptySections([
      section('数据源'),            // 下面没有可见项 → 剪掉
      section('本体'), item('/data/ontology'),
      section('数据质量'),          // 下面没有可见项 → 剪掉
    ]);
    expect(out).toEqual([section('本体'), item('/data/ontology')]);
  });

  it('多个分组各自独立剪枝', () => {
    const out = pruneEmptySections([
      section('A'), item('/a1'),
      section('B'),
      section('C'), item('/c1'), item('/c2'),
    ]);
    expect(out.map(x => 'section' in x ? x.section : x.key)).toEqual(['A', '/a1', 'C', '/c1', '/c2']);
  });

  it('无分组标题的菜单项原样保留', () => {
    expect(pruneEmptySections([item('/x'), item('/y')])).toEqual([item('/x'), item('/y')]);
  });

  it('全部分组为空时输出空', () => {
    expect(pruneEmptySections([section('A'), section('B')])).toEqual([]);
  });
});

// ── 菜单权限守卫（模块落地 + 无权限菜单页收口）──────────────────────
const toMenuKey = (routeKey: string) => routeKey.replace('/data/', 'data:').replace(/^\//, '');
const ITEMS = [
  { section: '数据源' },
  { key: '/data/datasources' },
  { key: '/data/tables' },
  { section: '质量' },
  { key: '/data/quality' },
  { key: '/data/quality/rules' },
  { key: '/data/config-versions', hidden: true },
];
const allowedIn = (menus: string[]) => (menuKey: string) => menus.includes(menuKey);
const guard = (pathname: string, menus: string[], ready = true) => resolveMenuGuard({
  ready, pathname, rootPath: '/data', items: ITEMS, allowed: allowedIn(menus), toMenuKey, noAccessPath: '/home',
});

describe('firstAllowedMenuPath — 侧栏顺序里第一个可进项', () => {
  it('按侧栏顺序取第一个有权限的项（不取后端 menus 数组的字母序）', () => {
    expect(firstAllowedMenuPath(ITEMS, allowedIn(['data:tables', 'data:datasources']), toMenuKey))
      .toBe('/data/datasources');
  });

  it('hidden 项不作为落地候选（侧栏看不到的页不该当落点）', () => {
    expect(firstAllowedMenuPath(ITEMS, allowedIn(['data:config-versions']), toMenuKey)).toBeNull();
  });

  it('一个可进项都没有时回 null', () => {
    expect(firstAllowedMenuPath(ITEMS, allowedIn([]), toMenuKey)).toBeNull();
  });
});

describe('matchMenuItem — 当前路径命中哪个菜单项', () => {
  it('父子菜单同时命中时取更深的那条', () => {
    expect(matchMenuItem(ITEMS, '/data/quality/rules')?.key).toBe('/data/quality/rules');
    expect(matchMenuItem(ITEMS, '/data/quality')?.key).toBe('/data/quality');
  });

  it('详情子路由归父菜单（/data/datasources/9 → 数据源）', () => {
    expect(matchMenuItem(ITEMS, '/data/datasources/9')?.key).toBe('/data/datasources');
  });

  it('未登记菜单的路由（个人设置/大屏等）不命中', () => {
    expect(matchMenuItem(ITEMS, '/data/profile')).toBeNull();
  });
});

describe('resolveMenuGuard — 守卫结论', () => {
  it('权限清单未就绪时 loading（不跳也不放行）', () => {
    expect(guard('/data/datasources', [], false)).toEqual({ state: 'loading' });
  });

  it('模块根跳第一个可进项', () => {
    expect(guard('/data', ['data:tables'])).toEqual({ state: 'redirect', to: '/data/tables' });
  });

  it('命中无权限菜单项跳第一个可进项', () => {
    expect(guard('/data/datasources', ['data:tables'])).toEqual({ state: 'redirect', to: '/data/tables' });
  });

  it('有权限的菜单页（含子路由）放行', () => {
    expect(guard('/data/datasources', ['data:datasources'])).toEqual({ state: 'allow' });
    expect(guard('/data/datasources/9', ['data:datasources'])).toEqual({ state: 'allow' });
  });

  it('未登记菜单的路由放行，模块零权限也不拦', () => {
    expect(guard('/data/profile', [])).toEqual({ state: 'allow' });
  });

  it('模块内一个可进项都没有 → 跳 noAccessPath', () => {
    expect(guard('/data', [])).toEqual({ state: 'redirect', to: '/home' });
    expect(guard('/data/datasources', [])).toEqual({ state: 'redirect', to: '/home' });
  });
});

describe('resolveMenuGuard — 模块零权限时走跨模块兜底', () => {
  const withFallback = (pathname: string, menus: string[], globalFallback?: GlobalMenuFallback) =>
    resolveMenuGuard({
      ready: true, pathname, rootPath: '/data', items: ITEMS,
      allowed: allowedIn(menus), toMenuKey, noAccessPath: '/home', globalFallback,
    });

  it('模块内还有可进项时不走兜底（不把人从当前模块赶走）', () => {
    expect(withFallback('/data/datasources', ['data:tables'], { state: 'path', path: '/content/drafts' }))
      .toEqual({ state: 'redirect', to: '/data/tables' });
  });

  it('模块零权限 → 落「有权限菜单清单里第一个」，不再一律打回首页', () => {
    expect(withFallback('/data', [], { state: 'path', path: '/content/drafts' }))
      .toEqual({ state: 'redirect', to: '/content/drafts' });
    // 被拒的菜单页同样适用（手输 URL / 旧书签跳进无权限模块）
    expect(withFallback('/data/datasources', [], { state: 'path', path: '/ws/7/chat' }))
      .toEqual({ state: 'redirect', to: '/ws/7/chat' });
  });

  it('兜底要等工作空间清单 → loading，不把人错落到别处', () => {
    expect(withFallback('/data', [], { state: 'pending' })).toEqual({ state: 'loading' });
  });

  it('整个清单一个可进项都没有 → 仍落 noAccessPath', () => {
    expect(withFallback('/data', [], { state: 'none' })).toEqual({ state: 'redirect', to: '/home' });
  });

  it('未登记菜单的路由仍放行（兜底不得越权拦未登记页）', () => {
    expect(withFallback('/data/profile', [], { state: 'path', path: '/content/drafts' }))
      .toEqual({ state: 'allow' });
  });
});
