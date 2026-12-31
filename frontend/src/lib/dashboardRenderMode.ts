import { createContext, useContext } from 'react';

/**
 * 看板渲染形态：default = 系统内常规看板/编辑器/大屏；embed = 宿主 WebView/iframe 嵌入。
 * embed 形态下卡片与图表内部都不提供右上角/悬浮刷新按钮（刷新统一走筛选栏、自动刷新或宿主消息）。
 */
export type DashboardRenderMode = 'default' | 'embed';

export const DashboardRenderModeContext = createContext<DashboardRenderMode>('default');

export function useDashboardRenderMode(): DashboardRenderMode {
  return useContext(DashboardRenderModeContext);
}
