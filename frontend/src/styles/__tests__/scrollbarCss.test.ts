import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, it, expect } from 'vitest'

/**
 * 滚动条样式契约（globals.css 唯一口径）。
 *
 * 用户反馈两件事，都出在弹窗上：
 * 1. 滚动条是白色的，和弹窗背景融为一体 —— 根因是原先 thumb 取 `hsl(var(--muted))`，
 *    而浅色主题里 `--muted` 与 `--secondary` 同值（亮度 93%~97%），弹窗底是 `bg-card`（白），
 *    同色即等于看不见。口径改为主题中性前景色 + alpha：`--muted-foreground` 在九套主题里
 *    都是中调，深浅主题都可辨。
 * 2. 弹窗是圆角的，滚动条会超出弹窗 —— webkit 滚动条画在 padding box 右缘且不被父级圆角
 *    裁切，滚到轨道两端就压在 `rounded-2xl` 的角上。做法是**内缩胶囊**：透明边框让出边缘
 *    + `background-clip: content-box` + 全圆角。
 *
 * 形状只允许在全局定义一处：主题块原先各写 `border-radius: 4px`（把胶囊打回方角），
 * `.datafoundry` 还另写 `width: 6px`（6px 轨道装 3px 内缩边框 = 滚动条被压到 0 宽，直接消失）。
 * 本文件把「颜色可按主题调、形状不得另写」钉死。
 *
 * 另外不得出现标准 `scrollbar-color` / `scrollbar-width`：按 MDN，只要计算值不是 auto，
 * 浏览器就忽略整个 ::-webkit-scrollbar 家族（且可继承，写在 html 上波及全站），
 * 本套胶囊/内缩/主题色会一次性失效——Firefox 91+ 本身支持 ::-webkit-scrollbar，无需兜底。
 */
const css = readFileSync(resolve(process.cwd(), 'src/styles/globals.css'), 'utf-8')

/** 取规则块正文（从 selector 到第一个 `}`） */
const blockOf = (selector: string): string => {
  const at = css.indexOf(selector + ' {')
  return at < 0 ? '' : css.slice(at, css.indexOf('}', at))
}

/** 去掉注释后的正文：护栏断言只看真声明，不被注释里的同名字样误判 */
const code = css.replace(/\/\*[\s\S]*?\*\//g, '')

describe('滚动条颜色与形状契约', () => {
  it('thumb 走主题中性前景色的 alpha，且不得再取 --muted（浅色主题里它≈白，就是"看不见"的根因）', () => {
    const body = blockOf('::-webkit-scrollbar-thumb')
    const color = body.match(/background:\s*hsl\(var\(--muted-foreground\)\s*\/\s*([\d.]+)\)/)
    expect(color, 'thumb 必须用 --muted-foreground 配 alpha').not.toBeNull()
    expect(Number(color![1])).toBeGreaterThan(0)
    expect(Number(color![1]), '必须半透明，否则成了硬贴一块灰条').toBeLessThan(1)
    // hover 同样走变量，不允许硬编码色值
    const hover = blockOf('::-webkit-scrollbar-thumb:hover')
    expect(hover).toMatch(/hsl\(var\(--muted-foreground\)\s*\/\s*[\d.]+\)/)
    // 滚动条自家人不得再取裸 --muted（它在浅色主题里≈白；其它规则用 --muted 是正常的）
    for (const sel of ['::-webkit-scrollbar-thumb', '::-webkit-scrollbar-thumb:hover']) {
      expect(blockOf(sel), `${sel} 不得取裸 --muted`).not.toMatch(/var\(--muted\)(?!-foreground)/)
    }
  })

  it('形状是内缩胶囊：透明边框 + background-clip + 全圆角（缺一即滚动条压出圆角）', () => {
    const body = blockOf('::-webkit-scrollbar-thumb')
    expect(body).toMatch(/border:\s*3px solid transparent/)
    expect(body).toContain('background-clip: content-box')
    expect(body).toMatch(/border-radius:\s*9999px/)
    // 轨道必须比 thumb 宽（3px×2 内缩后仍有可见厚度）
    const size = blockOf('::-webkit-scrollbar')
    expect(size).toMatch(/width:\s*10px/)
  })

  it('唯一实现处：主题块只调颜色，不得另写 border-radius，也不得另写滚动条尺寸', () => {
    for (const sel of [
      '.glass ::-webkit-scrollbar-thumb',
      '.ainative ::-webkit-scrollbar-thumb',
      '.medical ::-webkit-scrollbar-thumb',
      '.datafoundry ::-webkit-scrollbar-thumb',
    ]) {
      const body = blockOf(sel)
      expect(body, `${sel} 必须存在（主题强调色口径）`).not.toBe('')
      expect(body, `${sel} 不得另写形状`).not.toMatch(/border-radius|background-clip|border:/)
    }
    // 尺寸规则全局只有一处：主题再写 width 会把内缩后的滚动条压成 0 宽（历史缺陷）
    const sizeRules = css.match(/(^|[\s,])::?-webkit-scrollbar \{/g) ?? []
    expect(sizeRules).toHaveLength(1)
    // 只适配浅色底的硬编码不得回归
    expect(blockOf('.datafoundry ::-webkit-scrollbar-thumb')).not.toMatch(/rgb\(13 13 13/)
  })

  it('不得设标准 scrollbar-color / scrollbar-width：非 auto 会让浏览器直接忽略 ::-webkit-scrollbar 家族', () => {
    // 一旦回归，上面所有胶囊/内缩/主题色口径在 Chrome 里集体失效（看起来改了、实际没变）
    expect(code).not.toMatch(/(^|[;\s{])scrollbar-color\s*:/)
    expect(code).not.toMatch(/(^|[;\s{])scrollbar-width\s*:/)
  })

  it('弹窗圆角是设计意图：不得用"去掉圆角"来掩盖滚动条越界', () => {
    const dialog = readFileSync(resolve(process.cwd(), 'src/components/ui/dialog.tsx'), 'utf-8')
    expect(dialog).toMatch(/BASE_CONTENT_CLASSES[\s\S]{0,600}rounded-2xl/)
  })
})
