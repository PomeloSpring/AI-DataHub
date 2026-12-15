/**
 * 画布类产物的主题接线 — 把字模库解析出的图形令牌变成两条渲染通道都能直接消费的东西：
 *
 * ① `resolveDiagramColors()`：给 DiagramCanvas（自绘 SVG）用的**实色**令牌；
 * ② `mermaidThemeVariables()` + `applyMermaidTheme()`：给 MermaidBlock 用的 themeVariables。
 *
 * 为什么要收到一处（`.qoder/rules/ui-vis-library-style.md` §1/§2）：
 * 用户反馈「Qoder 画布出的图比我们好看」，根因不是缺模型能力，而是渲染面不吃主题令牌 ——
 * mermaid 侧长期 `theme: 'default'` 硬编码，切深色主题、改字模库，图一字节都不变。
 * 两条通道共用同一份 `resolveDiagramStyle()` 结果，于是改字模全端生效、切主题即时换装。
 *
 * 为什么必须解析成实色而不是把 `hsl(var(--card))` 直接交给渲染器：
 * SVG **表现属性**（`fill="..."`）不支持 `var()`，mermaid 写出的正是表现属性；canvas 光栅化
 * 同样不解析变量。所以凡"颜色要离开主文档 DOM"（mermaid 属性、导出 SVG/PNG、iframe）都必须
 * 先把令牌取成实际值 —— 与报表 iframe 不继承主文档变量那次缺陷同一判据。
 */
import { DARK_COLORS, LIGHT_COLORS, readToken } from './chartTheme';
import type { DiagramKind } from './dashboardDesign';

/** 读 CSS 变量的**原始值**（形如 `210 40% 96%`），不做 hsl() 包装 —— 包装由调用侧表达式决定。 */
export type RawVarReader = (name: string) => string;

export const defaultRawVarReader: RawVarReader = (name) => {
  try {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  } catch {
    return '';
  }
};

const VAR_RE = /var\(\s*(--[\w-]+)\s*(?:,[^)]*)?\)/g;
/** 裸 HSL 三元组（可能带 alpha）：字模里允许直接写 `210 40% 96%` 或 `210 40% 96% / 0.35`。 */
const BARE_HSL_RE = /^-?[\d.]+\s+[\d.]+%\s+[\d.]+%(?:\s*\/\s*[\d.]+%?)?$/;

/**
 * 把 CSS Color 4 的空格语法归一到逗号语法：`hsl(210 40% 96% / 0.35)` → `hsla(210, 40%, 96%, 0.35)`。
 *
 * 与 `chartTheme.readToken` 同一动机（G2/canvas 的颜色解析器不吃空格语法），但这里覆盖面更广：
 * 令牌可能写成 `hsl(var(--muted)/0.35)`，替换 var 后才出现空格语法，必须再过一遍归一。
 */
export function normalizeHsl(input: string): string {
  const value = String(input || '').trim();
  if (!value) return '';
  const wrapped = /^hsla?\((.+)\)$/i.exec(value);
  if (wrapped) {
    const [channels, alpha] = splitAlpha(wrapped[1]);
    const parts = channels.split(/[\s,]+/).filter(Boolean);
    if (parts.length >= 3) {
      const head = parts.slice(0, 3).join(', ');
      return alpha ? `hsla(${head}, ${alpha})` : `hsl(${head})`;
    }
    return value;
  }
  if (BARE_HSL_RE.test(value)) {
    const [channels, alpha] = splitAlpha(value);
    const head = channels.split(/[\s,]+/).filter(Boolean).slice(0, 3).join(', ');
    return alpha ? `hsla(${head}, ${alpha})` : `hsl(${head})`;
  }
  return value;
}

/** 按最后一个 `/` 拆通道与 alpha（`hsl(var(--x)/0.35)` 替换后形如 `220 16% 93%/0.35`）。 */
function splitAlpha(body: string): [string, string | undefined] {
  const idx = body.lastIndexOf('/');
  if (idx < 0) return [body, undefined];
  return [body.slice(0, idx), body.slice(idx + 1).trim() || undefined];
}

/**
 * 单个令牌值 → 可用颜色：替换 `var(--x)` 为实际值并归一语法。
 *
 * 变量读不到（SSR/jsdom/字模写错变量名）时保留原样返回，**不猜色**：
 * 让上层看到"这个旋钮没解析出来"，比静默换成黑色更容易发现配置错误。
 */
export function resolveTokenColor(value: unknown, read: RawVarReader = defaultRawVarReader): string {
  const raw = String(value ?? '').trim();
  if (!raw) return '';
  const filled = raw.replace(VAR_RE, (_m, name: string) => read(name) || 'transparent');
  return normalizeHsl(filled);
}

/** 颜色类旋钮的判定：只有这些后缀/前缀的键需要解析 var()，数值与字体名原样透传。 */
const COLOR_KEY_RE = /(Fill|Stroke|Color|Text|Bg$|^background$|border)/i;

/**
 * 图形令牌整表解析：标量颜色转实色、数值原样、`stateKinds` 逐档递归。
 *
 * 导出与对话内渲染共用这份结果，保证「看到的」与「下载到的」是同一套颜色
 * （所见即所导，与 MermaidBlock 的 `resolveExportBackground` 同一口径）。
 */
export function resolveDiagramColors(
  style: Record<string, any>,
  read: RawVarReader = defaultRawVarReader,
): Record<string, any> {
  const out: Record<string, any> = {};
  for (const [key, value] of Object.entries(style || {})) {
    if (key === 'stateKinds') {
      const kinds: Record<string, any> = {};
      for (const [kind, sub] of Object.entries((value || {}) as Record<string, any>)) {
        const resolved: Record<string, any> = {};
        for (const [sk, sv] of Object.entries(sub || {})) {
          resolved[sk] = COLOR_KEY_RE.test(sk) || sk === 'fill' || sk === 'stroke' || sk === 'text'
            ? resolveTokenColor(sv, read)
            : sv;
        }
        kinds[kind] = resolved;
      }
      out.stateKinds = kinds;
      continue;
    }
    if (typeof value === 'string' && (COLOR_KEY_RE.test(key) || value.includes('var('))) {
      out[key] = resolveTokenColor(value, read);
      continue;
    }
    out[key] = value;
  }
  return out;
}

/** 画布产物的 mermaid 图型 → 我们的图形样式档位（决定读主题包 `diagrams.<kind>`）。 */
export function detectMermaidKind(code: string): DiagramKind {
  const head = String(code || '')
    .replace(/^\s*---[\s\S]*?\n---\s*/, '')          // 跳过 front matter
    .replace(/^\s*(%%\{[\s\S]*?\}%%|%%[^\n]*)\n?/gm, '') // 跳过注释与指令
    .trim()
    .split(/\s+/)[0] || '';
  if (/^statemachinery|^state$/i.test(head) || /stateDiagram/i.test(String(code || '').slice(0, 400))) return 'state_machine';
  if (/^sequenceDiagram/i.test(head)) return 'sequence';
  if (/^mindmap/i.test(head)) return 'mindmap';
  if (/^(classDiagram|erDiagram|gitGraph|architecture)$/.test(head)) return 'architecture';
  return 'flowchart';
}

/**
 * 图形令牌 → mermaid themeVariables（键名以 mermaid v12 配置文档为准）。
 *
 * 只映射"我们真的想统一"的那些：节点底/描边/文字、连线、分组（泳道）底、连线标签底、
 * 字号与字体、时序图参与者与消息色。刻意不映射 curve/padding 等布局项 —— 那些由
 * 主题包的间距令牌统一，交给 mermaid 自己会与我们自绘画布的排版语汇打架。
 */
export function mermaidThemeVariables(colors: Record<string, any>): Record<string, string> {
  const kinds = colors.stateKinds || {};
  const vars: Record<string, string | undefined> = {
    primaryColor: colors.nodeFill,
    primaryBorderColor: colors.nodeStroke,
    primaryTextColor: colors.nodeTextColor,
    secondaryColor: kinds.decision?.fill || colors.groupBg,
    tertiaryColor: kinds.terminal?.fill || colors.laneBg,
    lineColor: colors.edgeColor,
    textColor: colors.nodeTextColor,
    mainBkg: colors.nodeFill,
    nodeBorder: colors.nodeStroke,
    nodeTextColor: colors.nodeTextColor,
    clusterBkg: colors.laneBg,
    clusterBorder: colors.laneStroke,
    edgeLabelBackground: colors.edgeLabelBg,
    labelBackground: colors.edgeLabelBg,
    titleColor: colors.laneTitleColor,
    // 时序图（sequence）：参与者框与消息线
    actorBkg: colors.nodeFill,
    actorBorder: colors.nodeStroke,
    actorTextColor: colors.nodeTextColor,
    actorLineColor: colors.edgeColor,
    signalColor: colors.edgeColor,
    signalTextColor: colors.edgeLabelColor,
    labelBoxBkgColor: colors.edgeLabelBg,
    labelBoxBorderColor: colors.nodeStroke,
    labelTextColor: colors.edgeLabelColor,
    noteBkgColor: colors.groupBg,
    noteTextColor: colors.groupTextColor,
    // 类图/ER 图文字
    classText: colors.nodeTextColor,
    // 异常/终止档：stateDiagram 的 error 系列键
    errorColor: kinds.error?.text,
    errorBackgroundColor: kinds.error?.fill,
    errorBorderColor: kinds.error?.stroke,
    fontSize: colors.nodeFontSize ? `${colors.nodeFontSize}px` : undefined,
    fontFamily: colors.fontFamily,
  };
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(vars)) if (v) out[k] = String(v);
  return out;
}

const FRONT_MATTER_RE = /^\s*---[ \t]*\r?\n([\s\S]*?)\r?\n---[ \t]*\r?\n/;
const INIT_DIRECTIVE_RE = /%%\{\s*init\s*:([\s\S]*?)\}\%%/;

function yamlQuote(value: string): string {
  return `"${value.replace(/\\/g, '\\\\').replace(/"/g, '\\"')}"`;
}

/** 生成 mermaid front matter（YAML）。空对象返回空串，避免给图塞一段无意义头。 */
export function mermaidFrontMatter(vars: Record<string, string>): string {
  const keys = Object.keys(vars || {});
  if (!keys.length) return '';
  const lines = ['---', 'config:', "  theme: 'base'", '  themeVariables:'];
  for (const k of keys) lines.push(`    ${k}: ${yamlQuote(vars[k])}`);
  lines.push('---', '');
  return lines.join('\n');
}

export interface MermaidThemeResult {
  code: string;
  /** 是否真的注入了主题（false 时 reason 说明为什么没注入 —— 不得静默假装已按主题） */
  injected: boolean;
  reason?: string;
}

/**
 * 把主题注入一段 mermaid 源码。
 *
 * 三条规则（都是为了让"统一"不靠破坏用户的图）：
 * 1. 原文已有 front matter：**不注入**。两处 config 合并要么吃掉模型的、要么产出非法 YAML，
 *    风险高于收益；技能正文负责约束模型不要自己写配色。
 * 2. 原文有 `%%{init: ...}%%` 且能按 JSON 解析：只摘掉其中的 `theme`/`themeVariables`
 *    （其余配置保留），让字模库成为配色的唯一真值源；解析失败则整段原样保留并报告原因。
 * 3. 其余情况：前置生成 front matter（mermaid v10+ 支持，按图生效，**无并发串色**——
 *    不去动全局 `mermaid.initialize`，多个图同时渲染也不会互相覆盖配置）。
 */
export function applyMermaidTheme(code: string, vars: Record<string, string>): MermaidThemeResult {
  const source = String(code || '');
  if (!Object.keys(vars || {}).length) return { code: source, injected: false, reason: 'no-theme-tokens' };
  if (FRONT_MATTER_RE.test(source)) return { code: source, injected: false, reason: 'has-front-matter' };

  const directive = INIT_DIRECTIVE_RE.exec(source);
  let body = source;
  if (directive) {
    let parsed: any;
    try {
      parsed = JSON.parse(directive[1].trim());
    } catch {
      return { code: source, injected: false, reason: 'unparsable-init-directive' };
    }
    if (parsed && typeof parsed === 'object') {
      delete parsed.theme;
      delete parsed.themeVariables;
      const rest = JSON.stringify(parsed);
      body = source.replace(INIT_DIRECTIVE_RE, `%%{init: ${rest}}%%`);
    }
  }
  return { code: `${mermaidFrontMatter(vars)}${body}`, injected: true };
}

/**
 * 画布产物的系列色板（分组着色/多类目节点用）：主题包 `palette` 优先 →
 * CSS 变量 `--chart-1..10` → chartTheme 的兑色板。
 *
 * 与 DashboardChart 同一取色顺序（不是第二套口径）：无变量环境（jsdom/离屏）下
 * 两者会退到同一张经典盘，不会出现“图与图表同主题不同色”。
 */
export function diagramPalette(colors: Record<string, any>, isDark: boolean): string[] {
  const raw = Array.isArray(colors?.palette) ? colors.palette.filter(Boolean) : [];
  if (raw.length) return raw.map((v: string) => resolveTokenColor(v));
  const fromVars = Array.from({ length: 10 }, (_, i) => readToken(`--chart-${i + 1}`, ''));
  if (fromVars.some(Boolean)) return fromVars.filter(Boolean);
  return isDark ? DARK_COLORS : LIGHT_COLORS;
}
