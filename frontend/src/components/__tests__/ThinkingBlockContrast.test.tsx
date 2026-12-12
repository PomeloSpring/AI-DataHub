/**
 * ThinkingBlock 可读性回归（用户报障：Studio 模式下「思考」过程看不清）。
 *
 * 根因：组件原先用 `dark:` 变体做暗色适配，但本站主题切换只改 :root / .light / .studio /
 * .tech 这些类（themeStore.applyTheme 从不挂 `dark` 类，见 stores/__tests__/themeStore.test.ts），
 * 所以 `dark:` 分支是死代码 —— 实际渲染 = 写死的浅紫底（bg-purple-50/50）叠深色主题的浅灰字
 * （.studio 的 --muted-foreground 亮度 55%），两者亮度几乎相同 → 对比度近乎为零。
 *
 * 口径：思考块与相邻的工具调用行（ToolCallTimeline）一样只走语义令牌，底色/字色在任何主题下
 * 都由 --muted / --border / --foreground 决定，不再写死具体色值。
 */
import { describe, it, expect } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';
import { render, screen, fireEvent } from '@testing-library/react';
import ThinkingBlock from '../ThinkingBlock';

const SRC = path.resolve(__dirname, '..', 'ThinkingBlock.tsx');
// > 80 字：折叠态预览会截断成「前 80 字...」，展开态正文才是完整文本，便于分别断言
const CONTENT =
  '先确认用户要改的是哪个本体：输入框上方已指定「官网业务本体」，因此不需要再列一遍本体清单，' +
  '直接按该本体的 canonical doc 逐个对象核对属性业务名是否齐全。';

describe('ThinkingBlock 思考过程可读性', () => {
  it('源码不得再依赖 dark: 变体或写死浅色底（dark: 在本站不生效 = 死代码）', () => {
    // 先剥注释：文件头 docstring 会解释「为什么不能用 dark:」，那不是类名
    const code = fs.readFileSync(SRC, 'utf8')
      .replace(/\/\*[\s\S]*?\*\//g, '')
      .replace(/\/\/.*$/gm, '');
    expect(code).not.toMatch(/dark:/);
    for (const dead of ['bg-purple-50', 'text-purple-600', 'border-purple-200', 'hover:bg-purple-100']) {
      expect(code, `仍在写死浅色底/字色: ${dead}`).not.toContain(dead);
    }
    // pl-5.5 不在 Tailwind 默认间距档里（写了等于没写，正文会贴到竖线上）
    expect(code).not.toContain('pl-5.5');
  });

  it('折叠态：容器与标题走语义令牌，渲染结果里没有 dark: 类', () => {
    const { container } = render(<ThinkingBlock content={CONTENT} />);
    const root = container.firstElementChild as HTMLElement;
    expect(root.className).toContain('border-border');
    expect(root.className).toContain('bg-muted/40');
    expect(screen.getByText('思考').className).toContain('text-foreground');
    expect(container.innerHTML).not.toMatch(/dark:/);
  });

  it('展开态：正文用前景色（不是次要灰），左侧竖线用 border 令牌', () => {
    const { container } = render(<ThinkingBlock content={CONTENT} />);
    fireEvent.click(screen.getByText('思考'));
    const body = container.querySelector('.border-l-2') as HTMLElement;
    expect(body.className).toContain('text-foreground/90');
    expect(body.className).toContain('border-border');
    expect(body.className).not.toContain('text-muted-foreground');
    expect(body.textContent).toContain('官网业务本体');
  });
});
