import { useMemo, useRef, useState } from 'react';
import { Check, ChevronDown, X } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { DELETED_DASHBOARD_LABEL } from './embedTypes';

const MAX_TRIGGER_TAGS = 4;

export interface EmbedMultiSelectProps {
  options: { value: number; label: string; hint?: string }[];
  selected: number[];
  onChange: (vals: number[]) => void;
  placeholder?: string;
  disabled?: boolean;
  emptyLabel?: string;
  /** 业务对象名词（用于列表 aria-label 与空态文案），默认「看板」。 */
  itemNoun?: string;
  /** 搜索框占位文案。 */
  searchPlaceholder?: string;
}

/**
 * 多选选择框（显示名称、选择用 id）：已选但不在候选清单中的项显示 emptyLabel，绝不回退裸 id。
 * 下拉走 Popover portal（不撑开/顶歪卡片，点击外部或 Esc 可关闭），内部用原生滚动容器固定最大高度。
 */
export default function EmbedMultiSelect({
  options, selected, onChange, placeholder = '选择允许嵌入的看板', disabled = false,
  emptyLabel = DELETED_DASHBOARD_LABEL, itemNoun = '看板',
  searchPlaceholder = '搜索看板名称或工作空间',
}: EmbedMultiSelectProps) {
  const [open, setOpen] = useState(false);
  const [filter, setFilter] = useState('');
  const searchRef = useRef<HTMLInputElement>(null);

  const q = filter.trim().toLowerCase();
  const filtered = useMemo(() => options.filter(o =>
    !q || o.label.toLowerCase().includes(q) || (o.hint || '').toLowerCase().includes(q)),
  [options, q]);

  const selectedSet = useMemo(() => new Set(selected), [selected]);
  const allFilteredSelected = filtered.length > 0 && filtered.every(o => selectedSet.has(o.value));
  const optByValue = useMemo(() => new Map(options.map(o => [o.value, o])), [options]);
  const labelOf = (val: number) => optByValue.get(val)?.label || emptyLabel;

  const toggle = (val: number) => {
    if (disabled) return;
    onChange(selectedSet.has(val) ? selected.filter(v => v !== val) : [...selected, val]);
  };

  const toggleAllFiltered = () => {
    if (disabled || filtered.length === 0) return;
    if (allFilteredSelected) {
      const drop = new Set(filtered.map(o => o.value));
      onChange(selected.filter(v => !drop.has(v)));
    } else {
      onChange(Array.from(new Set([...selected, ...filtered.map(o => o.value)])));
    }
  };

  return (
    <div className="w-full min-w-0" role="group" aria-label={placeholder}>
      <Popover open={open} onOpenChange={(o) => { setOpen(o); if (!o) setFilter(''); }}>
        <PopoverTrigger asChild disabled={disabled}>
          <button
            type="button"
            aria-label={placeholder}
            aria-expanded={open}
            className={`flex min-h-9 w-full flex-wrap items-center gap-1.5 rounded-md border border-input bg-transparent px-2.5 py-1.5 text-left text-sm shadow-sm transition-colors focus:outline-none focus:ring-1 focus:ring-ring disabled:cursor-not-allowed disabled:opacity-60 ${disabled ? '' : 'hover:bg-muted/50'}`}
          >
            {selected.length === 0 && <span className="text-muted-foreground">{placeholder}</span>}
            {selected.slice(0, MAX_TRIGGER_TAGS).map(val => {
              const label = labelOf(val);
              return (
                <Badge
                  key={val}
                  variant="secondary"
                  className="max-w-[220px] gap-1 py-0.5 text-xs font-normal"
                  title={label}
                >
                  <span className="truncate">{label}</span>
                  {!disabled && (
                    <span
                      role="button"
                      tabIndex={0}
                      aria-label={`移除 ${label}`}
                      title={`移除 ${label}`}
                      className="inline-flex shrink-0 cursor-pointer rounded-sm text-muted-foreground hover:text-foreground"
                      onClick={(e) => { e.preventDefault(); e.stopPropagation(); toggle(val); }}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' || e.key === ' ') {
                          e.preventDefault(); e.stopPropagation(); toggle(val);
                        }
                      }}
                    >
                      <X className="h-3 w-3" />
                    </span>
                  )}
                </Badge>
              );
            })}
            {selected.length > MAX_TRIGGER_TAGS && (
              <Badge
                variant="outline"
                className="text-xs font-normal text-muted-foreground"
                title={Array.from(new Set(selected.slice(MAX_TRIGGER_TAGS).map(labelOf))).join('、')}
              >
                +{selected.length - MAX_TRIGGER_TAGS}
              </Badge>
            )}
            <ChevronDown className={`ml-auto h-4 w-4 shrink-0 text-muted-foreground transition-transform ${open ? 'rotate-180' : ''}`} />
          </button>
        </PopoverTrigger>
        <PopoverContent
          align="start"
          className="w-[var(--radix-popover-trigger-width)] min-w-[280px] max-w-[480px] p-0"
          onOpenAutoFocus={(e) => {
            e.preventDefault();
            searchRef.current?.focus();
          }}
        >
          <div className="border-b p-2.5">
            <Input
              ref={searchRef}
              placeholder={searchPlaceholder}
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') e.preventDefault(); }}
              className="h-8 text-sm"
            />
          </div>
          <div className="flex items-center justify-between gap-2 border-b px-2.5 py-1">
            <span className="text-xs text-muted-foreground">
              已选 {selected.length} 个{q ? ` · 筛选出 ${filtered.length} 个` : ''}
            </span>
            <div className="flex items-center gap-0.5">
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="h-7 px-2 text-xs"
                disabled={disabled || filtered.length === 0}
                onClick={toggleAllFiltered}
              >
                {allFilteredSelected ? '取消全选' : '全选'}
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="h-7 px-2 text-xs"
                disabled={disabled || selected.length === 0}
                onClick={() => onChange([])}
              >
                清空
              </Button>
            </div>
          </div>
          <div className="max-h-60 overflow-y-auto py-1" role="listbox" aria-label={`可选${itemNoun}`} aria-multiselectable="true">
            {filtered.map(opt => {
              const checked = selectedSet.has(opt.value);
              return (
                <button
                  key={opt.value}
                  type="button"
                  role="option"
                  aria-selected={checked}
                  disabled={disabled}
                  className="flex w-full items-center gap-2.5 px-2.5 py-2 text-left text-sm hover:bg-accent disabled:cursor-not-allowed disabled:opacity-60"
                  onClick={() => toggle(opt.value)}
                >
                  <span className={`flex h-4 w-4 shrink-0 items-center justify-center rounded border ${checked ? 'border-primary bg-primary' : 'border-input'}`}>
                    {checked && <Check className="h-3 w-3 text-primary-foreground" />}
                  </span>
                  <span className="min-w-0 flex-1 truncate" title={opt.label}>{opt.label}</span>
                  {opt.hint && (
                    <span className="max-w-[45%] shrink-0 truncate text-xs text-muted-foreground" title={opt.hint}>
                      {opt.hint}
                    </span>
                  )}
                </button>
              );
            })}
            {filtered.length === 0 && (
              <div className="px-3 py-6 text-center text-sm text-muted-foreground">
                {options.length === 0 ? `暂无可选${itemNoun}` : `没有匹配的${itemNoun}`}
              </div>
            )}
          </div>
          <div className="flex items-center justify-end border-t px-2.5 py-1.5">
            <Button type="button" size="sm" className="h-7 px-3 text-xs" onClick={() => setOpen(false)}>
              完成
            </Button>
          </div>
        </PopoverContent>
      </Popover>
    </div>
  );
}
