/**
 * 画布主题接线用例 — 锁两件事（`.qoder/rules/ui-vis-library-style.md` §1/§4）：
 * 1. 令牌里的 `var()` 必须被解析成实色（mermaid 把颜色写进 SVG 表现属性，不吃 var）；
 * 2. mermaid 主题注入是**按图**的，且不能把模型自己写的配置弄坏（不注入时必须说明原因）。
 */
import { describe, expect, it } from 'vitest';
import {
  applyMermaidTheme, detectMermaidKind, mermaidFrontMatter, mermaidThemeVariables,
  normalizeHsl, resolveDiagramColors, resolveTokenColor,
} from '../diagramTheme';

/** 假变量表：不依赖 jsdom 的 getComputedStyle（它读不到 globals.css）。 */
const reader = (name: string) => ({
  '--card': '0 0% 100%',
  '--muted': '210 40% 96%',
  '--primary': '217 91% 60%',
}[name] || '');

describe('令牌解析', () => {
  it('CSS Color 4 空格语法归一到逗号语法', () => {
    expect(normalizeHsl('hsl(210 40% 96% / 0.35)')).toBe('hsla(210, 40%, 96%, 0.35)');
    expect(normalizeHsl('hsl(210, 40%, 96%)')).toBe('hsl(210, 40%, 96%)');
    // 裸三元组（字模里直接存 "210 40% 96%"）也要能用
    expect(normalizeHsl('210 40% 96%')).toBe('hsl(210, 40%, 96%)');
    expect(normalizeHsl('#E9ECF8')).toBe('#E9ECF8');
  });

  it('var() 被替换成实际值，而不是原样交给渲染器', () => {
    expect(resolveTokenColor('hsl(var(--card))', reader)).toBe('hsl(0, 0%, 100%)');
    expect(resolveTokenColor('hsl(var(--muted)/0.35)', reader)).toBe('hsla(210, 40%, 96%, 0.35)');
    // 变量读不到时保留原样（可诊断），不猜一个黑色把配置错误糊过去
    expect(resolveTokenColor('hsl(var(--nope))', () => '')).toContain('transparent');
  });

  it('整表解析只动颜色键，数值与字体名原样透传', () => {
    const out = resolveDiagramColors({
      nodeFill: 'hsl(var(--card))', nodeRadius: 12, fontFamily: 'Inter',
      stateKinds: { start: { stroke: 'hsl(var(--primary))', shape: 'pill' } },
    }, reader);
    expect(out.nodeFill).toBe('hsl(0, 0%, 100%)');
    expect(out.nodeRadius).toBe(12);
    expect(out.fontFamily).toBe('Inter');
    expect(out.stateKinds.start.stroke).toBe('hsl(217, 91%, 60%)');
    expect(out.stateKinds.start.shape).toBe('pill');
  });
});

describe('mermaid 图型识别', () => {
  it('从源码首行判档位，决定读主题包 diagrams.<kind>', () => {
    expect(detectMermaidKind('graph TD\n  A-->B')).toBe('flowchart');
    expect(detectMermaidKind('sequenceDiagram\n  A->>B: x')).toBe('sequence');
    expect(detectMermaidKind('mindmap\n  root((x))')).toBe('mindmap');
    expect(detectMermaidKind('classDiagram\nclass A')).toBe('architecture');
    expect(detectMermaidKind('stateDiagram-v2\n  [*] --> A')).toBe('state_machine');
    // front matter / 注释不能干扰判型（否则主题会读错档）
    expect(detectMermaidKind('---\ntitle: x\n---\nflowchart LR\n  A-->B')).toBe('flowchart');
  });
});

describe('mermaid 主题注入', () => {
  const vars = mermaidThemeVariables({
    nodeFill: '#ffffff', nodeStroke: '#E9ECF8', nodeTextColor: '#262626',
    edgeColor: '#3A4149', laneBg: '#E9ECF0', edgeLabelBg: '#ffffff',
    nodeFontSize: 13, stateKinds: { error: { stroke: '#D81B60', fill: '#fff', text: '#D81B60' } },
  });

  it('令牌映射到 themeVariables 的实际键名（空值不写）', () => {
    expect(vars.primaryColor).toBe('#ffffff');
    expect(vars.primaryBorderColor).toBe('#E9ECF8');
    expect(vars.lineColor).toBe('#3A4149');
    expect(vars.clusterBkg).toBe('#E9ECF0');
    expect(vars.fontSize).toBe('13px');
    expect(vars.errorBorderColor).toBe('#D81B60');
    expect(Object.values(vars).every((v) => v !== '' && v !== undefined)).toBe(true);
  });

  it('front matter 结构合法：config.theme=base 才吃 themeVariables', () => {
    const head = mermaidFrontMatter({ primaryColor: '#fff' });
    expect(head.startsWith('---\n')).toBe(true);
    expect(head).toContain("  theme: 'base'");
    expect(head).toContain('    primaryColor: "#fff"');
  });

  it('普通图被注入主题', () => {
    const out = applyMermaidTheme('graph TD\n  A-->B', vars);
    expect(out.injected).toBe(true);
    expect(out.code.startsWith('---\nconfig:')).toBe(true);
    expect(out.code).toContain('graph TD');
  });

  it('已有 front matter 的图不覆盖，并说明原因（不静默假装已按主题）', () => {
    const out = applyMermaidTheme('---\ntitle: T\n---\ngraph TD\n A-->B', vars);
    expect(out.injected).toBe(false);
    expect(out.reason).toBe('has-front-matter');
  });

  it('init 指令里的配色被摘掉、其余配置保留（字模库是配色唯一真值源）', () => {
    const out = applyMermaidTheme('%%{init: {"theme": "forest", "flowchart": {"htmlLabels": false}}}%%\ngraph TD\n A-->B', vars);
    expect(out.injected).toBe(true);
    expect(out.code).toContain('"flowchart"');
    expect(out.code).not.toContain('forest');
    expect(out.code).not.toMatch(/%%\{init:.*themeVariables/);
  });

  it('init 指令解析不了时整段原样保留并报告（不产出坏图）', () => {
    const out = applyMermaidTheme('%%{init: {broken json}}%%\ngraph TD\n A-->B', vars);
    expect(out.injected).toBe(false);
    expect(out.reason).toBe('unparsable-init-directive');
  });
});
