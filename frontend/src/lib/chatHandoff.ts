/**
 * 问数 → Studio 的会话交接：从当前问数会话的消息里构建「带过去继续开发」的内容。
 *
 * 为什么需要它：会话与 AS-BOT 一一绑定（后端对中途换 AS-BOT 恒 409「切换 AS-BOT 需要新建会话」），
 * 从 Query 切到 Studio 必然新开会话、当前消息被清空 —— 问过的问题与生成的图表是接下来开发的起点，
 * 不带过去等于让人重问一遍。
 *
 * 口径（与 `no-silent-degradation` 对齐）：
 * - 图表**原样带**：回答正文里的 ```chart 围栏（内联 columns+rows 或 `chart_ref` 引用）逐字保留，
 *   不重排、不改写；`chart_ref` 在新会话里照样能渲染（渲染文档按属主取，与会话无关）。
 *   结果卡（`msg.sql` + `msg.result` + `msg.chart_type`）在消息里没有围栏，这里合成一个 ```chart 围栏。
 * - 超限**显式标注**：轮数 / 单轮回答字数 / 单张图表行数三条上限，超了就截断并在文本里写明
 *   「截了多少、完整内容在哪」，绝不静默丢一半。
 * - 不走 history：后端 `cli_adapter._prompt_with_attachments` 只取最近 10 轮、每条截 2000 字，
 *   把图表塞进 history 会被静默截断成半截 JSON。交接内容走**当前问题**（不截断）。
 */

/** 交接上限（超限即截断，且必须在文本里显式标注） */
export interface HandoffLimits {
  /** 最多带入最近几轮（更早的丢弃并告知） */
  maxTurns: number;
  /** 单轮回答正文上限（按字符计；围栏要么整块保留要么整块丢弃，绝不切一半） */
  maxAnswerChars: number;
  /** 单张图表最多带多少行数据 */
  maxChartRows: number;
}

export const HANDOFF_LIMITS: HandoffLimits = {
  maxTurns: 10,
  maxAnswerChars: 4000,
  maxChartRows: 200,
};

/** 图表行数被截断的实况（kept=保留行数，total=原行数） */
export interface HandoffRowNote {
  kept: number;
  total: number;
}

export type HandoffPart =
  | { kind: 'text'; text: string }
  /** 围栏原样（chart=true 表示这是一张图表；chartRows 存在 = 行数被截断） */
  | { kind: 'fence'; text: string; chart?: boolean; chartRows?: HandoffRowNote };

export interface HandoffTurn {
  question: string;
  parts: HandoffPart[];
  /** 该轮回答被字数上限截断（正文或围栏被丢弃） */
  answerTruncated: boolean;
  chartCount: number;
  truncatedCharts: number;
}

export interface HandoffDraft {
  turns: HandoffTurn[];
  limits: HandoffLimits;
  /** 因超过 maxTurns 而没带入的更早轮数 */
  droppedTurns: number;
  chartCount: number;
  truncatedAnswers: number;
  truncatedCharts: number;
}

/** 完整围栏：```lang\n body ```（未闭合的围栏不匹配，由调用方按「截断」处理） */
const FENCE_RE = /```([a-zA-Z0-9_+-]*)[ \t]*\r?\n([\s\S]*?)```/g;

interface AppendResult {
  charts: number;
  truncatedCharts: number;
  /** 尾部有未闭合围栏（流式中断）：半截 JSON 不带给模型，按截断处理 */
  unclosed: boolean;
}

/**
 * 把一段回答正文切成 text / fence 片段追加进 parts。
 *
 * 围栏逐字保留（`raw` 原样入 parts），只有 ```chart 块的行数超上限时才重建 —— 重建只改 rows，
 * 其余字段（title/chart_type/sql/…）原样保留。
 */
function appendAnswerParts(parts: HandoffPart[], raw: string, limits: HandoffLimits): AppendResult {
  let charts = 0;
  let truncatedCharts = 0;
  let last = 0;
  FENCE_RE.lastIndex = 0;
  let m: RegExpExecArray | null;
  const pushText = (s: string) => {
    if (s) parts.push({ kind: 'text', text: s });
  };
  while ((m = FENCE_RE.exec(raw)) !== null) {
    pushText(raw.slice(last, m.index));
    const trimmed = trimChartFence((m[1] || '').toLowerCase(), m[0], m[2] || '', limits.maxChartRows);
    parts.push({
      kind: 'fence',
      text: trimmed.text,
      ...(trimmed.chart ? { chart: true } : {}),
      ...(trimmed.note ? { chartRows: trimmed.note } : {}),
    });
    if (trimmed.chart) {
      charts += 1;
      if (trimmed.note) truncatedCharts += 1;
    }
    last = m.index + m[0].length;
  }
  const tail = raw.slice(last);
  // 完整围栏都消费完之后尾巴里还有 ``` → 未闭合围栏：半截 JSON 只会误导模型，整段不带
  const open = tail.indexOf('```');
  if (open >= 0) {
    pushText(tail.slice(0, open));
    return { charts, truncatedCharts, unclosed: true };
  }
  pushText(tail);
  return { charts, truncatedCharts, unclosed: false };
}

interface TrimResult {
  text: string;
  chart: boolean;
  note?: HandoffRowNote;
}

/** ```chart 块：行数超上限则只留前 maxRows 行并记账；解析不了就原样带（不猜形状）。 */
function trimChartFence(lang: string, raw: string, body: string, maxRows: number): TrimResult {
  if (lang !== 'chart') return { text: raw, chart: false };
  let obj: any;
  try {
    obj = JSON.parse(body.trim());
  } catch {
    // 解析失败：原样带（可能是历史脏块），不计入图表数，也不当“空图表”丢掉
    return { text: raw, chart: false };
  }
  // 引用形态：数据在受管文档对象里，块本身只有 ref，原样带即可
  if (typeof obj?.chart_ref === 'string' && obj.chart_ref.trim()) return { text: raw, chart: true };
  const rows: any[] | null = Array.isArray(obj?.rows) ? obj.rows : null;
  if (!rows) return { text: raw, chart: !!obj?.columns };
  if (rows.length <= maxRows) return { text: raw, chart: true };
  const next = { ...obj, rows: rows.slice(0, maxRows) };
  return {
    text: '```chart\n' + JSON.stringify(next) + '\n```',
    chart: true,
    note: { kept: maxRows, total: rows.length },
  };
}

/**
 * 结果卡（`msg.sql` + `msg.result` + `msg.chart_type`）合成 ```chart 围栏。
 * 结果卡在消息里没有围栏，不合成的话图表带不过去（这正是「图表原样带」要覆盖的形态）。
 */
function resultFence(msg: any, limits: HandoffLimits): { text: string; chart: boolean; note?: HandoffRowNote } | null {
  const result = msg?.result;
  const sql = typeof msg?.sql === 'string' ? msg.sql.trim() : '';
  const columns: any[] = Array.isArray(result?.columns) ? result.columns : [];
  const rows: any[] = Array.isArray(result?.rows) ? result.rows : [];
  if (result && !result.error && columns.length && rows.length) {
    const kept = rows.length > limits.maxChartRows ? rows.slice(0, limits.maxChartRows) : rows;
    const payload: Record<string, any> = {
      ...(typeof msg.chart_type === 'string' && msg.chart_type ? { chart_type: msg.chart_type } : {}),
      ...(sql ? { sql } : {}),
      columns: columns.map(String),
      rows: kept,
    };
    return {
      text: '```chart\n' + JSON.stringify(payload) + '\n```',
      chart: true,
      ...(kept.length < rows.length ? { note: { kept: kept.length, total: rows.length } } : {}),
    };
  }
  // 没有结果行但有 SQL：口径本身对 Studio 有用（取数形状），按 ```sql 带
  if (sql) return { text: '```sql\n' + sql + '\n```', chart: false };
  return null;
}

/** 按字数预算裁剪：围栏要么整块留要么整块丢，text 片段可以切到刚好用完预算。 */
function applyBudget(parts: HandoffPart[], maxChars: number): { parts: HandoffPart[]; truncated: boolean } {
  const out: HandoffPart[] = [];
  let used = 0;
  for (const part of parts) {
    const len = part.text.length;
    if (used + len <= maxChars) {
      out.push(part);
      used += len;
      continue;
    }
    const room = maxChars - used;
    if (part.kind === 'text' && room > 0) out.push({ kind: 'text', text: part.text.slice(0, room) });
    return { parts: out, truncated: true };
  }
  return { parts: out, truncated: false };
}

function buildTurn(question: string, answers: any[], limits: HandoffLimits): HandoffTurn {
  const parts: HandoffPart[] = [];
  let answerTruncated = false;
  for (const msg of answers) {
    // 与页面 answerMarkdownOf 同口径：reply 是服务端定稿正文，content 是流式原文
    const text = String(msg?.reply || '').trim() ? String(msg.reply) : String(msg?.content || '');
    if (text) {
      const appended = appendAnswerParts(parts, text, limits);
      if (appended.unclosed) answerTruncated = true;
    }
    const fence = resultFence(msg, limits);
    if (fence) {
      parts.push({
        kind: 'fence',
        text: fence.text,
        ...(fence.chart ? { chart: true } : {}),
        ...(fence.note ? { chartRows: fence.note } : {}),
      });
    }
  }
  const budgeted = applyBudget(parts, limits.maxAnswerChars);
  if (budgeted.truncated) answerTruncated = true;
  const finalParts = budgeted.parts;
  return {
    question,
    parts: finalParts,
    answerTruncated,
    // 计数一律按**最终留下**的片段算：被预算丢掉的图表不算“带过去了”
    chartCount: finalParts.filter(p => p.kind === 'fence' && p.chart).length,
    truncatedCharts: finalParts.filter(p => p.kind === 'fence' && p.chartRows).length,
  };
}

/**
 * 从会话消息构建交接草稿。
 *
 * 轮次口径：一条 user 消息 + 它之后的所有 assistant 消息为一轮；assistant 打头（分页窗口
 * 从回答开始）时用 `msg.question` 补问题。完全没有内容的轮次不算（空占位气泡不带）。
 */
export function buildHandoffDraft(messages: any[], limits: HandoffLimits = HANDOFF_LIMITS): HandoffDraft {
  const buckets: { question: string; answers: any[] }[] = [];
  for (const msg of messages || []) {
    if (!msg || typeof msg !== 'object') continue;
    if (msg.role === 'user') {
      buckets.push({ question: String(msg.content || '').trim(), answers: [] });
    } else {
      const last = buckets[buckets.length - 1];
      if (last) last.answers.push(msg);
      else buckets.push({ question: String(msg.question || '').trim(), answers: [msg] });
    }
  }
  const built = buckets
    .map(b => buildTurn(b.question, b.answers, limits))
    .filter(turn => turn.question || turn.parts.length > 0);
  const turns = built.slice(-limits.maxTurns);
  return {
    turns,
    limits,
    droppedTurns: built.length - turns.length,
    chartCount: turns.reduce((n, t) => n + t.chartCount, 0),
    truncatedAnswers: turns.filter(t => t.answerTruncated).length,
    truncatedCharts: turns.reduce((n, t) => n + t.truncatedCharts, 0),
  };
}

/** 渲染文案（由页面按当前语言注入，模块本身不依赖 i18n，保持纯函数可测） */
export interface HandoffLabels {
  header: string;
  turnTitle: (n: number) => string;
  question: string;
  answer: string;
  noAnswer: string;
  /** 更早的轮次没带入 */
  droppedTurns: (dropped: number, max: number) => string;
  /** 单轮回答被字数上限截断 */
  answerTruncated: (max: number) => string;
  /** 单张图表行数被截断 */
  chartRowsTruncated: (kept: number, total: number) => string;
}

/** 把草稿渲染成带入块的文本；每处截断都在原地写明（不靠 UI 另说）。
 *  换行必须保留：```chart 围栏靠换行识别，所以文本只能进多行可编辑块，不能进单行输入框。 */
export function renderHandoffText(draft: HandoffDraft, labels: HandoffLabels): string {
  const out: string[] = [labels.header, ''];
  draft.turns.forEach((turn, i) => {
    out.push(`## ${labels.turnTitle(i + 1)}`);
    if (turn.question) out.push(`**${labels.question}**: ${turn.question}`);
    if (!turn.parts.length) {
      out.push(labels.noAnswer);
    } else {
      out.push(`**${labels.answer}**:`);
      for (const part of turn.parts) {
        out.push(part.text);
        if (part.kind === 'fence' && part.chartRows) {
          out.push(labels.chartRowsTruncated(part.chartRows.kept, part.chartRows.total));
        }
      }
      if (turn.answerTruncated) out.push(labels.answerTruncated(draft.limits.maxAnswerChars));
    }
    out.push('');
  });
  if (draft.droppedTurns > 0) out.push(labels.droppedTurns(draft.droppedTurns, draft.limits.maxTurns));
  return out.join('\n').trim();
}
