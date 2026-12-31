import { useMemo } from 'react';
import { useVisLibrary } from './useVisLibrary';
import { useEffectiveTheme } from '../stores/themeStore';
import {
  chartCanvasBackground, legacyCanvasFilters, resolveChartDesign, resolveDashboardDesign, resolveDiagramStyle, visualConfig,
  type DiagramStyleInput,
} from '@/lib/dashboardDesign';

/**
 * 图表样式解析 —— UI 字模库是系统统一样式规范的唯一消费入口。
 *
 * 所有图表渲染面（Chat 结果卡/Markdown chart 块、看板与大屏、数据集预览、
 * 弹窗页、看板预览弹窗）一律经此取 `config`+`visual` 再交给 DashboardChart，
 * 禁止各自写配色/线型或裸渲染 DashboardChart（.qoder/rules/ui-vis-library-style.md）。
 *
 * 解析链：主题包 `tp_<theme>`（缺则 tp_datafoundry）→ `charts.default`+`charts.<type>`
 * → 卡片样式 → 调用方覆盖项；样式在渲染时解析，主题一切换即生效（历史数据不落样式）。
 */
export function useChartDesign(opts?: { filters?: any }) {
  const { items } = useVisLibrary();
  // 读**生效主题**而非用户保存的主题: Studio 等模式整页临时换肤时，主题包必须跟着换，
  // 否则出现「页面暗、图表卡片还停在浅色主题包」的割裂
  const theme = useEffectiveTheme();
  const filters = opts?.filters;
  const design = useMemo(
    () => resolveDashboardDesign(legacyCanvasFilters(filters || {}), items, { theme }),
    [items, theme, filters],
  );
  return useMemo(() => ({
    /** 字模库原始字模（调用方一般不需要，留作扩展） */
    items,
    /** 单图样式：返回可直接传给 DashboardChart 的 config/visual */
    chartStyle(config: Record<string, any> = {}, chartType = '') {
      const resolved = resolveChartDesign(config, design, items, chartType);
      // 与看板卡同口径：图表画布背景取卡片底；渐变底由外层 CSS background 承载、画布透明透出
      const cardBg = visualConfig(resolved.config).cardBg;
      return {
        config: resolved.config,
        visual: { ...resolved.visual, viewBg: chartCanvasBackground(cardBg, resolved.visual.viewBg) },
      };
    },
    /**
     * 画布类产物（流程图/状态机/架构图/时序图/脑图）的图形样式。
     *
     * 与 chartStyle 同为唯一消费入口（规则 §1）：DiagramCanvas 与 MermaidBlock 都经这里取，
     * 于是两条渲染通道天然同色板同字号。`source='baseline'` 代「主题包尚未配 diagrams 段」，
     * 调用方需可见提示，不得静默当成已按主题（规则 §4）。
     */
    diagramStyle(opts: DiagramStyleInput = {}): { style: Record<string, any>; missing: string[]; source: 'pack' | 'baseline' } {
      return resolveDiagramStyle(design, items, opts);
    },
  }), [items, design]);
}
