/**
 * 「建议追问」块识别（渲染层兜底）契约。
 *
 * 缺陷来源（2026-12-16 用户截图）：模型在正文里吐了一段 `[{"label":…,"question":…}]`，
 * 平台没有渲染器认它 → 画成一横条裸 JSON。这里锁住“能识别就变 chips、识别不了
 * 就一个字都不动”的边界 —— 把用户看得见的正文吃掉比显示一段 JSON 更糟。
 */
import { describe, it, expect } from 'vitest'
import { extractFollowupHints, mergeFollowupHints } from '../followupHints'

const HINTS = [
  { label: '当前停留该版本的设备数', question: '设备台账中软件当前版本为1.0.46.1的设备有多少台，按站点区域分布' },
  { label: '该版本的案例使用量', question: '近90天用ScanPro 1.0.46.1产生的案例数' },
];

describe('extractFollowupHints', () => {
  it('剥掉围栏代码块里的建议数组，正文其余部分原样保留', () => {
    const text = `结论在前。\n\n\`\`\`json\n${JSON.stringify(HINTS, null, 2)}\n\`\`\`\n`;
    const { clean, hints } = extractFollowupHints(text);
    expect(hints).toEqual(HINTS);
    expect(clean).toBe('结论在前。');
    expect(clean).not.toContain('"label"');
  });

  it('没打围栏的裸数组行同样摘得出来', () => {
    const { clean, hints } = extractFollowupHints(`需要说明的三点：……\n${JSON.stringify(HINTS)}`);
    expect(hints.map(h => h.label)).toEqual(['当前停留该版本的设备数', '该版本的案例使用量']);
    expect(clean).toBe('需要说明的三点：……');
  });

  it('解析失败/不是该形状时一个字都不动（绝不猜）', () => {
    const broken = '这是正文\n[{"label":"缺了question"}]';
    expect(extractFollowupHints(broken)).toEqual({ clean: broken, hints: [] });
    const other = '```json\n{"a": 1}\n```';
    expect(extractFollowupHints(other)).toEqual({ clean: other, hints: [] });
    const prose = '普通正文里提到 "label" 与 "question" 两个词，但没有数组。';
    expect(extractFollowupHints(prose)).toEqual({ clean: prose, hints: [] });
  });

  it('流式半截（数组还没闭合）先摘掉尾巴，不闪一屏裸 JSON', () => {
    const { clean, hints } = extractFollowupHints('分析结论如下：\n[{"label":"设备数","quest');
    expect(clean).toBe('分析结论如下：');
    expect(hints).toEqual([]);
  });

  it('逐条判：缺 label 或 question 的跳过，超 6 条截断，重复问法去重', () => {
    const messy = JSON.stringify([
      { label: '', question: 'q0' },
      { label: '只有标签' },
      ...HINTS,
      { label: '重复', question: HINTS[1].question },
      { label: 'l3', question: 'q3' }, { label: 'l4', question: 'q4' },
      { label: 'l5', question: 'q5' }, { label: 'l6', question: 'q6' },
      { label: 'l7', question: 'q7' },
    ]);
    const { hints } = extractFollowupHints(messy);
    // q0（空 label）与“只有标签”（无 question）不入选；HINTS[1] 的重复项不占第二个坑；第 7 条被上限掉
    expect(hints.map(h => h.question)).toEqual([HINTS[0].question, HINTS[1].question, 'q3', 'q4', 'q5', 'q6']);
  });
});

describe('mergeFollowupHints', () => {
  it('reply 与 content 两处候选合并：同一问法不占两个坑，上限 6 条', () => {
    const merged = mergeFollowupHints(HINTS, [HINTS[1], { label: 'l3', question: 'q3' }]);
    expect(merged.map(h => h.question)).toEqual([HINTS[0].question, HINTS[1].question, 'q3']);
  });
});
