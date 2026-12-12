/**
 * Chat 组件的 theme-safe 守卫（防「写死颜色 → 换主题就花屏/看不清」回潮）。
 *
 * 根因：`tailwind.config.js` 是 `darkMode: ["class"]`，但 themeStore.applyTheme 只挂
 * `.light / .studio / .tech / .finance / .bento / .glass / .ainative / .medical / .datafoundry`，
 * **从不挂 `dark` 类**（dark 主题靠 `:root` 默认值）→ 一切 `dark:` 变体都是死代码：
 * 写了不生效，读者却以为"深色已适配"，实际渲染的是写死的那一支。
 * 同一类缺陷还有**不透明浅色档**（bg-purple-50 / border-amber-200 这类 50~300 档）：
 * 在深色主题下就是一块亮片。
 *
 * 口径：底/边用**带透明度**的色阶（两种主题都成立）、文字用语义令牌
 * （text-foreground / text-destructive / text-muted-foreground）。
 * 历史缺陷样例见 ThinkingBlockContrast.test.tsx（思考块对比度近乎为零）。
 */
import { describe, it, expect } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';

const CHAT_DIR = path.resolve(__dirname, '..');
const LOCALES = path.resolve(__dirname, '..', '..', '..', 'i18n', 'locales');

/** 只扫本目录的组件源码，不含 __tests__（用例里的 fixture 不受约束） */
const componentFiles = () =>
  fs.readdirSync(CHAT_DIR)
    .filter(f => f.endsWith('.tsx'))
    .map(f => path.join(CHAT_DIR, f));

/** 剥块注释 + 整行行注释：docstring 里会解释「为什么不能用 dark:」，那不是类名。
 *  不剥行尾注释 —— 宁可对注释里的类名误报，也不要漏掉真代码。 */
const stripComments = (src: string) =>
  src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');

/** 50~300 档 = 浅色档；不透明地写在深色主题下就是亮片 / 对比度归零 */
const LIGHT_SHADE = new RegExp(
  '\\b(?:bg|border|text|ring|from|via|to)-'
  + '(?:amber|purple|green|blue|sky|emerald|red|yellow|indigo|violet|rose|orange|teal|cyan|pink'
  + '|slate|gray|zinc|neutral|stone)-(?:50|100|200|300)\\b',
);

describe('Chat 组件 theme-safe 守卫', () => {
  it('扫描面没写错：必须真的读到 chat 目录下的组件（含本轮修过的几个）', () => {
    const files = componentFiles();
    expect(files.length).toBeGreaterThanOrEqual(20);
    for (const must of ['StageCard.tsx', 'ContextUsageChip.tsx', 'CapacityNotice.tsx', 'BotAvatar.tsx', 'DocEditorPanel.tsx']) {
      expect(files.some(f => f.endsWith(must)), `扫描面漏了 ${must}`).toBe(true);
    }
  });

  it('不得再有 dark: 变体（本站从不挂 dark 类 = 死代码）', () => {
    const hits: string[] = [];
    for (const file of componentFiles()) {
      const code = stripComments(fs.readFileSync(file, 'utf8'));
      code.split('\n').forEach((line, i) => {
        if (/\bdark:/.test(line)) hits.push(`${path.basename(file)}:${i + 1} ${line.trim()}`);
      });
    }
    expect(hits, `仍在写 dark: 变体:\n${hits.join('\n')}`).toEqual([]);
  });

  it('不得再写不透明浅色档底/边/字（深色主题下是亮片）', () => {
    const hits: string[] = [];
    for (const file of componentFiles()) {
      const code = stripComments(fs.readFileSync(file, 'utf8'));
      code.split('\n').forEach((line, i) => {
        const m = line.match(LIGHT_SHADE);
        if (m) hits.push(`${path.basename(file)}:${i + 1} ${m[0]}`);
      });
    }
    expect(hits, `仍在写浅色档:\n${hits.join('\n')}`).toEqual([]);
  });
});

describe('面向用户的文案不得再出现「开发模式」', () => {
  const localeFiles = () => {
    const out: string[] = [];
    for (const lng of ['zh-CN', 'en-US']) {
      const dir = path.join(LOCALES, lng);
      if (!fs.existsSync(dir)) continue;
      for (const f of fs.readdirSync(dir)) {
        if (f.endsWith('.json')) out.push(path.join(dir, f));
      }
    }
    return out;
  };

  it('扫描面没写错：双语 locale 都在', () => {
    const files = localeFiles();
    expect(files.some(f => f.endsWith(path.join('zh-CN', 'chat.json')))).toBe(true);
    expect(files.some(f => f.endsWith(path.join('en-US', 'chat.json')))).toBe(true);
  });

  it('zh-CN 不得出现「开发模式」、en-US 不得出现 dev mode（tab 名以库里的 display_name 为准）', () => {
    const hits: string[] = [];
    for (const file of localeFiles()) {
      const text = fs.readFileSync(file, 'utf8');
      const bad = file.includes('zh-CN') ? '开发模式' : /dev\s*mode/i;
      const found = typeof bad === 'string' ? text.includes(bad) : bad.test(text);
      if (found) hits.push(path.relative(LOCALES, file));
    }
    expect(hits, `仍在写「开发模式」: ${hits.join(', ')}`).toEqual([]);
  });
});
