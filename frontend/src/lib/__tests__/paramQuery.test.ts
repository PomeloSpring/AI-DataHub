import { describe, expect, it } from 'vitest';
import {
  ALL_PARAM_VALUE, CUSTOM_WINDOW_PRESET, DEFAULT_WINDOW_PRESET,
  fromSelectParamValue, parseParamsQuery, presetKeyForWindow,
  stringifyParamsQuery, toSelectParamValue, windowValueForPreset,
} from '../paramQuery';

describe('paramQuery', () => {
  it('下拉全部哨兵与空串互转，避开 Radix 空 value 限制', () => {
    expect(toSelectParamValue('')).toBe(ALL_PARAM_VALUE);
    expect(toSelectParamValue(null)).toBe(ALL_PARAM_VALUE);
    expect(toSelectParamValue('华东')).toBe('华东');
    expect(fromSelectParamValue(ALL_PARAM_VALUE)).toBe('');
    expect(fromSelectParamValue('华东')).toBe('华东');
  });

  it('窗口预设与参数值映射（{days} 交后端展开，自定义只留 start/end）', () => {
    expect(presetKeyForWindow('')).toBe(DEFAULT_WINDOW_PRESET);
    expect(presetKeyForWindow({ days: 30 })).toBe('30d');
    expect(presetKeyForWindow({ days: 45 })).toBe('days:45');
    expect(presetKeyForWindow({ start: '2026-11-01', end: '2026-11-06' })).toBe(CUSTOM_WINDOW_PRESET);
    expect(presetKeyForWindow('2026-11-01,2026-11-06')).toBe(CUSTOM_WINDOW_PRESET);

    expect(windowValueForPreset(DEFAULT_WINDOW_PRESET)).toBe('');
    expect(windowValueForPreset('30d')).toEqual({ days: 30 });
    expect(windowValueForPreset('days:45')).toEqual({ days: 45 });
    expect(windowValueForPreset(CUSTOM_WINDOW_PRESET)).toBeUndefined();
  });

  it('解析 ?params= JSON，坏 JSON / 非对象返回 {} 不抛错', () => {
    const qs = `?foo=1&params=${encodeURIComponent(JSON.stringify({ time_window: { days: 7 }, clinic_region: '华东' }))}`;
    expect(parseParamsQuery(qs)).toEqual({ time_window: { days: 7 }, clinic_region: '华东' });
    expect(parseParamsQuery('?params=%7Bbad')).toEqual({});
    expect(parseParamsQuery(`?params=${encodeURIComponent('[1,2]')}`)).toEqual({});
    expect(parseParamsQuery('')).toEqual({});
  });

  it('合并参数 patch：保留其它 query、undefined 删键、空串保留、空对象移除 params', () => {
    const start = `?token=abc&params=${encodeURIComponent(JSON.stringify({ clinic_region: '华东', company_codes: 'A' }))}`;
    const next = stringifyParamsQuery(start, { clinic_region: '', company_codes: undefined, time_window: { days: 7 } });
    const usp = new URLSearchParams(next.slice(1));
    expect(usp.get('token')).toBe('abc');
    expect(JSON.parse(usp.get('params')!)).toEqual({ clinic_region: '', time_window: { days: 7 } });

    const cleared = stringifyParamsQuery(start, { clinic_region: undefined, company_codes: undefined });
    expect(new URLSearchParams(cleared.slice(1)).get('params')).toBeNull();
    expect(stringifyParamsQuery('', {})).toBe('');
  });
});
