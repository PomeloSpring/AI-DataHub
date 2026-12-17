/**
 * 「建议追问」结构化块的识别与剥离（渲染层兜底）。
 *
 * 为什么需要它
 * ------------
 * 实测缺陷（2026-12-16 用户截图）：模型在正文末尾自己吐了一段
 * `[{"label":"当前停留该版本的设备数","question":"设备台账中…"},…]`，
 * 平台**没有任何渲染器认这个形状**（既不是 ask_user 的候选，也不是图表 spec），
 * 于是它被当普通正文画成一个横向滚动的裸 JSON 条 —— 用户读到的是内部结构，
 * 而不是能点的下一步。提示词侧同批已加禁令（不得把结构化 JSON 当正文输出），
 * 但提示词约束不是保证：存量历史消息里那些块仍然在，且模型随时可能再犯。
 * 所以渲染层必须兜住：**能识别就变成建议 chips，识别不了也不许把脏结构甩给人**。
 *
 * 纪律（no-silent-degradation）
 * ----------------------------
 * - 只在**确实解析出合法条目**时才剥掉那段文本；解析失败一律原样返回，
 *   绝不"猜个近似形状"把正文吃掉（把用户看得见的文字弄丢比显示一段 JSON 更糟）。
 * - 流式期间常见的"半截数组"（`[{"label":… ` 还没闭合）会被摘掉而不是闪一屏裸 JSON：
 *   该形态以 `[{` + `"label"` 起头，散文里不会出现，误伤面为零。
 * - 有条目但缺 `question` 的候选不静默丢弃整块：逐条判，合格的留下、不合格跳过。
 */

export interface FollowupHint {
  label: string;
  question: string;
}

const MAX_HINTS = 6;
const MAX_LABEL_CHARS = 60;
const MAX_QUESTION_CHARS = 500;

/** 起头特征：散文里不会出现 `[{` 紧跟 `"label"`，用它做廉价前置门（长文本每帧都跑正则太贵）。
 *  只查 `"label"` 不查 `"question"`：流式半截里 question 往往还没到。 */
const SHAPE_HINT = '"label"';

function toHints(raw: unknown): FollowupHint[] {
  if (!Array.isArray(raw)) return [];
  const out: FollowupHint[] = [];
  const seen = new Set<string>();
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue;
    const label = String((item as any).label ?? '').trim();
    const question = String((item as any).question ?? '').trim();
    if (!label || !question) continue;          // 缺任一项就不是「可点的问题」，跳过（不编造）
    const cut = { label: label.slice(0, MAX_LABEL_CHARS), question: question.slice(0, MAX_QUESTION_CHARS) };
    if (seen.has(cut.question)) continue;       // 同一问法重复出现不占两个坑
    seen.add(cut.question);
    out.push(cut);
    if (out.length >= MAX_HINTS) break;
  }
  return out;
}

/** 剥掉围栏代码块里的建议数组：```json [ {label,question},… ] ``` */
const FENCE_RE = /```(?:json|JSON)?\s*\n?([\s\S]*?)```/g;
/** 裸一行：整行以 `[` 起、`]` 止 */
const BARE_RE = /^[ \t]*\[[\s\S]*?\][ \t]*$/gm;
/** 流式半截：从 `[{`（带 "label"）到文本末尾还没闭合。排除 `]` —— 已闭合的完整数组
 *  必须走 ①/② 解析（解不出来就原样保留），否则会把“不是建议形状”的正文剔掉。 */
const PARTIAL_RE = /\[\s*\{\s*"label"\s*:[^\]]*$/;

/** 合并两处正文（reply 与流式 content）摘出的候选：同一问法不占两个坑，上限 6 条。 */
export function mergeFollowupHints(...groups: FollowupHint[][]): FollowupHint[] {
  const seen = new Set<string>();
  const out: FollowupHint[] = [];
  for (const group of groups) {
    for (const h of group) {
      if (seen.has(h.question)) continue;
      seen.add(h.question);
      out.push(h);
      if (out.length >= MAX_HINTS) return out;
    }
  }
  return out;
}

/**
 * 从正文里摘出「建议追问」块。
 *
 * @returns `clean` 去掉块之后的正文（无块时与入参逐字相同）；`hints` 解析出的候选（最多 6 条）
 */
export function extractFollowupHints(text: string): { clean: string; hints: FollowupHint[] } {
  const original = text || '';
  if (!original.includes(SHAPE_HINT)) {
    return { clean: original, hints: [] };
  }
  const hints: FollowupHint[] = [];
  let clean = original;

  // ① 围栏代码块（模型最常见的写法）
  clean = clean.replace(FENCE_RE, (whole, inner) => {
    try {
      const parsed = toHints(JSON.parse(String(inner).trim()));
      if (!parsed.length) return whole;          // 不是建议数组：原样保留（可能是真代码块）
      hints.push(...parsed);
      return '';
    } catch {
      return whole;                              // 解析失败：绝不动正文
    }
  });

  // ② 没打围栏的裸数组行
  if (!hints.length) {
    clean = clean.replace(BARE_RE, (whole) => {
      try {
        const parsed = toHints(JSON.parse(whole.trim()));
        if (!parsed.length) return whole;
        hints.push(...parsed);
        return '';
      } catch {
        return whole;
      }
    });
  }

  // ③ 流式半截：摘掉尾巴，避免闪一屏裸 JSON（等 done 再进来时会走 ①/② 收成 chips）
  let stripped = hints.length > 0;
  if (!hints.length && PARTIAL_RE.test(clean)) {
    clean = clean.replace(PARTIAL_RE, '');
    stripped = true;
  }

  if (!stripped) return { clean: original, hints: [] };
  return { clean: clean.replace(/\n{3,}/g, '\n\n').trim(), hints };
}
