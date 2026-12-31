import { useState, useEffect, useContext, useRef, useMemo } from 'react';
import { useParams, useNavigate, useLocation, UNSAFE_NavigationContext } from 'react-router-dom';
import { DndContext, DragOverlay, KeyboardSensor, PointerSensor, pointerWithin, useDroppable, useSensor, useSensors, type DragEndEvent, type DragMoveEvent, type DragStartEvent } from '@dnd-kit/core';
import { toast } from '@/lib/toast';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Dialog, DialogContent, DialogHeader, DialogTitle, DialogDescription, DialogFooter } from '@/components/ui/dialog';
import { useDashboardStore } from '@/stores/dashboardStore';
import type { DashboardParam, PageParam } from '@/stores/dashboardStore';
import type { ParamShape } from '@/lib/dashboardParamAssembly';
import ChartConfigPanel from '@/components/ChartConfigPanel';
import DashboardTemplates from '@/components/DashboardTemplates';
import ComponentLibrary from '@/components/editor/ComponentLibrary';
import PropertyPanel from '@/components/editor/PropertyPanel';
import EditorToolbar from '@/components/editor/EditorToolbar';
import PageLayoutEditor from '@/components/editor/PageLayoutEditor';
import SelectionOverlay from '@/components/editor/SelectionOverlay';
import CanvasHint from '@/components/editor/CanvasHint';
import DatasetParamAssemblyDialog from '@/components/editor/DatasetParamAssemblyDialog';
import DashboardSourceSwitchDialog from '@/components/editor/DashboardSourceSwitchDialog';
import DashboardParamsManager, { controlOfShape } from '@/components/editor/DashboardParamsManager';
import { DashboardRuntimeParams } from '@/components/DashboardParams';
import { boundParamKeys, buildAssemblyPlan, EMPTY_ASSEMBLY_PLAN, suggestControlPositions, type AssemblyPlan } from '@/lib/dashboardParamAssembly';
import { useViewportSize } from '@/hooks/useOverlayPosition';
import { CANVAS_COLORS, backdropStyle, canvasRectToScreen, dotBackgroundStyle } from '@/lib/canvasTheme';
import { LIBRARY_DROP_ZONE, dragPointer, type DropGhost, type LibraryDragData } from '@/lib/editorDrag';
import { useMergedRefs } from '@/lib/mergeRefs';
import { PAGE_WIDTHS, PAGE_LABELS, PAGE_COLUMNS, PAGE_ROW, computeAlignHints, defaultPageSpan, nextPageRow, pageCanvasSize, pageColumnPx, pageGapsOf, pageMinHeight, pagePixelRect, pageRows, resolvePageLayout, movePageItem, withPageRect, type PageBreakpoint, type PageGaps } from '@/lib/dashboardPageLayout';
import { DashboardCanvas, CanvasRulers, FittedDashboardCanvas, ResponsiveDashboardCanvas, DashboardThumbnail } from '@/components/DashboardCanvas';
import { useCanvasInteraction } from '@/hooks/useCanvasInteraction';
import { useEditorCharts } from '@/hooks/useEditorCharts';
import { useVisLibrary } from '@/hooks/useVisLibrary';
import { useThemeStore } from '@/stores/themeStore';
import { createVisComponent, VIS_CATEGORIES, type VisCategory, type VisComponent } from '@/api/visLibrary';
import { applyChartComponent, applyScreenComponent, applyLayout, chartRect, chartZIndex, clampPosition, compatible, getCanvas, minSizeOf, naturalSizeOf,
  resolveChartDesign, resolveDashboardDesign, sanitizeStyle, sanitizePack, screenToCanvas, visualConfig, legacyCanvasFilters,
  clearChartVisualOverrides, libraryThemeFilters, themePackFor, filterBarConfigOf } from '@/lib/dashboardDesign';
import { useTranslation } from 'react-i18next';
import { t as tr } from '@/i18n/runtime';

function ChangeGroup({ title, charts, onPick }: { title: string; charts: any[]; onPick: (chart: any) => void }) {
  if (!charts.length) return null;
  return <div className="space-y-1">
    <div className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">{title}</div>
    {charts.map(c => <button key={c.id} type="button" className="block w-full truncate rounded px-2 py-1 text-left text-xs hover:bg-muted" onClick={() => onPick(c)}>
      {c.name}
    </button>)}
  </div>;
}

function useUnsavedGuard(dirty: boolean, saving: boolean) {
  const { navigator } = useContext(UNSAFE_NavigationContext);
  const dirtyRef = useRef(dirty); dirtyRef.current = dirty;
  const savingRef = useRef(saving); savingRef.current = saving;
  useEffect(() => {
    const confirm = () => !savingRef.current && (!dirtyRef.current || window.confirm(tr('k_484f2c0a74')));
    const push = navigator.push, replace = navigator.replace;
    navigator.push = (...args) => { if (confirm()) push.apply(navigator, args); };
    navigator.replace = (...args) => { if (confirm()) replace.apply(navigator, args); };
    let index = window.history.state?.idx ?? 0;
    let restoring = false;
    const pop = (e: PopStateEvent) => {
      const next = e.state?.idx ?? 0;
      if (restoring) { restoring = false; e.stopImmediatePropagation(); return; }
      if (!confirm()) {
        e.stopImmediatePropagation(); restoring = true; window.history.go(index - next);
      } else index = next;
    };
    const unload = (e: BeforeUnloadEvent) => { if (dirtyRef.current || savingRef.current) { e.preventDefault(); e.returnValue = ''; } };
    window.addEventListener('popstate', pop, true);
    window.addEventListener('beforeunload', unload);
    return () => { navigator.push = push; navigator.replace = replace; window.removeEventListener('popstate', pop, true); window.removeEventListener('beforeunload', unload); };
  }, [navigator]);
  return () => { dirtyRef.current = false; };
}
export default function DashboardEditor() {
  const { id } = useParams();
  // 路由切换重新挂载工作台，草稿不会串入其他看板。
  return <EditorWorkspace key={id} dashboardId={Number(id)} />;
}
function EditorWorkspace({ dashboardId }: { dashboardId: number }) {
  const { t } = useTranslation('ui');
  const navigate = useNavigate();
  const location = useLocation();
  const store = useDashboardStore();
  const charts = useEditorCharts(dashboardId);
  const library = useVisLibrary();
  const { current, draftDashboard, allCharts, selectedChart, selectedElementType, saving, hasUnsavedChanges } = charts;
  const interactive = charts.interactionMode === 'interact';
  const dimensions = getCanvas(draftDashboard?.filters, allCharts);
  const theme = useThemeStore(s => s.theme);
  const design = useMemo(() => resolveDashboardDesign(legacyCanvasFilters(draftDashboard?.filters), library.items, { theme }), [draftDashboard?.filters, library.items, theme]);
  const [leftOpen, setLeftOpen] = useState(() => window.innerWidth >= 1100);
  const [rightOpen, setRightOpen] = useState(() => window.innerWidth >= 1300);
  const [showGrid, setShowGrid] = useState(true);
  const [showRulers, setShowRulers] = useState(true);
  const [panMode, setPanMode] = useState(false);
  const [propertyTab, setPropertyTab] = useState('appearance');
  const [libraryTab, setLibraryTab] = useState('vis');
  const [preview, setPreview] = useState(false);
  // 紧凑筛选栏画布预览的本地值：只存用户改过的覆盖值，未改的回落参数 default；不碰运行态 store
  const [previewParamValues, setPreviewParamValues] = useState<Record<string, any>>({});
  // 顶部筛选栏选中态：与画布卡片选中互斥，选中时右侧 PropertyPanel 切到「顶部筛选栏」面板
  const [filterBarSelected, setFilterBarSelected] = useState(false);
  // 属性面板「重新播放」的信号：递增一下让主画布临时播一次入场（draft 态平时不开）
  const [motionReplay, setMotionReplay] = useState(0);
  // 引入数据集时的参数装配确认：计划先算好、弹窗列清楚，确认后才写草稿（不静默改画布）
  const EMPTY_PLAN = EMPTY_ASSEMBLY_PLAN;
  const [paramAssembly, setParamAssembly] = useState<null | {
    plan: AssemblyPlan; datasetNames: string[]; anchor: { x: number; y: number };
  }>(null);
  const [layoutMode, setLayoutMode] = useState<'page' | 'screen'>('page');
  const [breakpoint, setBreakpoint] = useState<PageBreakpoint>('desktop');
  // gaps 随 items 一起抬出来：间距是看板级设置，所有网格↔像素换算必须用同一份（不得逐处再取默认值）
  const pageLayout = useMemo(() => {
    try { return { items: draftDashboard ? resolvePageLayout(draftDashboard, breakpoint) : [], error: '', gaps: pageGapsOf(draftDashboard?.filters) as PageGaps | undefined }; }
    catch (e) { return { items: [], error: e instanceof Error ? e.message : tr('k_6810868338'), gaps: undefined as PageGaps | undefined }; }
  }, [draftDashboard?.filters, allCharts, breakpoint]);
  const viewportSize = layoutMode === 'page' ? pageCanvasSize(pageLayout.items, breakpoint) : dimensions;
  const canvas = useCanvasInteraction({ allCharts, onDragEnd: charts.handleDragEnd, onResizeEnd: charts.handleResizeEnd,
    onSelectElement: (chart, e) => { setFilterBarSelected(false); charts.handleSelectElement(chart, e); }, autoFit: !!current, panMode, interactionLocked: saving || preview,
    viewportKey: `${dashboardId}:${layoutMode}:${breakpoint}`, viewportSize });
  // 破坏性操作统一走应用内 Dialog（与整体设计一致）；离开页面的拦截仍用原生 confirm，
  // 因为 popstate 必须同步判定，改成异步会丢失「阻止导航」能力。
  const [confirmAction, setConfirmAction] = useState<{ title: string; description: string; actionLabel: string; run: () => void } | null>(null);
  const [changesOpen, setChangesOpen] = useState(false);
  // 看板参数管理区：遗留 params 过去只能在列表页设置弹窗改，编辑器里看不见（无法操作）
  const [paramsOpen, setParamsOpen] = useState(false);
  // 看板级批量切换执行数据源（只在数据集支持该源的图表上钉选，不支持的跳过）
  const [sourceSwitchOpen, setSourceSwitchOpen] = useState(false);
  const askConfirm = (title: string, description: string, actionLabel: string, run: () => void) =>
    setConfirmAction({ title, description, actionLabel, run });
  const resetPage = () => {
    askConfirm(tr('k_c167ea7216'), tr('k_a2a79a878e', { p0: PAGE_LABELS[breakpoint] }), tr('k_c167ea7216'),
      () => charts.updatePageLayout(breakpoint));
  };
  const capturePage = () => {
    if (pageLayout.error) { toast.error(pageLayout.error); return; }
    charts.updatePageLayout(breakpoint, pageLayout.items);
  };
  // 批量切换执行数据源：只在传入的“支持该源”的图表上写 config.datasource（业务名），
  // 一个事务内完成（一步可撤销）；target 为空 = 清除钉选改回自动定源。保存时后端逐图校验范围。
  const applySourceSwitch = (target: string, ids: number[]) => {
    if (!ids.length) { setSourceSwitchOpen(false); return; }
    charts.transaction(() => {
      for (const cid of ids) {
        const chart = charts.allCharts.find(c => c.id === cid);
        if (!chart) continue;
        const config = { ...(chart.config || {}) };
        if (target) config.datasource = target; else delete config.datasource;
        charts.updateLocalChart(cid, { config });
      }
    });
    setSourceSwitchOpen(false);
    toast.success(target
      ? tr('k_aba90e51ff', { p0: ids.length, p1: target })
      : tr('k_566755b66a', { p0: ids.length }));
  };
  const [layout, setLayout] = useState<VisComponent | null>(null);
  const [pack, setPack] = useState<VisComponent | null>(null);
  const [followTheme, setFollowTheme] = useState(false);
  const [replaceStyles, setReplaceStyles] = useState(true);
  const [saveVis, setSaveVis] = useState(false);
  const [visName, setVisName] = useState('');
  const [visCategory, setVisCategory] = useState<VisCategory>('chart_style');
  const [visSaving, setVisSaving] = useState(false);
  const [dropGhost, setDropGhost] = useState<DropGhost | null>(null);
  const [overCanvas, setOverCanvas] = useState(false);
  const [libraryDrag, setLibraryDrag] = useState<LibraryDragData | null>(null);
  const dragData = useRef<LibraryDragData | null>(null);
  const dropZone = useDroppable({ id: LIBRARY_DROP_ZONE });
  // 必须是稳定身份的合并 ref：内联 mergeRefs(...) 会每帧新建，
  // React 先用 null 调旧回调会注销掉 dnd-kit 的落点节点，拖拽中就再也对不上 over。
  const canvasDropRef = useMergedRefs<HTMLDivElement>(canvas.canvasRef, dropZone.setNodeRef);
  // Pointer sensor 让触摸设备也能从库拖入（HTML5 DnD 不支持触摸）；Keyboard sensor 供键盘拖拽
  const sensors = useSensors(
    useSensor(PointerSensor, { activationConstraint: { distance: 4 } }),
    useSensor(KeyboardSensor));
  const approveNavigation = useUnsavedGuard(hasUnsavedChanges, saving);
  useEffect(() => { void store.loadDashboards(0); }, []);
  useEffect(() => { if (current) store.setCurrent(dashboardId); }, [current?.id, dashboardId]);
  useEffect(() => { canvas.setGridSize(dimensions.gridSize); }, [dimensions.gridSize]);
  useEffect(() => { if (selectedChart) setFilterBarSelected(false); }, [selectedChart]);
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      const editing = e.target instanceof Element && e.target.closest('input,textarea,select,[contenteditable="true"],.cm-editor');
      if (e.defaultPrevented || saving || canvas.isInteracting() || editing || document.querySelector('[role="dialog"],[role="alertdialog"],[role="menu"]')) return;
      const key = e.key.toLowerCase();
      if ((e.ctrlKey || e.metaKey) && !e.altKey) {
        if (key === 'z') { e.preventDefault(); if (e.shiftKey) charts.redo(); else charts.undo(); }
        if (key === 'y') { e.preventDefault(); charts.redo(); }
        return;
      }
      if (e.altKey) return;
      if (key === 'delete' && charts.selectedIds.length) {
        e.preventDefault();
        if (charts.selectedIds.length > 1) charts.handleDeleteMany(charts.selectedCharts);
        else if (selectedChart) charts.handleDeleteSelected(selectedChart);
      }
      // 方向键微调：选中集整体移动（page 按 1 网格单位，screen 按 gridSize；Shift 走最小单位）
      if (charts.selectedIds.length && ['arrowup', 'arrowdown', 'arrowleft', 'arrowright'].includes(key)) {
        e.preventDefault();
        const step = e.shiftKey ? 1 : 0;
        nudge(key === 'arrowleft' ? -1 : key === 'arrowright' ? 1 : 0, key === 'arrowup' ? -1 : key === 'arrowdown' ? 1 : 0, step);
      }
      if (key === 'f') { e.preventDefault(); canvas.resetZoom(); }
      if (key === '+' || key === '=') { e.preventDefault(); canvas.zoomIn(); }
      if (key === '-') { e.preventDefault(); canvas.zoomOut(); }
      if (key === 'h') setPanMode(true);
      if (key === 'v') setPanMode(false);
      if (key === 'i') { e.preventDefault(); charts.setInteractionMode(interactive ? 'select' : 'interact'); }
      if (key === 'g') setShowGrid(value => !value);
      if (key === 'r') setShowRulers(value => !value);
      if (key === 'escape') { setFilterBarSelected(false); charts.handleSelectElement(null); }
    };
    window.addEventListener('keydown', handler); return () => window.removeEventListener('keydown', handler);
  }, [saving, selectedChart, charts.handleDeleteSelected, charts.undo, charts.redo, canvas.resetZoom, canvas.zoomIn, canvas.zoomOut, canvas.isInteracting, interactive]);
  /** 选中集整体移动：page 走网格行列，screen 走像素（step>0 时按该像素量，否则按网格/1 行） */
  const nudge = (dx: number, dy: number, step: number) => {
    if (!charts.selectedIds.length || (dx === 0 && dy === 0)) return;
    if (layoutMode === 'page') {
      if (pageLayout.error) return;
      charts.transaction(() => {
        let items = pageLayout.items;
        for (const chart of charts.selectedCharts) {
          const item = items.find(i => i.chart.id === chart.id);
          if (item) items = movePageItem(items, chart.id, { ...item.rect, x: item.rect.x + dx, y: item.rect.y + dy }, breakpoint, pageLayout.gaps);
        }
        charts.updatePageLayout(breakpoint, items);
      });
      return;
    }
    const unit = step > 0 ? step : dimensions.gridSize;
    charts.transaction(() => {
      for (const chart of charts.selectedCharts) {
        const r = chartRect(chart);
        charts.handleDragEnd(chart.id, { x: r.x + dx * unit, y: r.y + dy * unit });
      }
    });
  };
  /** 图层面板动作：叠放顺序（仅大屏）/ 显隐 / 锁定 / 就地重命名 */
  const layerAction = (chart: any, action: 'up' | 'down' | 'hide' | 'show' | 'lock' | 'unlock' | 'rename', name?: string) => {
    if (!draftDashboard || saving) return;
    if (action === 'rename') { if (name) charts.handlePropertyChange(chart.id, 'name', name); return; }
    if (action === 'up' || action === 'down') {
      const ordered = allCharts.slice().sort((a, b) => chartZIndex(a) - chartZIndex(b) || a.id - b.id);
      const from = ordered.findIndex(c => c.id === chart.id);
      const to = action === 'up' ? from + 1 : from - 1;
      if (from < 0 || to < 0 || to >= ordered.length) return;
      charts.transaction(() => {
        const next = ordered.slice();
        next.splice(to, 0, next.splice(from, 1)[0]);
        // 重排后按序号回写，避免 z 值无限增长或并列
        next.forEach((c, index) => {
          if (chartZIndex(c) !== index) charts.updateLocalChart(c.id, { config: { ...(c.config || {}), zIndex: index } });
        });
      });
      return;
    }
    const key = action === 'hide' || action === 'show' ? 'hidden' : 'locked';
    const value = action === 'hide' || action === 'lock';
    charts.updateLocalChart(chart.id, { config: { ...(chart.config || {}), [key]: value } });
  };
  const applyVis = (component: VisComponent) => {
    if (!draftDashboard || saving) return;
    if (component.category === 'layout_template') {
      if (layoutMode === 'page') { toast.info(tr('k_f3cbb67522')); return; }
      setLayout(component); return;
    }
    if (component.category === 'theme_pack') { setFollowTheme(false); setReplaceStyles(true); setPack(component); return; }
    if (component.category === 'chart_style' || component.category === 'kpi_card' || component.category === 'widget_style' ||
      (selectedChart && ['decoration_frame', 'color_theme'].includes(component.category))) {
      if (!selectedChart) {
        // 控件样式只能挂到已选中的参数控件上（拖入新建对样式类字模无意义）
        toast.info(component.category === 'widget_style' ? tr('k_e1853e862f')
          : tr('k_b7e8676e2a'));
        return;
      }
      if (!compatible(component, selectedChart.chart_type)) {
        toast.error(tr('k_b26dc7c77d', { p0: component.name, p1: selectedChart.name }));
        return;
      }
      charts.updateLocalChart(selectedChart.id, { config: applyChartComponent(selectedChart.config, component, library.items) });
    } else charts.updateMetadata({ filters: applyScreenComponent(draftDashboard.filters, component) });
  };
  /**
   * 库→画布统一走 dnd-kit（Pointer + Keyboard sensor），与画布内移动共用一套坐标换算：
   * 旧的 HTML5 DnD 在触摸设备上完全不可用，且 page 模式没有任何落点预览。
   */
  const ghostAt = (clientX: number, clientY: number, data: LibraryDragData): DropGhost | null => {
    const rect = canvas.surfaceRef.current?.getBoundingClientRect();
    if (!rect) return null;
    const point = screenToCanvas({ x: clientX, y: clientY }, rect, canvas.scale);
    if (layoutMode === 'screen') {
      // 落点预览尺寸与真正落库同源（按类型自然尺寸），否则预览 260 宽、落库 440 宽会跳一下
      const size = naturalSizeOf(data.item.value);
      const pos = clampPosition({ x: point.x - size.w / 2, y: point.y - size.h / 2 }, size, dimensions, dimensions.gridSize);
      return { mode: 'screen', ...pos, w: size.w, h: size.h };
    }
    const gaps = pageLayout.gaps;
    const column = pageColumnPx(breakpoint, gaps), rowUnit = PAGE_ROW;
    const w = defaultPageSpan(data.item.value, breakpoint, gaps), h = pageRows(pageMinHeight(data.item.value));
    return { mode: 'page', w, h, chartType: data.item.value,
      x: Math.min(PAGE_COLUMNS[breakpoint] - w, Math.max(0, Math.floor(point.x / column))),
      y: Math.max(0, Math.floor(point.y / rowUnit)) };
  };
  const addItem = (data: LibraryDragData, ghost: DropGhost | null) => {
    const { item, component } = data;
    const gaps = pageLayout.gaps;
    if (layoutMode === 'page') {
      // rect.y/h 是**行**单位（nextPageRow 明确了这一点）；chartRect 返回的是像素，
      // 混用会把新控件放到几万行外，画布高度狂飙到 2 万像素、看起来像“拖不进画布”
      const rect = ghost && ghost.mode === 'page'
        ? { x: ghost.x, y: ghost.y, w: ghost.w, h: ghost.h }
        : { x: 0, y: nextPageRow(pageLayout.items) + 1, w: defaultPageSpan(item.value, breakpoint, gaps), h: pageRows(pageMinHeight(item.value)) };
      const config = component ? applyChartComponent({}, component) : {};
      // chart.position 是大屏视图共用的像素坐标，用换算后的值回填，两个视图才对得上
      const px = pagePixelRect(rect, breakpoint, gaps);
      charts.handleAddFromPanel(item, { x: px.x, y: px.y }, withPageRect(config, breakpoint, rect));
      return;
    }
    const bottomPx = allCharts.reduce((max, c) => Math.max(max, chartRect(c).y + chartRect(c).h), 0) + 16;
    const position = ghost && ghost.mode === 'screen' ? { x: ghost.x, y: ghost.y } : { x: 0, y: bottomPx };
    charts.handleAddFromPanel(item, position, component ? applyChartComponent({}, component) : {});
  };
  /** 指针是否落在编辑视口内：落点判定以坐标为准，不依赖 dnd-kit 的 over 注册 */
  const pointerInViewport = (x: number, y: number) => {
    const rect = canvas.canvasRef.current?.getBoundingClientRect();
    return !!rect && x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom;
  };
  /** 当前指针的客户端坐标（实时，而非拖拽起点）—— 换算逻辑见 dragPointer */
  const pointerOf = (e: DragMoveEvent | DragEndEvent) => dragPointer(e.activatorEvent, e.delta);
  const onLibraryDragStart = (e: DragStartEvent) => {
    const data = e.active.data.current as LibraryDragData | undefined;
    if (!data) return;
    dragData.current = data; setLibraryDrag(data);
  };
  const onLibraryDragMove = (e: DragMoveEvent) => {
    const data = dragData.current;
    const point = pointerOf(e);
    if (!data || !point || !pointerInViewport(point.x, point.y)) { setDropGhost(null); setOverCanvas(false); return; }
    setOverCanvas(true);
    setDropGhost(ghostAt(point.x, point.y, data));
  };
  const onLibraryDragEnd = (e: DragEndEvent) => {
    const data = dragData.current;
    dragData.current = null; setLibraryDrag(null); setDropGhost(null); setOverCanvas(false);
    if (!data) return;
    const point = pointerOf(e);
    // 松手时自己算落点：不能因为 over 丢失就把图表静默吞掉（曾经“缩回去”的根因）
    if (point) { if (pointerInViewport(point.x, point.y)) addItem(data, ghostAt(point.x, point.y, data)); return; }
    // 键盘拖拽没有坐标，才回落到 dnd-kit 的 over 判定
    if (e.over?.id === LIBRARY_DROP_ZONE) addItem(data, dropGhost);
  };
  // 控件的唯一配置入口是右侧属性面板：双击/齿轮不再弹出一个只配一半字段的对话框
  const openConfig = (chart: any) => {
    charts.setSelectedChart(chart);
    if (String(chart?.chart_type || '').startsWith('widget_')) {
      setPropertyTab('data'); setRightOpen(true);
      if (window.innerWidth < 1100) setLeftOpen(false);
      return;
    }
    charts.setConfigPanelOpen(true);
  };
  const returnTo = typeof location.state?.from === 'string' && /^\/(?!\/)/.test(location.state.from) && !location.state.from.includes('\\')
    ? location.state.from : '/system/dashboards';
  const layoutResult = layout ? applyLayout(allCharts, layout.style_config, dimensions) : null;
  const packFilters = draftDashboard && (pack || followTheme)
    ? replaceStyles || followTheme ? libraryThemeFilters(draftDashboard.filters, pack || undefined) : applyScreenComponent(draftDashboard.filters, pack!) : null;
  const packPreview = draftDashboard && packFilters ? { ...draftDashboard, filters: packFilters,
    charts: replaceStyles ? allCharts.map(c => ({ ...c, config: clearChartVisualOverrides(c.config) })) : allCharts } : null;
  const editorViewportSize = useViewportSize(canvas.canvasRef);
  const activeRect = selectedChart ? { ...chartRect(selectedChart),
    ...(canvas.draggingChart === selectedChart.id ? canvas.dragPosition : {}),
    ...(canvas.resizingChart === selectedChart.id ? canvas.resizePosition : {}) } : undefined;
  // 选中卡片的屏幕矩形：覆盖层（工具条/手柄）渲染在缩放层之外，尺寸不随缩放变化
  const selectedScreen = activeRect ? canvasRectToScreen(activeRect, dimensions, editorViewportSize, canvas.scale, canvas.panOffset) : null;
  // 空画布引导：「从数据集引入」打开左侧库并切到数据集页签（套用模板是另一个按钮，走模板弹窗）
  const openInsertGuide = () => { setLeftOpen(true); setLibraryTab('datasets'); };
  /**
   * 引入数据集后，把它声明的入参折算成"要补的看板参数 + 要放的控件"。
   *
   * 形状判定不在前端重做：`ds.param_summary` 由服务端 `semantics.param_plan` 随清单下发，
   * 与取数翻译同一份口径（否则面板建议一套、执行一套）。没入参就什么都不弹，
   * 不拿一个空弹窗打扰人；只有"待确认形态"时也弹，因为那是会让人误以为筛选生效的事。
   */
  const proposeParamAssembly = (dataset: any, addedChart: any) => {
    const summaries = dataset?.param_summary || [];
    if (!summaries.length) return;
    const chartsNow = addedChart ? [...allCharts, addedChart] : allCharts;
    const plan = buildAssemblyPlan([dataset], draftDashboard?.page_params || [],
      boundParamKeys(chartsNow), chartsNow.map(c => c.chart_type));
    const actionable = plan.addParams.length + plan.addControls.length + plan.mismatchParams.length + plan.addButtons.length;
    if (!actionable && !plan.pending.length) return;
    const rect = addedChart ? chartRect(addedChart) : null;
    setParamAssembly({
      plan, datasetNames: [dataset.name],
      anchor: { x: 0, y: (rect ? rect.y + rect.h + 12 : 0) },
    });
  };
  /** 确认后才写草稿：参数进 page_params（与 ParamNameSelect 同一份清单），控件带 paramKey 落画布 */
  const applyParamAssembly = (keys: string[], labels: Record<string, string>, withButtons = true) => {
    if (!paramAssembly) return;
    const { plan, anchor } = paramAssembly;
    const wants = plan.addParams.filter(p => keys.includes(p.name));
    if (wants.length) {
      const kept = (draftDashboard?.page_params || []).filter(p => !wants.some(w => w.name === p.name));
      charts.updateMetadata({ page_params: [...kept, ...wants.map(p => ({ ...p, label: labels[p.name] || p.label }))] });
    }
    const controls = plan.addControls.filter(c => keys.includes(c.key));
    // 「搜索/重置」是参数的生效入口，跟着控件排同一行（画布已有则计划里已去重）
    const buttons = withButtons ? plan.addButtons : [];
    // 每个控件按自己的自然尺寸摆位：区间控件要 440，与文本框共用一个宽度会把它挤到只显一半
    const placedSizes = [...controls.map(c => naturalSizeOf(c.control)), ...buttons.map(b => naturalSizeOf(b.control))];
    const positions = suggestControlPositions(controls.length + buttons.length, anchor, placedSizes);
    controls.forEach((c, i) => {
      const label = (labels[c.key] || c.label).trim() || c.label;
      const config: Record<string, any> = { paramKey: c.key, label };
      if (c.options.length) config.options = c.options.map(o => ({ label: o, value: o }));
      charts.handleAddFromPanel({ value: c.control, label, icon: 'Calendar', category: 'widget' }, positions[i], config);
    });
    buttons.forEach((b, i) => charts.handleAddFromPanel(
      { value: b.control, label: b.label, icon: b.control === 'widget_search' ? 'Search' : 'RotateCcw', category: 'widget' },
      positions[controls.length + i], { label: b.label }));
    setParamAssembly(null);
    toast(plan.addControls.length
      ? tr('k_3662ac4e70', { p0: buttons.length ? tr('k_87956547c6', { p0: buttons.map(b => b.label).join('」「') }) : '' })
      : tr('k_9e21e2130a'));
  };
  /**
   * 遗留查询参数 → 看板参数 + 画布控件（当场做完，不再只能去列表页改）。
   * 一个键只留一个输入口：搬走后顶部参数带不再渲染它，录入改由控件承担。
   */
  const convertLegacyParamToControl = (param: DashboardParam, shape: ParamShape) => {
    if (!draftDashboard) return;
    const bottom = allCharts.reduce((max, c) => {
      const r = chartRect(c);
      return Math.max(max, r.y + r.h);
    }, 0);
    const kept = (draftDashboard.params || []).filter(p => p.name !== param.name);
    const nextPage: PageParam[] = [
      ...(draftDashboard.page_params || []).filter(p => p.name !== param.name),
      { name: param.name, label: param.label || param.name, type: shape, default: param.default ?? '',
        ...(param.options?.length ? { options: param.options } : {}) },
    ];
    charts.updateMetadata({ params: kept, page_params: nextPage });
    const [pos] = suggestControlPositions(1, { x: 0, y: bottom + 16 }, naturalSizeOf(controlOfShape(shape)));
    const config: Record<string, any> = { paramKey: param.name, label: param.label || param.name };
    if (param.options?.length) config.options = param.options.map(o => ({ label: o, value: o }));
    charts.handleAddFromPanel({ value: controlOfShape(shape), label: param.label || param.name,
      icon: 'Calendar', category: 'widget' }, pos, config);
    toast(tr('k_0788d35cdb', { p0: param.label || param.name }));
  };
  const layoutPreview = draftDashboard && layoutResult ? { ...draftDashboard, filters: { ...draftDashboard.filters,
    design: { ...draftDashboard.filters.design, canvas: { ...dimensions, ...draftDashboard.filters.design?.canvas, height: layoutResult.height } } },
    charts: allCharts.map(c => ({ ...c, position: layoutResult.positions[c.id] || c.position })) } : null;
  // 控件样式面板的基线 = 主题包 widgets + 已挂控件字模（不含本图覆盖）：
  // 面板必须按“生效值 + 来源”展示，否则用户选了字模看不出来为何没变（本图覆盖优先是既定口径）。
  const selectedIsWidget = !!selectedChart?.chart_type?.startsWith('widget_');
  const selectedWidgetBase = selectedIsWidget && selectedChart
    ? resolveChartDesign(selectedChart.config, design, library.items, selectedChart.chart_type).widget : undefined;
  const selectedWidgetVisName = selectedIsWidget
    ? library.items.find(i => i.code === selectedChart?.config?.vis?.refs?.widgetStyle)?.name : undefined;
  const persistVis = async () => {
    if (!visName.trim() || !draftDashboard || visSaving) return;
    if (visCategory === 'chart_style' && (!selectedChart || selectedChart.chart_type.startsWith('widget_'))) { toast.error(tr('k_6d132f5a9f')); return; }
    if (visCategory === 'kpi_card' && (!selectedChart || !compatible({ category: 'kpi_card' } as VisComponent, selectedChart.chart_type))) { toast.error(tr('k_8427c88b70')); return; }
    setVisSaving(true);
    try {
      const resolved = selectedChart ? resolveChartDesign(selectedChart.config, design, library.items, selectedChart.chart_type) : null;
      const style = visCategory === 'screen_background' ? { backgroundColor: '#f8fafc', ...design.background } : visCategory === 'color_theme' ? { palette: ['#111827', '#374151', '#6b7280', '#9ca3af'], ...(resolved?.visual || design.visual) }
        : visCategory === 'layout_template' ? { grid: { canvasW: dimensions.width, canvasH: dimensions.height,
          positions: allCharts.filter(c => !c.chart_type.startsWith('widget_')).map(c => c.position) } }
        : visCategory === 'theme_pack' ? { ...design.pack, ...design.visual,
          background: design.background, card: design.card,
          charts: { ...design.pack?.charts, ...(selectedChart && !selectedChart.chart_type.startsWith('widget_') ? { [selectedChart.chart_type]: visualConfig(resolved?.config) } : {}) },
          widgets: { ...design.pack?.widgets, ...(selectedChart?.chart_type.startsWith('widget_') ? { [selectedChart.chart_type]: resolved?.config.widgetStyle } : {}) } }
        : { config: visualConfig(resolved?.config || design.card) };
      await createVisComponent({ name: visName.trim(), category: visCategory,
        chart_type: visCategory === 'chart_style' ? selectedChart?.chart_type : undefined,
        style_config: visCategory === 'theme_pack' ? sanitizePack(style) : sanitizeStyle(style) });
      await library.refresh(); setSaveVis(false); toast.success(tr('k_ddcb749860'));
    } catch { toast.error(tr('k_7576edbd5a')); } finally { setVisSaving(false); }
  };
  if (!current || !draftDashboard) return <div className="p-8">{store.loading ? tr('k_37dc7bfce2') : tr('k_317aded866')}<Button variant="link" onClick={() => navigate('/system/dashboards')}>{t("k_53505b1fcd")}</Button></div>;
  // 可写性服务端裁决: 角色授予的可见权不含编辑权 —— 非属主/非 admin 直接拒入编辑器(fail-loud),
  // 后端写接口同样按 check_dashboard_editable 拦截, 双层都不放行
  if (current.editable === false) return (
    <div className="flex h-full flex-col items-center justify-center gap-3 p-8 text-center">
      <p className="text-lg font-medium">{t("k_4b65b2a901")}</p>
      <p className="text-sm text-muted-foreground">{t("k_1a648a577e")}</p>
      <div className="flex items-center gap-2">
        <Button onClick={() => navigate(returnTo)}>{t("k_11d0241540")}</Button>
        <Button variant="outline" onClick={() => navigate(`/system/dashboards/${current.id}`)}>{t("k_157369140c")}</Button>
      </div>
    </div>
  );
  // 没被画布控件驱动的参数 = 页面上会长出顶部输入口的那些（工具栏徒章直接反应该数，让人知道为什么多一行）
  const drivenKeys = boundParamKeys(allCharts);
  const paramsUncontrolled = [...(draftDashboard.params || []), ...(draftDashboard.page_params || [])]
    .filter(p => !drivenKeys.includes(p.name)).length;
  // 预览复用 DashboardRuntimeParams 同一分支，保证「画布上看到的 = 保存后查看页/嵌入页看到的」；
  // container='dropdown' 关掉吸顶，避免在弹窗滚动容器里吸顶压住画布。
  const selectFilterBar = () => {
    charts.setSelection([]);
    setFilterBarSelected(true);
    setRightOpen(true);
    setPropertyTab('appearance');
  };
  const filterBarPreview = draftDashboard ? (
    <DashboardRuntimeParams dashboard={draftDashboard} container="dropdown"
      preview={{ values: previewParamValues, onChange: setPreviewParamValues, selected: filterBarSelected, onSelect: selectFilterBar }} />
  ) : null;
  // 预览弹窗里的筛选栏不挂选中态与点选回调（避免弹窗里出编辑选中框）
  const filterBarModalPreview = draftDashboard ? (
    <DashboardRuntimeParams dashboard={draftDashboard} container="dropdown"
      preview={{ values: previewParamValues, onChange: setPreviewParamValues }} />
  ) : null;
  return <div className="flex h-screen flex-col overflow-hidden bg-background">
    <EditorToolbar dashboardName={draftDashboard.name} scale={canvas.scale} canvasSize={dimensions}
      layoutMode={layoutMode} onLayoutMode={setLayoutMode} breakpoint={breakpoint} onBreakpoint={setBreakpoint} onResetPage={resetPage} onCapturePage={capturePage}
      hasUnsavedChanges={hasUnsavedChanges} pendingCount={charts.pendingCount} pendingNewCount={allCharts.filter(c => c.id < 0).length}
      pendingChangeCount={charts.pendingChangeCount} pendingDeleteCount={charts.pendingDeleteCount}
      onOpenChanges={() => setChangesOpen(true)}
      leftPanelOpen={leftOpen} rightPanelOpen={rightOpen} onZoomIn={canvas.zoomIn} onZoomOut={canvas.zoomOut} onResetZoom={canvas.resetZoom}
      onActualSize={() => canvas.zoomTo(1)} canUndo={charts.canUndo} canRedo={charts.canRedo} onUndo={charts.undo} onRedo={charts.redo} panMode={panMode} onPanMode={setPanMode}
      onOpenTemplates={() => charts.setTemplatesOpen(true)} onSave={() => void charts.saveAllChanges()} onExit={() => navigate(returnTo)}
      onOpenParams={() => setParamsOpen(true)} paramsUncontrolled={paramsUncontrolled}
      onOpenSourceSwitch={() => setSourceSwitchOpen(true)}
      onOpenLeftPanel={() => { setLeftOpen(true); if (window.innerWidth < 1100) setRightOpen(false); }} onOpenRightPanel={() => { setRightOpen(true); if (window.innerWidth < 1100) setLeftOpen(false); }} saving={saving}
      showGrid={showGrid} onToggleGrid={() => setShowGrid(v => !v)} onPreview={() => setPreview(true)}
      showRulers={showRulers} onToggleRulers={() => setShowRulers(v => !v)}
      interactionMode={charts.interactionMode} onInteractionMode={charts.setInteractionMode}
      snapEnabled={canvas.snapEnabled} onToggleSnap={() => canvas.setSnapEnabled(v => !v)}
      onUseLibrary={() => { if (!themePackFor(theme, library.items)) { toast.error(tr('k_94d3d2cc12')); return; } setPack(null); setReplaceStyles(true); setFollowTheme(true); }}
      onSaveVis={() => { setVisName(''); setVisCategory(selectedChart ? 'chart_style' : 'screen_background'); setSaveVis(true); }} />
    <DndContext sensors={sensors} collisionDetection={pointerWithin} onDragStart={onLibraryDragStart} onDragMove={onLibraryDragMove} onDragEnd={onLibraryDragEnd}
      onDragCancel={() => { dragData.current = null; setLibraryDrag(null); setDropGhost(null); setOverCanvas(false); }}>
    <div className={`relative flex min-h-0 flex-1 ${saving ? 'pointer-events-none opacity-70' : ''}`}>
      <ComponentLibrary design={design} allCharts={allCharts} selectedChart={selectedChart} isOpen={leftOpen} onClose={() => setLeftOpen(false)}
        tab={libraryTab} onTab={setLibraryTab}
        onAddItem={(item, component) => addItem({ item, component }, null)}
        onSelectChart={chart => { setFilterBarSelected(false); charts.handleSelectElement(chart); }} onApplyVis={applyVis} layoutMode={layoutMode} dirtyIds={charts.dirtyIds} onLayerAction={layerAction}
        onAddFromDataset={(ds) => {
          // 从数据集引入: 放在现有图表下方, 预设随数据集 chart_preset 搬入
          const added = charts.handleAddFromDataset(ds, { x: 0, y: allCharts.reduce((bottom, c) => Math.max(bottom, chartRect(c).y + chartRect(c).h), 0) + 16 });
          proposeParamAssembly(ds, added);
        }} />
      {layoutMode === 'page' ? <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        <div className="px-4 py-2 text-xs text-muted-foreground border-b" role="status">
          {!draftDashboard.filters?.design?.page ? tr('k_891c392c30') : pageLayout.items.some(item => item.automatic) ? tr('k_9250ab6061', { p0: PAGE_LABELS[breakpoint] }) : tr('k_e04e2b74b7', { p0: PAGE_LABELS[breakpoint] })}
          {' '}{tr('k_058241f4f7')}{' '}{PAGE_WIDTHS[breakpoint]}{tr('k_3acd2547ff')}</div>
        {filterBarPreview}
        <PageLayoutEditor key={`${dashboardId}:${breakpoint}`} dashboard={draftDashboard} items={library.items} breakpoint={breakpoint} selectedIds={charts.selectedIds} canvas={canvas} showGrid={showGrid} panMode={panMode} interactive={interactive}
          entranceReplay={motionReplay}
          showRulers={showRulers} onInsertFromLibrary={openInsertGuide} onOpenTemplates={() => charts.setTemplatesOpen(true)}
          dropRef={canvasDropRef} dropGhost={dropGhost?.mode === 'page' ? dropGhost : null}
          onSelect={(chart, e) => { setFilterBarSelected(false); charts.handleSelectElement(chart, e); }} onConfig={openConfig} onDelete={charts.handleDeleteSelected}
          onChange={items => charts.updatePageLayout(breakpoint, items)} />
      </div> : <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        {filterBarPreview}
      <div ref={canvasDropRef} className="adh-canvas-viewport relative min-h-0 min-w-0 flex-1 overflow-hidden"
        data-panning={panMode || canvas.spaceHeld || undefined} data-drag-over={overCanvas || undefined}
        style={{ touchAction: 'none', userSelect: 'none', ...backdropStyle(), ...dotBackgroundStyle(dimensions.gridSize) }}
        onPointerDownCapture={canvas.handlePanStart}>
        <DashboardCanvas ref={canvas.surfaceRef} dashboard={draftDashboard} items={library.items} showGrid={showGrid} draft interactive={interactive}
          entranceReplay={motionReplay}
          style={{ position: 'absolute', left: '50%', top: '50%', marginLeft: -dimensions.width / 2, marginTop: -dimensions.height / 2,
            transform: `translate(${canvas.panOffset.x}px, ${canvas.panOffset.y}px) scale(${canvas.scale})`, transformOrigin: 'center',
            boxShadow: `0 0 0 1px ${CANVAS_COLORS.surfaceBorder}, ${CANVAS_COLORS.surfaceShadow}` }}
          renderChart={(chart, card, enter) => {
            const dragging = canvas.draggingChart === chart.id, resizing = canvas.resizingChart === chart.id, selected = selectedChart?.id === chart.id;
            const original = chartRect(chart);
            const p = { ...original, ...(dragging ? canvas.dragPosition : {}), ...(resizing ? canvas.resizePosition : {}) };
            return <div key={chart.id} data-chart-id={chart.id} data-selected={charts.selectedIds.includes(chart.id) || undefined}
              className={`adh-cell adh-editable-card absolute left-0 top-0 ${(panMode || canvas.spaceHeld) ? '' : 'cursor-move'}`}
              style={{ transform: `translate3d(${p.x}px, ${p.y}px, 0)`, width: p.w, height: p.h, zIndex: selected ? 10 : 1,
                willChange: dragging ? 'transform' : undefined, touchAction: 'none' }}
              onPointerDown={e => canvas.handleDragStart(e, chart.id)} onDoubleClick={() => { if (!panMode) openConfig(chart); }}>
              <div className={`pointer-events-none relative min-h-0 ${enter}`} style={{ width: original.w, height: original.h,
                transformOrigin: 'top left', transform: resizing ? `scale(${p.w / original.w}, ${p.h / original.h})` : undefined }}>{card}</div>
            </div>;
          }}>
          {dropGhost && dropGhost.mode === 'screen' && <div aria-label={t("k_b8c46b58a6")} className="pointer-events-none absolute border-2 border-dashed bg-primary/10"
            style={{ left: dropGhost.x, top: dropGhost.y, width: dropGhost.w, height: dropGhost.h, borderColor: CANVAS_COLORS.dropGhostBorder }} />}
          {canvas.guides.map(g => <div key={`${g.axis}-${g.value}`} className="pointer-events-none absolute z-20"
            style={{ background: CANVAS_COLORS.guide,
              ...(g.axis === 'x' ? { left: g.value, top: 0, width: 1 / canvas.scale, height: dimensions.height } : { top: g.value, left: 0, height: 1 / canvas.scale, width: dimensions.width }) }} />)}
          {/* 大屏模式的间距读数（对齐线由上面的 canvas.guides 给）：与 page 模式同一套 computeAlignHints，
              不另写一套“差多少 px”判断；只在拖动/缩放时出现 */}
          {activeRect && (canvas.draggingChart != null || canvas.resizingChart != null) && computeAlignHints(
            activeRect, allCharts.filter(c => c.id !== selectedChart?.id).map(c => chartRect(c)), dimensions,
          ).gaps.map((g, i) => <span key={`gap-${i}`} aria-hidden
            className={`pointer-events-none absolute z-30 -translate-x-1/2 -translate-y-1/2 whitespace-nowrap rounded px-1 py-px font-mono text-[10px] leading-tight shadow-sm ${
              g.equal ? 'bg-primary/10 text-primary ring-1 ring-primary/30' : 'bg-background/85 text-muted-foreground ring-1 ring-border/70'}`}
            style={g.axis === 'x' ? { left: (g.from + g.to) / 2, top: g.at } : { top: (g.from + g.to) / 2, left: g.at }}>{Math.round(g.value)}</span>)}
        </DashboardCanvas>
        {allCharts.length === 0 && <div className="pointer-events-none absolute inset-0 flex items-center justify-center p-6">
          <div className="pointer-events-auto max-w-sm rounded-lg border bg-background/95 p-4 text-center shadow-sm">
            <p className="text-sm font-medium">{t("k_36757afa88")}</p>
            <p className="mt-1 text-xs text-muted-foreground">{t("k_4a45a3b0b8")}</p>
            <div className="mt-3 flex justify-center gap-2">
              <Button size="sm" variant="outline" onClick={openInsertGuide}>{t("k_e0a423f4a7")}</Button>
              <Button size="sm" variant="outline" onClick={() => charts.setTemplatesOpen(true)}>{t("k_e360c4fd5b")}</Button>
            </div>
          </div>
        </div>}
        {selectedScreen && selectedChart && <SelectionOverlay screen={selectedScreen} size={activeRect ?? undefined} minimum={minSizeOf(selectedChart.chart_type)}
          readout={activeRect ? `${Math.round(activeRect.w)}×${Math.round(activeRect.h)}` : undefined}
          onConfig={() => openConfig(selectedChart)} onDelete={() => charts.handleDeleteSelected(selectedChart)}
          onResizeStart={e => canvas.handleResizeStart(e, selectedChart.id)}
          onNudge={(dx, dy) => { const r = chartRect(selectedChart); charts.handleResizeEnd(selectedChart.id, { ...r, w: r.w + dx, h: r.h + dy }); }} />}
        <CanvasRulers canvas={dimensions} scale={canvas.scale} pan={canvas.panOffset} active={activeRect} visible={showRulers} />
        <CanvasHint
          text={activeRect ? `X ${Math.round(activeRect.x)} · Y ${Math.round(activeRect.y)} · W ${Math.round(activeRect.w)} · H ${Math.round(activeRect.h)}` : tr('k_a0def04e43')}
          extra={canvas.snapEnabled ? tr('k_84ab309a76', { p0: dimensions.gridSize }) : tr('k_abc753e9d4')} />
      </div></div>}
      <PropertyPanel pageBreakpoint={layoutMode === 'page' ? breakpoint : undefined} pageRect={pageLayout.items.find(item => item.chart.id === selectedChart?.id)?.rect} pageGaps={pageLayout.gaps}
        onPageGapChange={gapValue => charts.updatePage({ gap: { ...pageLayout.gaps, [breakpoint]: gapValue } })}
        onResetPage={resetPage} isOpen={rightOpen} onClose={() => setRightOpen(false)} selectedChart={filterBarSelected ? null : selectedChart}
        selectedElementType={filterBarSelected ? 'filterBar' : selectedElementType}
        canvasSize={dimensions} setCanvasSize={size => charts.updateCanvas(size)} canvasBgColor={design.background.backgroundColor || ''}
        setCanvasBgColor={color => charts.updateCanvas({ backgroundColor: color })} gridSize={dimensions.gridSize} setGridSize={gridSize => charts.updateCanvas({ gridSize })}
        scale={canvas.scale} setScale={canvas.zoomTo} allCharts={allCharts} isNewChart={charts.isNewChart}
        onPropertyChange={charts.handlePropertyChange} onPositionChange={(id, axis, value) => {
          if (layoutMode === 'screen') { charts.handlePositionChange(id, axis, value); return; }
          const item = pageLayout.items.find(item => item.chart.id === id);
          if (item && Number.isFinite(value)) charts.updatePageLayout(breakpoint, movePageItem(pageLayout.items, id, { ...item.rect, [axis]: value }, breakpoint, pageLayout.gaps));
        }} onWidgetConfigChange={charts.handleWidgetConfigChange} onWidgetI18nChange={charts.handleWidgetI18nChange}
        onNameI18nChange={charts.handleChartNameI18nChange}
        onDelete={charts.handleDeleteSelected} onChartConfig={openConfig} tab={propertyTab} onTab={setPropertyTab}
        pageParams={draftDashboard.page_params || []}
        widgetStyleBase={selectedWidgetBase} widgetVisName={selectedWidgetVisName}
        onCreatePageParam={param => charts.updateMetadata({
          page_params: [...(draftDashboard.page_params || []).filter(p => p.name !== param.name), param],
        })}
        /* 板级动效挂载：与左侧字模库拖放同一个 updateMetadata(filters) 通道，不另起一套写入口 */
        filters={draftDashboard.filters}
        onReplayMotion={() => setMotionReplay(n => n + 1)}
        onFiltersChange={nextFilters => charts.updateMetadata({ filters: nextFilters })}
        dashboardParams={draftDashboard.params || []}
        onDashboardParamsChange={next => charts.updateMetadata(next)}
        onOpenParamsManager={() => setParamsOpen(true)}
        onSelectFilterBar={selectFilterBar} />
    </div>
    {/* dropAnimation={null}：这是「松手即新建」而不是「换位」，留着默认落点动画会看起来像弹回库里 */}
    <DragOverlay dropAnimation={null}>{libraryDrag && <div className="rounded-md border bg-background px-2 py-1 text-xs shadow-lg">{libraryDrag.item.label}</div>}</DragOverlay>
    </DndContext>
    <ChartConfigPanel open={charts.configPanelOpen} chart={selectedChart} onClose={() => charts.setConfigPanelOpen(false)} onSave={charts.handleSaveChartConfig} />
    <DashboardSourceSwitchDialog open={sourceSwitchOpen} charts={allCharts}
      onCancel={() => setSourceSwitchOpen(false)} onApply={applySourceSwitch} />
    <DatasetParamAssemblyDialog open={!!paramAssembly} plan={paramAssembly?.plan || EMPTY_PLAN}
      datasetNames={paramAssembly?.datasetNames || []}
      onCancel={() => setParamAssembly(null)} onConfirm={applyParamAssembly} />
    <Dialog open={paramsOpen} onOpenChange={open => !open && setParamsOpen(false)}>
      <DialogContent className="max-h-[88vh] w-[min(880px,95vw)] overflow-auto">
        <DialogHeader><DialogTitle>{t("k_9c967cfb7e")}</DialogTitle>
          <DialogDescription>{t("k_2811e04279")}</DialogDescription></DialogHeader>
        <DashboardParamsManager params={draftDashboard.params || []} pageParams={draftDashboard.page_params || []}
          charts={allCharts} onChange={next => charts.updateMetadata(next)} onConvertToControl={convertLegacyParamToControl}
          filterBar={filterBarConfigOf(draftDashboard.filters)}
          onFilterBarChange={fb => charts.updateMetadata({ filters: { ...draftDashboard.filters, filterBar: fb } })} />
        <DialogFooter><Button size="sm" variant="outline" onClick={() => setParamsOpen(false)}>{t("k_6c14bd7f6f")}</Button>
          <Button size="sm" onClick={() => { setParamsOpen(false); void charts.saveAllChanges(); }}>{t("k_3fab71cb32")}</Button></DialogFooter>
      </DialogContent>
    </Dialog>
    <DashboardTemplates open={charts.templatesOpen} onClose={() => charts.setTemplatesOpen(false)} items={library.items} onApply={async template => {
      const applyTemplate = async () => {
        const newId = await charts.createFromTemplate(template); approveNavigation(); navigate(`/dashboard/editor/${newId}`);
      };
      // 创建模板看板会离开当前草稿：有未保存变更时先问，不默默丢弃
      if (hasUnsavedChanges) {
        askConfirm(tr('k_9642b3104c'), tr('k_b6c43a6ac9'), tr('k_a548a3986e'), () => { void applyTemplate(); });
        return;
      }
      void applyTemplate();
    }} />
    <Dialog open={preview} onOpenChange={setPreview}><DialogContent className="max-w-[95vw] h-[90vh] flex flex-col"><DialogHeader><DialogTitle>{t("k_1525ef5f38")}</DialogTitle><DialogDescription>{t("k_e41b875897")}</DialogDescription></DialogHeader>
      <div className="flex gap-2">
        <select aria-label={t("k_af09ea30be")} className="rounded border bg-background p-1" value={layoutMode} onChange={e => setLayoutMode(e.target.value as 'page' | 'screen')}><option value="page">{t("k_56cb71ddba")}</option><option value="screen">{t("k_a20fe87020")}</option></select>
        {layoutMode === 'page' && <select aria-label={t("k_4a577b96e0")} className="rounded border bg-background p-1" value={breakpoint} onChange={e => setBreakpoint(e.target.value as PageBreakpoint)}>{Object.entries(PAGE_LABELS).map(([bp, label]) => <option value={bp} key={bp}>{label} · {PAGE_WIDTHS[bp as PageBreakpoint]}px</option>)}</select>}
      </div>
      {filterBarModalPreview}
      <div className="min-h-0 min-w-0 flex-1 overflow-auto">{layoutMode === 'page' ? <div className="mx-auto" style={{ width: PAGE_WIDTHS[breakpoint] }}><ResponsiveDashboardCanvas dashboard={draftDashboard} items={library.items} draft breakpoint={breakpoint} /></div> : <FittedDashboardCanvas dashboard={draftDashboard} items={library.items} draft />}</div></DialogContent></Dialog>
    <Dialog open={!!pack || followTheme} onOpenChange={() => { setPack(null); setFollowTheme(false); }}><DialogContent><DialogHeader><DialogTitle>{pack ? tr('k_1dbb485d58', { p0: pack.name }) : tr('k_910ab1f2c2')}</DialogTitle><DialogDescription>{tr('k_ab2f79f781')}{followTheme ? tr('k_986fbd8741') : ''}{tr('k_a327418ce0')}</DialogDescription></DialogHeader>
      {packPreview && <DashboardThumbnail dashboard={packPreview} items={library.items} />}
      <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={replaceStyles} onChange={e => setReplaceStyles(e.target.checked)} />{t("k_2ea0400e6c")}</label>
      <DialogFooter><Button variant="outline" onClick={() => { setPack(null); setFollowTheme(false); }}>{t("k_4d0b4688c7")}</Button><Button disabled={saving} onClick={() => {
        charts.transaction(() => {
          if (packFilters) charts.updateMetadata({ filters: packFilters });
          if (replaceStyles) for (const chart of allCharts) charts.updateLocalChart(chart.id, { config: clearChartVisualOverrides(chart.config) });
        });
        setPack(null); setFollowTheme(false);
      }}>{t("k_1595f3f3da")}</Button></DialogFooter></DialogContent></Dialog>
    <Dialog open={!!layout} onOpenChange={() => setLayout(null)}><DialogContent><DialogHeader><DialogTitle>{tr('k_f3ced0b601')}{layout?.name}</DialogTitle><DialogDescription>{t("k_f735677f23")}</DialogDescription></DialogHeader>
      {layoutPreview && <DashboardThumbnail dashboard={layoutPreview} items={library.items} />}
      <DialogFooter><Button variant="outline" onClick={() => setLayout(null)}>{t("k_4d0b4688c7")}</Button><Button onClick={() => {
        if (!layout || !layoutResult) return;
        const filters = applyScreenComponent(draftDashboard.filters, layout);
        charts.transaction(() => {
          for (const [id, position] of Object.entries(layoutResult.positions)) charts.updateLocalChart(Number(id), { position });
          charts.updateMetadata({ filters: { ...filters, design: { ...filters.design, canvas: { ...dimensions, ...filters.design?.canvas, height: layoutResult.height } } } });
        });
        setLayout(null);
      }}>{t("k_49450ed37d")}</Button></DialogFooter></DialogContent></Dialog>
    <Dialog open={saveVis} onOpenChange={open => { if (!visSaving) setSaveVis(open); }}><DialogContent><DialogHeader><DialogTitle>{t("k_bc21a6255a")}</DialogTitle><DialogDescription>{t("k_7a801aade9")}</DialogDescription></DialogHeader>
      <Input aria-label={t("k_7bfbf91d75")} placeholder={t("k_7bfbf91d75")} value={visName} onChange={e => setVisName(e.target.value)} />
      <select aria-label={t("k_2551e47168")} className="rounded border bg-background p-2" value={visCategory} onChange={e => setVisCategory(e.target.value as VisCategory)}>
        {VIS_CATEGORIES.filter(c => (selectedChart || !['chart_style', 'kpi_card'].includes(c.id))).map(c => <option key={c.id} value={c.id}>{c.label}</option>)}
      </select><DialogFooter><Button disabled={visSaving || !visName.trim()} onClick={persistVis}>{visSaving ? tr('k_6644f06197') : tr('k_a660caff99')}</Button></DialogFooter>
    </DialogContent></Dialog>
    <Dialog open={!!confirmAction} onOpenChange={open => { if (!open) setConfirmAction(null); }}>
      <DialogContent><DialogHeader><DialogTitle>{confirmAction?.title}</DialogTitle><DialogDescription>{confirmAction?.description}</DialogDescription></DialogHeader>
        <DialogFooter><Button variant="outline" onClick={() => setConfirmAction(null)}>{t("k_4d0b4688c7")}</Button>
          <Button onClick={() => { const action = confirmAction; setConfirmAction(null); action?.run(); }}>{confirmAction?.actionLabel}</Button></DialogFooter>
      </DialogContent></Dialog>
    {/* 变更清单：只一个 badge 无法知道改了什么，点开可逐项跳转选中 */}
    <Dialog open={changesOpen} onOpenChange={setChangesOpen}>
      <DialogContent className="max-h-[80vh] w-[min(560px,95vw)]"><DialogHeader><DialogTitle>{tr('k_82e83e33c7')}{charts.pendingCount})</DialogTitle>
        <DialogDescription>{t("k_fb811805e7")}</DialogDescription></DialogHeader>
        <div className="min-h-0 flex-1 space-y-3 overflow-auto text-sm">
          {charts.pendingNewCount > 0 && <ChangeGroup title={tr('k_30a4745f83', { p0: charts.pendingNewCount })} charts={allCharts.filter(c => c.id < 0)} onPick={chart => { charts.handleSelectElement(chart); setChangesOpen(false); }} />}
          {charts.pendingChangeCount > 0 && <ChangeGroup title={tr('k_28b7aa01c3', { p0: charts.dirtyIds.length })} charts={allCharts.filter(c => charts.dirtyIds.includes(c.id))} onPick={chart => { charts.handleSelectElement(chart); setChangesOpen(false); }} />}
          {charts.pendingDeleteCount > 0 && <p className="text-xs text-muted-foreground">{tr('k_55c79e5bb2')}{charts.pendingDeleteCount} {tr('k_95b2c88355')}</p>}
          {Object.keys(charts.draftMetadataKeys || {}).length > 0 && <p className="text-xs text-muted-foreground">{tr('k_1602c97150')}{(charts.draftMetadataKeys || []).join('、')}</p>}
          {!charts.pendingCount && <p className="text-xs text-muted-foreground">{t("k_f6492cadd1")}</p>}
        </div>
      </DialogContent></Dialog>
  </div>;
}
