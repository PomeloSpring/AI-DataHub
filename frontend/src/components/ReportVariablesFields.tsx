// 可变量确认区：固化/重跑前把「写死的参数」摆给属主选。
//
// 判据唯一在服务端（`analysis_process.detect_variables`）：这里只渲染选择框、
// 收集选择，**不自己识别哪些是变量**（前端再写一套判据必然与后端漂移）。
//
// 为什么必须问：把「2026-01-01 至 2026-11-17」原样固化，重跑就永远停在那一天
// （真机：报告连续两版都写着「截至 11 月 17 日」）。
//
// 显示口径（ui-resource-display）：选项一律显示业务名（站点显示站点名，不显示内部标识）；
// 选择一律用选择框，不让用户手输 id。日期是本系统无法枚举的取值，用日期选择器。
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Label } from '@/components/ui/label';
import { Input } from '@/components/ui/input';
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from '@/components/ui/select';
import type { ReportVariable, VariableChoice, VariableChoices } from '@/api/report';

/** 一行的选择状态：pick 决定模式，其余字段承载该模式要的值。 */
export interface VariableRow {
  pick: string;      // 'keep' | 'rel:<value>' | 'custom' | 'set' | ''（还没选）
  start: string;
  end: string;
  setValue: string;
}

export type VariableRows = Record<string, VariableRow>;

const EMPTY_ROW: VariableRow = { pick: '', start: '', end: '', setValue: '' };

/** 这一项能不能「沿用原值」：必须确认的绝对区间只有起止齐全时才允许（服务端 absolute 要起止）。 */
export function canKeep(v: ReportVariable): boolean {
  if (v.note) return false;                       // 服务端明确要求改选（如站点授权已收回）
  if (v.kind !== 'time_range') return true;
  if (!v.must_confirm) return true;               // 已是滚动口径：沿用即可
  return Boolean(v.current_start && v.current_end);
}

/** 初始行状态：不必确认的默认沿用；必须确认的留空，由人选（不替属主做决定）。 */
export function initialRows(variables: ReportVariable[]): VariableRows {
  const rows: VariableRows = {};
  for (const v of variables) {
    rows[v.id] = { ...EMPTY_ROW, pick: canKeep(v) && !v.must_confirm ? 'keep' : '' };
  }
  return rows;
}

/** 还没选完的必须确认项（父组件据此禁用提交，不让用户点下去吃一个必拒的 409）。 */
export function pendingIds(variables: ReportVariable[], rows: VariableRows): string[] {
  return variables
    .filter(v => {
      const row = rows[v.id] || EMPTY_ROW;
      if (!v.must_confirm && !v.note) return false;
      if (!row.pick) return true;
      if (row.pick === 'custom') return !(row.start && row.end);
      if (row.pick === 'set') return !row.setValue.trim();
      return false;
    })
    .map(v => v.id);
}

/** 行状态 → 服务端 `variables` 入参。沿用原值且不必确认的项**不提交**（缺省即沿用）。 */
export function buildChoices(variables: ReportVariable[], rows: VariableRows): VariableChoices {
  const out: VariableChoices = {};
  for (const v of variables) {
    const row = rows[v.id] || EMPTY_ROW;
    const choice = choiceOf(v, row);
    if (choice) out[v.id] = choice;
  }
  return out;
}

function choiceOf(v: ReportVariable, row: VariableRow): VariableChoice | null {
  if (row.pick === 'keep') {
    // 必须确认的绝对区间：沿用 = 把原起止回填成 absolute（服务端只认 mode != keep）
    if (v.kind === 'time_range' && v.must_confirm) {
      return { mode: 'absolute', start: v.current_start || '', end: v.current_end || '' };
    }
    return null;
  }
  if (row.pick.startsWith('rel:')) return { mode: 'relative', value: row.pick.slice(4) };
  if (row.pick === 'custom') return { mode: 'absolute', start: row.start, end: row.end };
  // 站点候选用 `set:<site_code>`（值来自选择框）；条数/过滤取值用 `set` + 输入框
  if (row.pick.startsWith('set:')) return { mode: 'set', value: row.pick.slice(4) };
  if (row.pick === 'set') {
    if (v.kind === 'limit') {
      const n = Number(row.setValue);
      return Number.isFinite(n) && n > 0 ? { mode: 'set', value: n } : null;
    }
    return { mode: 'set', value: row.setValue.trim() };
  }
  return null;
}

export default function ReportVariablesFields({ variables, rows, onChange, disabled }: {
  variables: ReportVariable[];
  rows: VariableRows;
  onChange: (next: VariableRows) => void;
  disabled?: boolean;
}) {
  const { t } = useTranslation(['report']);
  const set = (id: string, patch: Partial<VariableRow>) =>
    onChange({ ...rows, [id]: { ...(rows[id] || EMPTY_ROW), ...patch } });

  // 清单换了（换报告/服务端重给清单）就重置，避免把上一份的选择带到这一份上
  const signature = variables.map(v => v.id).join('|');
  const [seen, setSeen] = useState(signature);
  useEffect(() => {
    if (seen !== signature) { setSeen(signature); onChange(initialRows(variables)); }
  }, [signature, seen, variables, onChange]);

  if (!variables.length) return null;

  return (
    <div className="space-y-3" data-testid="report-variables">
      {variables.map(v => {
        const row = rows[v.id] || EMPTY_ROW;
        const keepable = canKeep(v);
        return (
          <div key={v.id} className="rounded-lg border p-3 space-y-1.5"
            data-testid={`variable-${v.id}`}>
            <Label className="text-xs">
              {v.label}
              <span className="ml-1 text-muted-foreground">
                {v.scope === 'question'
                  ? t('variables.scopeQuestion')
                  : t('variables.scopeStep', { step: v.step })}
              </span>
              {v.must_confirm && (
                <span className="ml-1 text-amber-600 dark:text-amber-500">
                  {t('variables.mustConfirm')}
                </span>
              )}
            </Label>
            <p className="text-[11px] text-muted-foreground">
              {t('variables.current', { current: v.current })}
            </p>

            {v.kind === 'time_range' ? (
              <TimeRow v={v} row={row} keepable={keepable} disabled={disabled}
                onPatch={patch => set(v.id, patch)} />
            ) : (
              <SetRow v={v} row={row} keepable={keepable} disabled={disabled}
                onPatch={patch => set(v.id, patch)} />
            )}

            <p className="text-[11px] text-muted-foreground">{v.why}</p>
            {v.note && (
              <p className="text-[11px] text-destructive" data-testid={`variable-note-${v.id}`}>
                {v.note}
              </p>
            )}
          </div>
        );
      })}
    </div>
  );
}

function TimeRow({ v, row, keepable, disabled, onPatch }: {
  v: ReportVariable; row: VariableRow; keepable: boolean; disabled?: boolean;
  onPatch: (patch: Partial<VariableRow>) => void;
}) {
  const { t } = useTranslation(['report']);
  const options = v.options || [];
  // 已是滚动口径（不必确认）：只需告知，沿用即可
  if (!v.must_confirm) {
    return (
      <p className="text-[11px] text-muted-foreground">{t('variables.rollingNote')}</p>
    );
  }
  return (
    <>
      <Select value={row.pick} onValueChange={pick => onPatch({ pick })} disabled={disabled}>
        <SelectTrigger className="h-8 text-xs" data-testid={`select-${v.id}`}>
          <SelectValue placeholder={t('variables.pickPlaceholder')} />
        </SelectTrigger>
        <SelectContent>
          {options.map(o => (
            <SelectItem key={o.value} value={`rel:${o.value}`}>
              {o.label}{o.value === v.auto ? t('variables.recommended') : ''}
            </SelectItem>
          ))}
          <SelectItem value="custom">{t('variables.customRange')}</SelectItem>
          {keepable && (
            <SelectItem value="keep">
              {t('variables.keepRange', { start: v.current_start, end: v.current_end })}
            </SelectItem>
          )}
        </SelectContent>
      </Select>
      {row.pick === 'custom' && (
        <div className="flex items-center gap-2 pt-1">
          <Input type="date" className="h-8 text-xs" value={row.start} disabled={disabled}
            aria-label={t('variables.startDate')}
            onChange={e => onPatch({ start: e.target.value })} />
          <span className="text-xs text-muted-foreground">{t('variables.to')}</span>
          <Input type="date" className="h-8 text-xs" value={row.end} disabled={disabled}
            aria-label={t('variables.endDate')}
            onChange={e => onPatch({ end: e.target.value })} />
        </div>
      )}
    </>
  );
}

function SetRow({ v, row, keepable, disabled, onPatch }: {
  v: ReportVariable; row: VariableRow; keepable: boolean; disabled?: boolean;
  onPatch: (patch: Partial<VariableRow>) => void;
}) {
  const { t } = useTranslation(['report']);
  const options = v.options || [];
  // 站点：候选用选择框（显示业务名，value 用 site_code）
  if (v.kind === 'site') {
    return (
      <Select value={row.pick} onValueChange={pick => onPatch({ pick })} disabled={disabled}>
        <SelectTrigger className="h-8 text-xs" data-testid={`select-${v.id}`}>
          <SelectValue placeholder={t('variables.pickPlaceholder')} />
        </SelectTrigger>
        <SelectContent>
          {keepable && (
            <SelectItem value="keep">{t('variables.keepSite', { site: v.current })}</SelectItem>
          )}
          {options.map(o => (
            <SelectItem key={o.value} value={`set:${o.value}`}>{o.label}</SelectItem>
          ))}
        </SelectContent>
      </Select>
    );
  }
  // 条数上限 / 过滤取值：默认沿用，可改成新值
  return (
    <>
      <Select value={row.pick || 'keep'} onValueChange={pick => onPatch({ pick })} disabled={disabled}>
        <SelectTrigger className="h-8 text-xs" data-testid={`select-${v.id}`}>
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          <SelectItem value="keep">{t('variables.keepValue', { value: v.current })}</SelectItem>
          <SelectItem value="set">{t('variables.changeValue')}</SelectItem>
        </SelectContent>
      </Select>
      {row.pick === 'set' && (
        <Input className="h-8 text-xs mt-1" value={row.setValue} disabled={disabled}
          type={v.kind === 'limit' ? 'number' : 'text'}
          aria-label={v.label}
          placeholder={t('variables.newValuePlaceholder')}
          onChange={e => onPatch({ setValue: e.target.value })} />
      )}
    </>
  );
}
