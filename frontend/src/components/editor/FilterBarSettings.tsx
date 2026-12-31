/**
 * 顶部筛选栏属性面板：选中画布上方的筛选栏（`DashboardRuntimeParams`）后在此编辑样式与布局。
 *
 * 口径：
 * - 所有配置写入 `filters.filterBar`（`sanitizeFilterBarConfig` 白名单净化），渲染唯一出口是
 *   `DashboardRuntimeParams` —— 编辑器预览、查看页、嵌入页消费同一份，不做第二套样式分支；
 * - 筛选项目的显隐/顺序只写 `hiddenParams`/`paramOrder`（不改参数定义）；
 * - 改显示名按 `name` 精准 map 原 `params`/`page_params` 项只改 `label`，绝不经文本框模型重建
 *   `default`（避免把 `{days:30}` 这类对象默认值改坏，与 DashboardParamsManager 同一教训）；
 * - 全部使用语义色（bg-background/text-foreground/text-muted-foreground），不写 dark: 变体。
 */
import { ArrowDown, ArrowUp, RotateCcw, SlidersHorizontal } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Separator } from '@/components/ui/separator';
import { Slider } from '@/components/ui/slider';
import { Switch } from '@/components/ui/switch';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import {
  filterBarCandidateNames, filterBarConfigOf, sanitizeFilterBarConfig,
  type FilterBarAlign, type FilterBarWrap,
} from '@/lib/dashboardDesign';
import { boundParamKeys } from '@/lib/dashboardParamAssembly';
import type { DashboardParam, PageParam } from '@/stores/dashboardStore';

export interface FilterBarSettingsProps {
  filters: any;
  onFiltersChange: (filters: any) => void;
  dashboardParams?: DashboardParam[];
  pageParams?: PageParam[];
  allCharts?: { chart_type?: string; config?: any }[];
  onParamsChange?: (next: { params: DashboardParam[]; page_params: PageParam[] }) => void;
  onOpenParamsManager?: () => void;
}

const hexOf = (v: string | undefined, fallback: string) => (/^#[0-9a-fA-F]{6}$/.test(v || '') ? v! : fallback);

function ColorField({ label, value, fallback, onChange }: {
  label: string; value: string; fallback: string; onChange: (next: string) => void;
}) {
  return (
    <div className="space-y-1">
      <div className="flex items-center justify-between">
        <Label className="text-xs font-normal">{label}</Label>
        <button type="button" aria-label={`清除${label}`} disabled={!value}
          onClick={() => onChange('')}
          className="text-[10px] text-muted-foreground hover:text-foreground disabled:opacity-40">清除</button>
      </div>
      <div className="flex items-center gap-2">
        <input type="color" aria-label={`${label}取色器`} className="h-7 w-7 shrink-0 cursor-pointer rounded border"
          value={hexOf(value, fallback)} onChange={e => onChange(e.target.value)} />
        <Input aria-label={label} className="h-7 flex-1 font-mono text-xs"
          value={value || ''} placeholder="默认" onChange={e => onChange(e.target.value)} />
      </div>
    </div>
  );
}

function SliderNumberField({ label, value, min, max, step = 1, unit = 'px', onChange }: {
  label: string; value: number; min: number; max: number; step?: number; unit?: string;
  onChange: (next: number) => void;
}) {
  return (
    <div className="space-y-1">
      <div className="flex items-center justify-between">
        <Label className="text-xs font-normal">{label}</Label>
        <span className="font-mono text-[10px] text-muted-foreground">{value}{unit}</span>
      </div>
      <div className="flex items-center gap-2">
        <Slider aria-label={`${label}滑杆`} className="flex-1" min={min} max={max} step={step}
          value={[value]} onValueChange={([v]) => onChange(v)} />
        <Input type="number" aria-label={label} className="h-7 w-16 text-xs" min={min} max={max} step={step}
          value={value} onChange={e => { if (e.target.value !== '' && Number.isFinite(Number(e.target.value))) onChange(Number(e.target.value)); }} />
      </div>
    </div>
  );
}

export default function FilterBarSettings({
  filters, onFiltersChange, dashboardParams = [], pageParams = [], allCharts = [], onParamsChange, onOpenParamsManager,
}: FilterBarSettingsProps) {
  const fb = filterBarConfigOf(filters);

  const writeFb = (raw: Record<string, any>) => {
    const next: Record<string, any> = { ...fb, ...raw };
    // 显式传 undefined 表示清回默认（如 controlWidth/paddingY 不存键）
    for (const k of Object.keys(raw)) if (raw[k] === undefined) delete next[k];
    onFiltersChange({ ...filters, filterBar: sanitizeFilterBarConfig(next) });
  };

  const patchLabel = (name: string, label: string) => {
    if (!onParamsChange) return;
    const inPage = pageParams.some(p => p.name === name);
    // 与 uncontrolledParams 一致：同名时 page_params 那份生效，避免改到不生效的命名空间
    const params = !inPage ? dashboardParams.map(p => (p.name === name ? { ...p, label } : p)) : dashboardParams;
    const pageNext = pageParams.map(p => (p.name === name ? { ...p, label } : p));
    onParamsChange({ params, page_params: pageNext });
  };

  const labelByName = new Map<string, string>();
  const readonlyByName = new Map<string, boolean>();
  for (const p of dashboardParams) { labelByName.set(p.name, p.label || p.name); readonlyByName.set(p.name, false); }
  for (const p of pageParams) { labelByName.set(p.name, p.label || p.name); readonlyByName.set(p.name, !!p.readonly); }

  const names = filterBarCandidateNames(
    [...dashboardParams.map(p => p.name), ...pageParams.map(p => p.name)],
    boundParamKeys(allCharts || []),
    fb.paramOrder,
  );

  const toggleVisible = (name: string, visible: boolean) => {
    const hiddenParams = visible ? fb.hiddenParams.filter(n => n !== name) : Array.from(new Set([...fb.hiddenParams, name]));
    writeFb({ hiddenParams });
  };
  const moveItem = (index: number, delta: number) => {
    const target = index + delta;
    if (target < 0 || target >= names.length) return;
    const next = [...names];
    const [moved] = next.splice(index, 1);
    next.splice(target, 0, moved);
    writeFb({ paramOrder: next });
  };

  const resetStyle = () => {
    const cleaned: Record<string, any> = { ...fb };
    delete cleaned.paddingY;
    delete cleaned.controlWidth;
    writeFb({
      ...cleaned,
      backgroundColor: '', textColor: '', labelColor: '', borderColor: '',
      showBorder: true, borderRadius: 0, paddingX: 16, paddingY: undefined,
      controlHeight: 32, fontSize: 12, gap: 16, controlWidth: undefined,
      align: 'between', wrap: 'wrap',
      showQueryButton: true, showResetButton: true, queryLabel: '', resetLabel: '',
    });
  };

  return (
    <div className="space-y-4" data-testid="filter-bar-settings">
      <div className="rounded-md border bg-muted/30 p-2.5 text-[11px] leading-relaxed text-muted-foreground">
        此处修改即时反映在上方预览，<span className="text-foreground">保存看板后</span>在查看页与嵌入页同步生效。点选其他图表或画布空白处可返回对应属性。
      </div>

      <section className="space-y-3" aria-label="筛选栏显示与布局">
        <div className="flex items-center gap-2 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
          <SlidersHorizontal className="h-3 w-3" />显示与布局
        </div>

        <div className="flex items-center justify-between gap-2">
          <Label className="text-xs">在页面显示筛选栏</Label>
          <Switch aria-label="在页面显示筛选栏" checked={fb.visible} onCheckedChange={v => writeFb({ visible: v })} />
        </div>
        {!fb.visible && (
          <p role="status" className="rounded border border-dashed p-2 text-[11px] text-muted-foreground">
            已隐藏：查看页/嵌入页不显示这条顶部筛选栏；编辑器里保留虚线占位供你点回此处恢复。
          </p>
        )}

        <div className="flex items-center justify-between gap-2">
          <Label className="text-xs" title="开启后用紧凑横排（含「全部」选项与时间预设）；关闭走经典参数带">紧凑筛选栏模式</Label>
          <Switch aria-label="紧凑筛选栏模式" checked={fb.enabled} onCheckedChange={v => writeFb({ enabled: v })} />
        </div>
        <div className="flex items-center justify-between gap-2">
          <Label className="text-xs">吸顶固定（滚动时保持可见）</Label>
          <Switch aria-label="筛选栏吸顶" checked={fb.sticky} onCheckedChange={v => writeFb({ sticky: v })} />
        </div>
        <div className="flex items-center justify-between gap-2">
          <Label className="text-xs">改参数后自动查询（防抖 400ms）</Label>
          <Switch aria-label="参数变更自动查询" checked={fb.autoApply} onCheckedChange={v => writeFb({ autoApply: v })} />
        </div>
        <div className="flex items-center justify-between gap-2">
          <Label className="text-xs">显示最近更新时间</Label>
          <Switch aria-label="显示最近更新时间" checked={fb.showUpdatedAt} onCheckedChange={v => writeFb({ showUpdatedAt: v })} />
        </div>

        <div className="space-y-1">
          <div className="flex items-center justify-between">
            <Label htmlFor="fb-subtitle" className="text-xs font-normal">筛选栏说明文字</Label>
            {fb.subtitle !== '' && (
              <button type="button" className="text-[10px] text-muted-foreground hover:text-foreground"
                onClick={() => writeFb({ subtitle: '' })}>清空</button>
            )}
          </div>
          <Input id="fb-subtitle" aria-label="筛选栏说明文字" className="h-8 text-xs"
            value={fb.subtitle} placeholder="留空则不显示说明；默认回退页面副标题"
            onChange={e => writeFb({ subtitle: e.target.value })} />
        </div>

        <div className="space-y-1">
          <Label className="text-xs">排布对齐</Label>
          <Select value={fb.align} onValueChange={v => writeFb({ align: v as FilterBarAlign })}>
            <SelectTrigger aria-label="排布对齐" className="h-8 text-xs"><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="between" className="text-xs">两端对齐（参数靠左，按钮靠右）</SelectItem>
              <SelectItem value="left" className="text-xs">整体靠左</SelectItem>
              <SelectItem value="center" className="text-xs">整体居中</SelectItem>
              <SelectItem value="right" className="text-xs">整体靠右</SelectItem>
            </SelectContent>
          </Select>
        </div>

        <div className="space-y-1">
          <Label className="text-xs">换行方式</Label>
          <Select value={fb.wrap} onValueChange={v => writeFb({ wrap: v as FilterBarWrap })}>
            <SelectTrigger aria-label="换行方式" className="h-8 text-xs"><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="wrap" className="text-xs">自动换行（窄屏折行）</SelectItem>
              <SelectItem value="nowrap" className="text-xs">保持单行（超出横向滚动）</SelectItem>
            </SelectContent>
          </Select>
        </div>
      </section>

      <Separator />

      <section className="space-y-3" aria-label="筛选栏外观">
        <div className="flex items-center justify-between">
          <span className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">外观配色</span>
          <Button type="button" variant="link" size="sm" className="h-auto p-0 text-[11px]" onClick={resetStyle}>
            <RotateCcw className="mr-1 h-3 w-3" />恢复默认样式
          </Button>
        </div>
        <ColorField label="筛选栏背景色" value={fb.backgroundColor} fallback="#ffffff" onChange={backgroundColor => writeFb({ backgroundColor })} />
        <ColorField label="筛选栏文字色" value={fb.textColor} fallback="#111827" onChange={textColor => writeFb({ textColor })} />
        <ColorField label="参数标签颜色" value={fb.labelColor} fallback="#6b7280" onChange={labelColor => writeFb({ labelColor })} />

        <div className="flex items-center justify-between gap-2 pt-1">
          <Label className="text-xs">显示底部分隔线</Label>
          <Switch aria-label="显示底部分隔线" checked={fb.showBorder} onCheckedChange={showBorder => writeFb({ showBorder })} />
        </div>
        {fb.showBorder && (
          <ColorField label="底部分隔线颜色" value={fb.borderColor} fallback="#e5e7eb" onChange={borderColor => writeFb({ borderColor })} />
        )}
        <SliderNumberField label="圆角" value={fb.borderRadius} min={0} max={40} onChange={borderRadius => writeFb({ borderRadius })} />
      </section>

      <Separator />

      <section className="space-y-3" aria-label="筛选栏尺寸与间距">
        <span className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">尺寸与间距</span>
        <SliderNumberField label="控件高度" value={fb.controlHeight} min={24} max={64} onChange={controlHeight => writeFb({ controlHeight })} />
        <SliderNumberField label="字体大小" value={fb.fontSize} min={10} max={20} onChange={fontSize => writeFb({ fontSize })} />

        <div className="space-y-1">
          <div className="flex items-center justify-between">
            <Label htmlFor="fb-control-width" className="text-xs font-normal">控件统一宽度</Label>
            <button type="button" disabled={fb.controlWidth === undefined}
              onClick={() => writeFb({ controlWidth: undefined })}
              className="text-[10px] text-muted-foreground hover:text-foreground disabled:opacity-40">按类型默认宽</button>
          </div>
          <div className="flex items-center gap-2">
            <Input id="fb-control-width" type="number" aria-label="控件统一宽度" className="h-7 flex-1 text-xs"
              min={60} max={480} placeholder="按类型默认（140px 等）"
              value={fb.controlWidth ?? ''}
              onChange={e => writeFb({ controlWidth: e.target.value === '' ? undefined : Number(e.target.value) })} />
            <span className="text-[10px] text-muted-foreground">60–480px</span>
          </div>
        </div>

        <SliderNumberField label="左右内边距" value={fb.paddingX} min={0} max={120} onChange={paddingX => writeFb({ paddingX })} />
        <div className="space-y-1">
          <div className="flex items-center justify-between">
            <Label htmlFor="fb-padding-y" className="text-xs font-normal">上下内边距</Label>
            <button type="button" disabled={fb.paddingY === undefined}
              onClick={() => writeFb({ paddingY: undefined })}
              className="text-[10px] text-muted-foreground hover:text-foreground disabled:opacity-40">默认（{fb.enabled ? 10 : 8}px）</button>
          </div>
          <Input id="fb-padding-y" type="number" aria-label="上下内边距" className="h-7 text-xs" min={0} max={60}
            value={fb.paddingY ?? ''} placeholder={`默认 ${fb.enabled ? 10 : 8}`}
            onChange={e => writeFb({ paddingY: e.target.value === '' ? undefined : Number(e.target.value) })} />
        </div>
        <SliderNumberField label="项目间距" value={fb.gap} min={0} max={64} onChange={gap => writeFb({ gap })} />
      </section>

      <Separator />

      <section className="space-y-3" aria-label="筛选栏按钮">
        <span className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">操作按钮</span>
        <div className="flex items-center justify-between gap-2">
          <Label className="text-xs">显示查询按钮</Label>
          <Switch aria-label="显示查询按钮" checked={fb.showQueryButton} onCheckedChange={showQueryButton => writeFb({ showQueryButton })} />
        </div>
        {fb.showQueryButton && (
          <div className="space-y-1">
            <Label className="text-xs font-normal">查询按钮文案</Label>
            <Input aria-label="查询按钮文案" className="h-8 text-xs" value={fb.queryLabel}
              placeholder={fb.enabled ? '查询' : '搜索'} onChange={e => writeFb({ queryLabel: e.target.value })} />
          </div>
        )}
        <div className="flex items-center justify-between gap-2">
          <Label className="text-xs">显示重置按钮</Label>
          <Switch aria-label="显示重置按钮" checked={fb.showResetButton} onCheckedChange={showResetButton => writeFb({ showResetButton })} />
        </div>
        {fb.showResetButton && (
          <div className="space-y-1">
            <Label className="text-xs font-normal">重置按钮文案</Label>
            <Input aria-label="重置按钮文案" className="h-8 text-xs" value={fb.resetLabel}
              placeholder="重置" onChange={e => writeFb({ resetLabel: e.target.value })} />
          </div>
        )}
        {!fb.showQueryButton && !fb.autoApply && (
          <p role="alert" className="rounded border border-amber-300 bg-amber-50/60 px-2 py-1.5 text-[11px] text-amber-900">
            查询按钮已隐藏且未开启「自动查询」：改筛选后不会自动触发取数（嵌入页仍可通过回传参数由宿主触发）。建议开启自动查询或保留查询按钮。
          </p>
        )}
      </section>

      <Separator />

      <section className="space-y-2" aria-label="筛选项目设置">
        <div className="flex items-center justify-between">
          <span className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">筛选项目（显隐 / 顺序 / 名称）</span>
          {onOpenParamsManager && (
            <Button type="button" variant="outline" size="sm" className="h-6 px-2 text-[11px]" onClick={onOpenParamsManager}>
              参数类型与候选值…
            </Button>
          )}
        </div>
        <p className="text-[10px] text-muted-foreground">
          隐藏的参数不显示输入口，但其值仍随取数下发；画布控件已驱动的参数不在顶部重复列出。
        </p>
        {names.length === 0 ? (
          <p className="rounded border border-dashed p-2 text-xs text-muted-foreground">
            暂无可放在筛选栏的参数。可点右上角「参数类型与候选值…」新增参数。
          </p>
        ) : (
          <div className="space-y-1.5">
            {names.map((name, idx) => {
              const visible = !fb.hiddenParams.includes(name);
              const label = labelByName.get(name) || name;
              const isReadonly = readonlyByName.get(name) || false;
              return (
                <div key={name} className="space-y-1 rounded border bg-background p-2">
                  <div className="flex items-center gap-1.5">
                    <input type="checkbox" className="h-3.5 w-3.5 shrink-0 accent-primary"
                      aria-label={`筛选栏显示 ${name}`} checked={visible}
                      onChange={e => toggleVisible(name, e.target.checked)} />
                    <Input aria-label={`显示名 ${name}`} className="h-7 flex-1 text-xs" value={label}
                      disabled={!onParamsChange}
                      onChange={e => patchLabel(name, e.target.value)} />
                    <Button type="button" size="icon" variant="ghost" className="h-7 w-6 shrink-0"
                      aria-label={`上移 ${name}`} disabled={idx === 0} onClick={() => moveItem(idx, -1)}>
                      <ArrowUp className="h-3.5 w-3.5" />
                    </Button>
                    <Button type="button" size="icon" variant="ghost" className="h-7 w-6 shrink-0"
                      aria-label={`下移 ${name}`} disabled={idx === names.length - 1} onClick={() => moveItem(idx, 1)}>
                      <ArrowDown className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                  <div className="flex items-center justify-between text-[10px] text-muted-foreground">
                    <span className={visible ? '' : 'line-through'}>参数键：{name}</span>
                    {isReadonly && <span>只读常数</span>}
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>
    </div>
  );
}
