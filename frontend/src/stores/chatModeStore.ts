import { create } from 'zustand';

/**
 * Chat 模式（Query 问数 / Studio 系统能力开发）的跨组件共享状态。
 *
 * 为什么需要：模式由 Chat 页的切换器判定（当前会话绑定的 AS-BOT 是不是**额外授权**
 * 那一类），但最左侧导航（WorkspaceLayout）要按模式换一整套。两处各算一遍必然漂移，
 * 所以判定留在 Chat 唯一一处，这里只做搬运 —— **不引入第二套「谁算 Studio」的判断**。
 *
 * 显隐口径：Studio 侧栏那几项能不能看到，由 `useMenuAccess().allowed(<系统能力菜单码>)` 按
 * 权限码反查（复用 `data:ontology` / `system:dashboards` … 这些既有菜单登记），与本 store
 * 无关。本 store 只管「现在是不是 Studio 模式」，管不了「Studio 里能看见什么」。
 */
interface ChatModeState {
  /** 当前是否处于额外授权模式（Studio）。没有额外授权的角色恒为 false，单模式用户无感知 */
  extraMode: boolean;
  /** 当前模式绑定的 AS-BOT key —— 会话历史按它过滤，Query 与 Studio 各看各的 */
  asBotKey: string;
  /** Studio 侧栏当前选中的系统能力（菜单码，如 data:ontology）；空 = 未选 */
  capability: string;
  setMode: (extraMode: boolean, asBotKey: string) => void;
  setCapability: (menuKey: string) => void;
}

export const useChatModeStore = create<ChatModeState>((set) => ({
  extraMode: false,
  asBotKey: '',
  capability: '',
  setMode: (extraMode, asBotKey) =>
    // 换模式就清掉上一模式选中的能力：Studio 的能力项不该带进 Query，反之亦然
    set((s) => (s.extraMode === extraMode && s.asBotKey === asBotKey
      ? s
      : { extraMode, asBotKey, capability: '' })),
  setCapability: (menuKey) => set({ capability: menuKey }),
}));
