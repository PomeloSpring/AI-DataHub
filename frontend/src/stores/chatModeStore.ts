import { create } from 'zustand';

/**
 * Chat 模式（Query 问数 / Studio 系统能力开发）的跨组件共享状态。
 *
 * 为什么需要：模式由 Chat 页的切换器判定（当前会话绑定的 AS-BOT 是不是 **Studio 会话表面**，
 * 判据是后端下发的 `chat_surface` 字段而非授权来源），但最左侧导航（WorkspaceLayout）要按
 * 模式换一整套。两处各算一遍必然漂移，
 * 所以判定留在 Chat 唯一一处，这里只做搬运 —— **不引入第二套「谁算 Studio」的判断**。
 *
 * 显隐口径：Studio 侧栏那几项能不能看到，由 `useMenuAccess().allowed(<系统能力菜单码>)` 按
 * 权限码反查（复用 `data:ontology` / `system:dashboards` … 这些既有菜单登记），与本 store
 * 无关。本 store 只管「现在是不是 Studio 模式」，管不了「Studio 里能看见什么」。
 *
 * 另存**思考模式档位**（rigorous / explore / solo）与 SOLO档 的 SQL 审批档位（auto / ask）：
 * 它们与上面的 Query⇄Studio 是**两件不同的事**（一个是“哪个助手面”，一个是“本轮怎么想”）。
 * 放在同一个 store 里只是因为两者都属于“输入框上的模式开关”，且发送时都要被 chatStore 读到；
 * 字段名故意用 `thinkMode` / `sqlApproval`，与 `studioMode` 不混。
 * 口径：**每轮上送、不持久化到会话**（用户可逐轮切换；刷新回到默认档）。
 */
interface ChatModeState {
  /** 当前是否处于 Studio 会话表面。角色够不到 Studio 表面时恒为 false，单模式用户无感知 */
  studioMode: boolean;
  /** 当前模式绑定的 AS-BOT key —— 会话历史按它过滤，Query 与 Studio 各看各的 */
  asBotKey: string;
  /** Studio 侧栏当前选中的系统能力（菜单码，如 data:ontology）；空 = 未选 */
  capability: string;
  /**
   * 思考模式档位（服务端 slash_commands.MODES 的 key）。默认 `rigorous`。
   * 空串 = 本轮不指定模式（当前 AS-BOT 一档都不可用时的显式回落，不是静默降级：
   * 输入框会把原因写出来）。
   */
  thinkMode: string;
  /** SOLO档 的 SQL 审批档位：`auto`（治理预检通过即执行）/ `ask`（每条挂起待人工确认）。 */
  sqlApproval: 'auto' | 'ask';
  setMode: (studioMode: boolean, asBotKey: string) => void;
  setCapability: (menuKey: string) => void;
  setThinkMode: (mode: string) => void;
  setSqlApproval: (approval: 'auto' | 'ask') => void;
}

/** 思考模式默认档（与服务端 slash_commands.MODE_DEFAULT 同值）。 */
export const THINK_MODE_DEFAULT = 'rigorous';

export const useChatModeStore = create<ChatModeState>((set) => ({
  studioMode: false,
  asBotKey: '',
  capability: '',
  thinkMode: THINK_MODE_DEFAULT,
  sqlApproval: 'auto',
  setMode: (studioMode, asBotKey) =>
    // 换模式就清掉上一模式选中的能力：Studio 的能力项不该带进 Query，反之亦然
    set((s) => (s.studioMode === studioMode && s.asBotKey === asBotKey
      ? s
      : { studioMode, asBotKey, capability: '' })),
  setCapability: (menuKey) => set({ capability: menuKey }),
  // 档位只影响“本轮怎么想”，不换 AS-BOT 也不清能力：与 setMode 严格分开
  setThinkMode: (mode) => set({ thinkMode: String(mode || '') }),
  setSqlApproval: (approval) => set({ sqlApproval: approval === 'ask' ? 'ask' : 'auto' }),
}));
