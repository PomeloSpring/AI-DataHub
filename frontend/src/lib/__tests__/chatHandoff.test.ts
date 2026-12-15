/**
 * 问数 → Studio 交接内容构建的契约。
 *
 * 锁死四条：
 * 1. 图表**原样带**：```chart 围栏（内联 / chart_ref）逐字保留，结果卡合成围栏；
 * 2. 超限**显式标注**：轮数 / 回答字数 / 图表行数三条上限，截断必须在文本里写明（不静默丢）；
 * 3. 绝不产出半截围栏（半截 JSON 只会误导模型）；
 * 4. 空占位气泡不生成轮次（不带一堆空壳过去）。
 */
import { describe, it, expect } from 'vitest';
import {
  buildHandoffDraft,
  renderHandoffText,
  HANDOFF_LIMITS,
  type HandoffDraft,
  type HandoffLabels,
} from '../chatHandoff';

const LABELS: HandoffLabels = {
  header: 'HEADER',
  turnTitle: n => `TURN-${n}`,
  question: 'Q',
  answer: 'A',
  noAnswer: 'NO_ANSWER',
  droppedTurns: (dropped, max) => `DROPPED(${dropped}/${max})`,
  answerTruncated: max => `ANSWER_TRUNCATED(${max})`,
  chartRowsTruncated: (kept, total) => `ROWS_TRUNCATED(${kept}/${total})`,
};

const inlineChart = [
  '```chart',
  '{"title":"月度销售额","chart_type":"line","sql":"SELECT 1","columns":["月份","销售额"],"rows":[["2026-01",120],["2026-02",150]]}',
  '```',
].join('\n');

const render = (draft: HandoffDraft) => renderHandoffText(draft, LABELS);

describe('buildHandoffDraft', () => {
  it('回答里的 ```chart 围栏逐字保留，并计为图表', () => {
    const draft = buildHandoffDraft([
      { role: 'user', content: '近两月销售额' },
      { role: 'assistant', reply: `结论如下。\n${inlineChart}\n以上。` },
    ]);
    expect(draft.turns).toHaveLength(1);
    expect(draft.chartCount).toBe(1);
    const fences = draft.turns[0].parts.filter(p => p.kind === 'fence');
    expect(fences).toHaveLength(1);
    // 原样：与源文本逐字相同（不重排、不改写）
    expect(fences[0].text).toBe(inlineChart);
    expect(render(draft)).toContain(inlineChart);
  });

  it('chart_ref 引用块原样带（数据在受管文档里，块本身只有 ref）', () => {
    const ref = '```chart\n{"chart_ref":"doc-123","title":"趋势"}\n```';
    const draft = buildHandoffDraft([
      { role: 'user', content: '趋势' },
      { role: 'assistant', reply: ref },
    ]);
    expect(draft.chartCount).toBe(1);
    expect(draft.turns[0].parts.some(p => p.kind === 'fence' && p.text === ref)).toBe(true);
  });

  it('结果卡（sql + result + chart_type）合成 ```chart 围栏', () => {
    const draft = buildHandoffDraft([
      { role: 'user', content: '各站点订单数' },
      {
        role: 'assistant',
        content: '已为你查询。',
        sql: 'SELECT site, COUNT(*) c FROM t GROUP BY site',
        chart_type: 'bar',
        result: { columns: ['site', 'c'], rows: [{ site: 'CN', c: 3 }], row_count: 1 },
      },
    ]);
    expect(draft.chartCount).toBe(1);
    const fence = draft.turns[0].parts.find(p => p.kind === 'fence') as any;
    expect(fence.text.startsWith('```chart\n')).toBe(true);
    const payload = JSON.parse(fence.text.slice('```chart\n'.length, -'\n```'.length));
    expect(payload.chart_type).toBe('bar');
    expect(payload.sql).toContain('GROUP BY');
    expect(payload.columns).toEqual(['site', 'c']);
    expect(payload.rows).toEqual([{ site: 'CN', c: 3 }]);
  });

  it('只有 SQL 没有结果行：按 ```sql 带（取数口径对 Studio 有用）', () => {
    const draft = buildHandoffDraft([
      { role: 'user', content: '看看口径' },
      { role: 'assistant', content: '', sql: 'SELECT 1' },
    ]);
    const fence = draft.turns[0].parts.find(p => p.kind === 'fence') as any;
    expect(fence.text).toBe('```sql\nSELECT 1\n```');
    expect(draft.chartCount).toBe(0);
  });

  it('图表行数超上限：只留前 N 行，并在文本里写明截断', () => {
    const rows = Array.from({ length: 5 }, (_, i) => [i, i * 10]);
    const draft = buildHandoffDraft(
      [
        { role: 'user', content: '明细' },
        {
          role: 'assistant',
          sql: 'SELECT * FROM t',
          result: { columns: ['a', 'b'], rows },
        },
      ],
      { ...HANDOFF_LIMITS, maxChartRows: 2 },
    );
    expect(draft.truncatedCharts).toBe(1);
    const fence = draft.turns[0].parts.find(p => p.kind === 'fence') as any;
    const payload = JSON.parse(fence.text.slice('```chart\n'.length, -'\n```'.length));
    expect(payload.rows).toHaveLength(2);
    const text = render(draft);
    expect(text).toContain('ROWS_TRUNCATED(2/5)');
  });

  it('超过 maxTurns：只带最近几轮，更早的显式标注', () => {
    const messages = Array.from({ length: 4 }, (_, i) => ([
      { role: 'user', content: `问题${i + 1}` },
      { role: 'assistant', reply: `回答${i + 1}` },
    ])).flat();
    const draft = buildHandoffDraft(messages, { ...HANDOFF_LIMITS, maxTurns: 2 });
    expect(draft.turns.map(t => t.question)).toEqual(['问题3', '问题4']);
    expect(draft.droppedTurns).toBe(2);
    expect(render(draft)).toContain('DROPPED(2/2)');
  });

  it('单轮回答超长：截断并标注，且不产出半截围栏', () => {
    const long = 'x'.repeat(50);
    const draft = buildHandoffDraft(
      [
        { role: 'user', content: '长回答' },
        { role: 'assistant', reply: `${long}\n${inlineChart}\n尾部` },
      ],
      { ...HANDOFF_LIMITS, maxAnswerChars: 60 },
    );
    expect(draft.truncatedAnswers).toBe(1);
    const text = render(draft);
    expect(text).toContain('ANSWER_TRUNCATED(60)');
    // 围栏要么整块在、要么整块不在：不得出现未闭合的 ```
    const fences = (text.match(/```/g) || []).length;
    expect(fences % 2).toBe(0);
    expect(text).not.toContain('"rows":[["2026-01",120]');
  });

  it('未闭合围栏（流式中断）：半截 JSON 不带，按截断处理', () => {
    const draft = buildHandoffDraft([
      { role: 'user', content: '中断的一轮' },
      { role: 'assistant', reply: '前半段正文\n```chart\n{"columns":["a"],"rows":[[1]' },
    ]);
    expect(draft.truncatedAnswers).toBe(1);
    const text = render(draft);
    expect(text).toContain('前半段正文');
    expect(text).not.toContain('"rows"');
  });

  it('空占位气泡与空会话：不生成轮次', () => {
    expect(buildHandoffDraft([]).turns).toHaveLength(0);
    const draft = buildHandoffDraft([
      { role: 'user', content: '' },
      { role: 'assistant', content: '', reply: '' },
    ]);
    expect(draft.turns).toHaveLength(0);
  });

  it('assistant 打头（分页窗口从回答开始）：用 msg.question 补问题', () => {
    const draft = buildHandoffDraft([
      { role: 'assistant', question: '更早的问题', reply: '更早的回答' },
    ]);
    expect(draft.turns[0].question).toBe('更早的问题');
    expect(render(draft)).toContain('更早的回答');
  });

  it('一轮多张图表：数量按最终留下的片段统计', () => {
    const draft = buildHandoffDraft([
      { role: 'user', content: '两张图' },
      { role: 'assistant', reply: `${inlineChart}\n${inlineChart}` },
    ]);
    expect(draft.chartCount).toBe(2);
    expect(draft.truncatedCharts).toBe(0);
  });
});
