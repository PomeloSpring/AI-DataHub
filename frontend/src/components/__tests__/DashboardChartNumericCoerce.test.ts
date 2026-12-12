/*
 * 数值列类型归一（字符串数字 → number）：兜住存量 data_cache / 旧后端进程 / 不经数据集入口的通道。
 *
 * 线上缺陷形态：DECIMAL 落进 `adh_charts.data_cache` 时被写成字符串（"0.0080"），列角色推断
 * 只认 `typeof === 'number'` → KPI 卡判成「没有数值列」→ 渲染失败。服务端已在
 * `normalize_chart_rows` 收口，但存量缓存与旧进程仍会下发字符串形态。
 *
 * 这里锁四件事：
 * 1. 整列都是严格数字字面量 → 归一为 number，且**回传归一事实**（渲染面据此显式提示，不静默）；
 * 2. 已有 number 列 / 混合列 / 千分位 / 百分号 → 一律不碰（把 "1,234" 当 1234 是编数字）；
 * 3. 不改调用方传入的原对象（归一只作用于副本）；
 * 4. 归一后的行喂给 buildG2Spec 能正常出图（端到端价值，不是只过纯函数）。
 */
import { describe, expect, it } from 'vitest';
import { buildG2Spec, coerceNumericColumns } from '../DashboardChart';

describe('coerceNumericColumns：字符串数字列 → number', () => {
  it('单列字符串数字（线上形态 "0.0080"）→ 归一为 number 并回传归一事实', () => {
    const rows = [{ 订单完成率: '0.0080' }];
    const { rows: next, coerced } = coerceNumericColumns(['订单完成率'], rows);
    expect(coerced).toEqual(['订单完成率']);
    expect(next[0].订单完成率).toBe(0.008);
    // 原对象不动：调用方（缓存/下钻/导出）拿到的仍是原值
    expect(rows[0].订单完成率).toBe('0.0080');
  });

  it('多列：只有整列都是数字字面量的列才归一，文本维度列不动', () => {
    const { rows, coerced } = coerceNumericColumns(
      ['站点', '接单率', '订单数'],
      [{ 站点: '中国站', 接单率: '0.93', 订单数: '637394' }],
    );
    expect(coerced).toEqual(['接单率', '订单数']);
    expect(rows[0]).toEqual({ 站点: '中国站', 接单率: 0.93, 订单数: 637394 });
  });

  it('已有 number 列 → 形态正常，零变化（同一引用，不额外扫行）', () => {
    const rows = [{ 数量: 5, 名称: '甲' }];
    const out = coerceNumericColumns(['数量', '名称'], rows);
    expect(out.coerced).toEqual([]);
    expect(out.rows).toBe(rows);
  });

  it('千分位 / 百分号 / 货币符号不认 —— 猜错比不画更糟', () => {
    for (const bad of ['1,234', '93.6%', '¥120']) {
      const out = coerceNumericColumns(['值'], [{ 值: bad }]);
      expect(out.coerced).toEqual([]);
      expect(out.rows[0].值).toBe(bad);
    }
  });

  it('混合列（部分数字部分文本）不归一：那是维度列，不是数值列', () => {
    const out = coerceNumericColumns(['编码'], [{ 编码: '1001' }, { 编码: '未知' }]);
    expect(out.coerced).toEqual([]);
  });

  it('空值跳过、不影响整列判定；全空列不归一', () => {
    const out = coerceNumericColumns(['数量'], [{ 数量: null }, { 数量: '12' }, { 数量: '' }]);
    expect(out.coerced).toEqual(['数量']);
    expect(out.rows.map(r => r.数量)).toEqual([null, 12, '']);
    expect(coerceNumericColumns(['数量'], [{ 数量: null }]).coerced).toEqual([]);
  });

  it('日期串（"2026-10-12"）不是数字字面量，不会被当成数值列', () => {
    expect(coerceNumericColumns(['日期'], [{ 日期: '2026-10-12' }]).coerced).toEqual([]);
  });

  it('数组行（```chart 块归一前形态）保守不动；空数据直接回空', () => {
    const arrRows = [['0.0080']];
    expect(coerceNumericColumns(['值'], arrRows).rows).toBe(arrRows);
    expect(coerceNumericColumns(['值'], []).coerced).toEqual([]);
    expect(coerceNumericColumns([], []).coerced).toEqual([]);
  });

  it('端到端：归一后的行喂给 buildG2Spec 能出图（线上那 4 张 KPI 卡就是这条）', () => {
    const raw = [{ 接单率: '0.0080' }];
    // 未归一：护栏显式失败（不把 undefined 塞进 encode）
    expect(() => buildG2Spec('big_number_trend', ['接单率'], raw, {}, false, 400, 300))
      .toThrow(/数值列被写成了字符串/);
    // 归一后：正常出数值卡
    const { rows } = coerceNumericColumns(['接单率'], raw);
    const spec: any = buildG2Spec('big_number_trend', ['接单率'], rows, {}, false, 400, 300);
    expect(spec.children.every((c: any) => c.type === 'text')).toBe(true);
    expect(spec.children[0].style.text).toContain('0.008');
  });
});
