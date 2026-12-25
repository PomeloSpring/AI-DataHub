import { describe, expect, it } from 'vitest';
import {
  CONTENT_MENU_ENTRIES,
  DATA_MENU_ENTRIES,
  GLOBAL_MENU_ENTRIES,
  ONTOLOGY_MENU_ENTRIES,
  SYSTEM_MENU_ENTRIES,
  WORKSPACE_ID_PLACEHOLDER,
  WORKSPACE_MENU_ENTRIES,
  resolveGlobalMenuFallback,
} from '@/lib/menuRegistry';

const allowedIn = (menus: string[]) => (menuKey: string) => menus.includes(menuKey);
const fallback = (menus: string[], extra: { workspaceId?: number | null; workspacePending?: boolean } = {}) =>
  resolveGlobalMenuFallback({ allowed: allowedIn(menus), ...extra });

describe('resolveGlobalMenuFallback — 有权限菜单清单里的第一个', () => {
  it('按导航顺序取第一个，不取后端 menus 数组的字母序', () => {
    /* 后端 /roles/current/permissions 的 menus 是 sorted() 的字母序（content:* 恒在 data:* 前）。
       拿它当"第一个"会把人随机送进某个模块；这里必须按导航顺序：工作空间 → 数据中台 → 本体平台 → 内容中心 → 系统配置。 */
    expect(fallback(['content:drafts', 'data:tables', 'workspace:reports'], { workspaceId: 7 }))
      .toEqual({ state: 'path', path: '/ws/7/reports' });
    expect(fallback(['content:drafts', 'data:tables'], { workspaceId: 7 }))
      .toEqual({ state: 'path', path: '/data/tables' });
    expect(fallback(['content:drafts', 'system:users']))
      .toEqual({ state: 'path', path: '/content/drafts' });
  });

  it('工作空间项用传入的工作空间 id 落具体路由（不落 /ws/undefined）', () => {
    expect(fallback(['workspace:chat'], { workspaceId: 9 })).toEqual({ state: 'path', path: '/ws/9/chat' });
  });

  it('侧栏不渲染的 hidden 项不作落点', () => {
    expect(fallback(['system:config-versions'])).toEqual({ state: 'none' });
  });

  it('工作空间清单未就绪且第一个可进项需要 id → pending（不得改落到后面的模块）', () => {
    expect(fallback(['workspace:chat', 'data:tables'], { workspaceId: null, workspacePending: true }))
      .toEqual({ state: 'pending' });
  });

  it('清单已就绪但确无可用工作空间 → 跳过工作空间项取下一个可进项', () => {
    expect(fallback(['workspace:chat', 'data:tables'], { workspaceId: null, workspacePending: false }))
      .toEqual({ state: 'path', path: '/data/tables' });
  });

  it('一个可进项都没有（角色未授任何菜单）→ none，交给守卫落首页', () => {
    expect(fallback([])).toEqual({ state: 'none' });
  });

  it('unrestricted（allowed 恒真）落导航第一项', () => {
    expect(resolveGlobalMenuFallback({ allowed: () => true, workspaceId: 3 }))
      .toEqual({ state: 'path', path: '/ws/3/chat' });
  });
});

describe('全局落点清单自检', () => {
  it('模块顺序：工作空间 → 数据中台 → 本体平台 → 内容中心 → 系统配置', () => {
    expect(GLOBAL_MENU_ENTRIES).toEqual([
      ...WORKSPACE_MENU_ENTRIES,
      ...DATA_MENU_ENTRIES,
      ...ONTOLOGY_MENU_ENTRIES,
      ...CONTENT_MENU_ENTRIES,
      ...SYSTEM_MENU_ENTRIES,
    ]);
  });

  it('本体平台清单顺序：本体建模 → 关系图谱 → 指标与维度 → 业务术语 → 标签管理 → 建模体检 → 进化中心', () => {
    expect(ONTOLOGY_MENU_ENTRIES.map(e => e.menuKey)).toEqual([
      'ontology:modeling',
      'ontology:graph',
      'ontology:metrics',
      'ontology:glossary',
      'ontology:tags',
      'ontology:health',
      'ontology:evolution',
    ]);
  });

  it('menu_key 不重复（重复会让落点取决于登记先后，且与菜单登记口径不符）', () => {
    const keys = GLOBAL_MENU_ENTRIES.map(e => e.menuKey);
    expect(new Set(keys).size).toBe(keys.length);
  });

  it('路由不重复，且都是站内绝对路径', () => {
    const paths = GLOBAL_MENU_ENTRIES.map(e => e.path);
    expect(new Set(paths).size).toBe(paths.length);
    expect(paths.every(p => p.startsWith('/'))).toBe(true);
  });

  it('只有工作空间项带 id 占位（其余模块路由不带）', () => {
    expect(WORKSPACE_MENU_ENTRIES.every(e => e.path.includes(WORKSPACE_ID_PLACEHOLDER))).toBe(true);
    expect([...DATA_MENU_ENTRIES, ...ONTOLOGY_MENU_ENTRIES, ...CONTENT_MENU_ENTRIES, ...SYSTEM_MENU_ENTRIES]
      .some(e => e.path.includes(WORKSPACE_ID_PLACEHOLDER))).toBe(false);
  });
});
