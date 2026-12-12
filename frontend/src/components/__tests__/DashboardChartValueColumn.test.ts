/*
 * 数值列识别不到必须显式失败（不把 undefined 塞进 encode 换回 G2 英文报错）。
 *
 * 线上缺陷形态：DECIMAL 落进 data_cache 时被写成字符串（"0.0080"），KPI 卡
 * `yCol = 首个数值列 || columns[1]` 得 undefined → big_number_trend 的 line mark
 * `encode: { x: undefined, y: undefined }` → G2 抛 "Missing encode for x or y channel."，
 * 用户只看到一句英文，读不出是数据问题还是图型问题。
 *
 * 这里锁三件事：
 * 1. 识别不到数值列 → 抛中文可行动原因（区分「数值被写成字符串」与「压根没有数值列」）；
 * 2. 只有一列数值（没有 x 维度）→ 不强画趋势线、不给环比（拿行序当周期比 = 编数字）；
 * 3. 有 x 维度 + 数值列 → 行为不变（趋势线仍在 children[0]）。
 */
import { describe, expect, it } from 'vitest';
import { buildG2Spec } from '../DashboardChart';

const specOf = (type: string, columns: string[], rows: any[], config: Record<string, any> = {}) =>
  buildG2Spec(type, columns, rows, config, false, 400, 300) as any;

describe('数值列识别不到 → 显式失败（中文原因）', () => {
  it('单列且取值是字符串数字（DECIMAL 被写成 "0.0080"）→ 指名是字符串形态', () => {
    expect(() => specOf('big_number_trend', ['订单完成率'], [{ 订单完成率: '0.0080' }]))
      .toThrow(/数值列被写成了字符串/);
    expect(() => specOf('big_number_trend', ['订单完成率'], [{ 订单完成率: '0.0080' }]))
      .toThrow(/订单完成率/);
  });

  it('一个数字列都没有（纯文本）→ 说清图型需要数值列，而不是画成 0', () => {
    expect(() => specOf('bar', ['名称'], [{ 名称: '甲' }])).toThrow(/需要一列数值/);
    // 两列但第二列也是文本：旧口径会静默拿字符串列当 Y 轴
    expect(() => specOf('bar', ['名称', '备注'], [{ 名称: '甲', 备注: '乙' }]))
      .toThrow(/需要一列数值/);
  });

  it('未知图型走默认柱图，同样受这条护栏约束', () => {
    expect(() => specOf('unknown_type', ['名称'], [{ 名称: '甲' }])).toThrow(/需要一列数值/);
  });

  it('用户显式绑了数值列（该列真实存在）→ 尊重显式选择，不替人改口径', () => {
    expect(() => specOf('bar', ['名称', '值'], [{ 名称: '甲', 值: '5' }], { xCol: '名称', yCol: '值' }))
      .not.toThrow();
  });

  it('表值图 / 控件 / 桑基不套这条护栏（各有自己的形态校验）', () => {
    expect(() => specOf('table_value', ['名称'], [{ 名称: '甲' }])).not.toThrow();
    expect(() => specOf('widget_decision', [], [], {})).not.toThrow();
  });

  it('空数据不在这里报错（由外层空态处理）', () => {
    expect(() => specOf('bar', [], [], {})).not.toThrow();
    expect(() => specOf('bar', ['日期', '数量'], [], {})).not.toThrow();
  });
});

describe('big_number_trend：没有 x 维度就不强画趋势线', () => {
  it('单列数值 → 只画数值，不画 line、不给环比（不把 undefined 塞进 encode）', () => {
    const spec = specOf('big_number_trend', ['订单完成率'], [{ 订单完成率: 0.008 }]);
    expect(spec.children.every((c: any) => c.type === 'text')).toBe(true);
    expect(spec.children).toHaveLength(1);
    expect(spec.children[0].style.text).toContain('0.008');
  });

  it('单列多行数值同样不画趋势线（没有时间/类目轴，环比无从谈起）', () => {
    const spec = specOf('big_number_trend', ['订单完成率'], [{ 订单完成率: 1 }, { 订单完成率: 2 }]);
    expect(spec.children.some((c: any) => c.type === 'line')).toBe(false);
    expect(spec.children).toHaveLength(1);
  });

  it('有 x 维度 + 数值列 → 行为不变：趋势线仍在 children[0]', () => {
    const spec = specOf('big_number_trend', ['月份', '数量'], [
      { 月份: '2026-10', 数量: 100 },
      { 月份: '2026-11', 数量: 120 },
    ]);
    expect(spec.children[0].type).toBe('line');
    expect(spec.children[0].encode).toEqual({ x: '月份', y: '数量' });
  });

  it('单行 + 有 x 维度 → 只有一个点，同样不画折线（单点折线画不出形状）', () => {
    const spec = specOf('big_number_trend', ['月份', '数量'], [{ 月份: '2026-11', 数量: 120 }]);
    expect(spec.children.some((c: any) => c.type === 'line')).toBe(false);
  });
});
