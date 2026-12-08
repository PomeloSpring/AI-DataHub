/**
 * svgRaster 口径（含 `<foreignObject>` 的 SVG 不能直接画到画布）：
 *
 * 1. 只要 SVG 带 `<foreignObject>`，画到画布后画布即被污染，`toBlob` 抛 SecurityError
 *    （Chromium 实测：flowchart / stateDiagram / classDiagram 默认配置 100% 命中）——
 *    所以导出前必须把标签换成等价 SVG `<text>`；
 * 2. 换法按**浏览器真实行盒**（Range 实测）生成，不重新量宽度猜折行
 *    （历史缺陷：自己 measureText 再折行，会把边标签多折一行、文字溢出标签底框）；
 * 3. 文字样式走**内联 style**：mermaid 的 `<style>` 里 `.label text { text-anchor: middle }`
 *    优先级高于 presentation attribute，照属性写会整行左移半个行宽、长标签被画布裁掉；
 * 4. 换不动（公式 / 嵌入图片 / 量不到尺寸）必须显式抛错，不得静默丢内容。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import {
  hasForeignObject,
  replaceForeignObjectsWithText,
  toStandaloneSvg,
  SvgRasterUnsupportedError,
} from '../svgRaster';

const IDENTITY = { a: 1, b: 0, c: 0, d: 1, e: 0, f: 0 };
const ZERO_RECT = { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 };

const svgWith = (inner: string) =>
  `<svg xmlns="http://www.w3.org/2000/svg" width="200" height="100" viewBox="0 0 200 100">${inner}</svg>`;

const fo = (inner: string) =>
  `<g class="label"><foreignObject width="640px" height="640px">`
  + `<div xmlns="http://www.w3.org/1999/xhtml"><span class="nodeLabel">${inner}</span></div>`
  + `</foreignObject></g>`;

interface LineSpec { text: string; left: number; top: number }
const CHAR_WIDTH = 16;
const LINE_HEIGHT = 24;

/**
 * 模拟浏览器排版：按**文本节点内容**给出它实际占的行（行盒左上角 + 该行文字），
 * Range 的 `getClientRects` 按行给矩形、`getBoundingClientRect` 按字符所在行给矩形。
 */
function installLayout(specs: Map<string, LineSpec[]>) {
  const rectOfLine = (line: LineSpec) => {
    const width = line.text.length * CHAR_WIDTH;
    return {
      left: line.left,
      top: line.top,
      right: line.left + width,
      bottom: line.top + LINE_HEIGHT,
      width,
      height: LINE_HEIGHT,
    };
  };
  const linesOf = (node: Node | null) => specs.get((node as Text | null)?.data ?? '') ?? [];
  const range = {
    node: null as Node | null,
    start: 0,
    selectNodeContents(node: Node) { this.node = node; this.start = 0; },
    setStart(_node: Node, offset: number) { this.start = offset; },
    setEnd() {},
    getClientRects() { return linesOf(this.node).map(rectOfLine); },
    getBoundingClientRect() {
      const lines = linesOf(this.node);
      let consumed = 0;
      for (const line of lines) {
        if (this.start < consumed + line.text.length) {
          const left = line.left + (this.start - consumed) * CHAR_WIDTH;
          return {
            left,
            top: line.top,
            right: left + CHAR_WIDTH,
            bottom: line.top + LINE_HEIGHT,
            width: CHAR_WIDTH,
            height: LINE_HEIGHT,
          };
        }
        consumed += line.text.length;
      }
      return lines.length ? rectOfLine(lines[lines.length - 1]) : ZERO_RECT;
    },
  };
  vi.spyOn(document, 'createRange').mockReturnValue(range as any);
}

const mount = (markup: string): Element => {
  const host = document.createElement('div');
  host.innerHTML = markup;
  document.body.appendChild(host);
  return host.querySelector('svg') as Element;
};

beforeEach(() => {
  (SVGElement.prototype as any).getScreenCTM = () => IDENTITY;
});

afterEach(() => {
  delete (SVGElement.prototype as any).getScreenCTM;
  document.body.innerHTML = '';
  vi.restoreAllMocks();
});

describe('foreignObject 识别', () => {
  it('认得 foreignObject，普通 SVG 不误报', () => {
    expect(hasForeignObject(svgWith(fo('开始')))).toBe(true);
    expect(hasForeignObject(svgWith('<text x="0" y="0">开始</text>'))).toBe(false);
  });
});

describe('foreignObject → SVG 文本', () => {
  it('单行标签换成一个 <text>/<tspan>，文字一个不少，且样式走内联 style', () => {
    installLayout(new Map([['开始', [{ text: '开始', left: 10, top: 20 }]]]));
    const root = mount(svgWith(fo('开始')));

    const report = replaceForeignObjectsWithText(root);

    expect(report).toEqual({ converted: 1, fallback: 0, empty: 0 });
    expect(root.getElementsByTagName('foreignobject')).toHaveLength(0);
    const texts = root.getElementsByTagName('text');
    expect(texts).toHaveLength(1);
    const tspans = texts[0].getElementsByTagName('tspan');
    expect(tspans).toHaveLength(1);
    expect(tspans[0].textContent).toBe('开始');
    // 内联 style 压过 mermaid 的 `.label text { text-anchor: middle }`
    expect((texts[0] as SVGElement).style.getPropertyValue('text-anchor')).toBe('start');
    expect((tspans[0] as SVGElement).style.getPropertyValue('dominant-baseline')).toBe('central');
  });

  it('<br/> 分行：两个文本节点各占一行 → 两行 <text>，x 不漂移', () => {
    installLayout(new Map([
      ['第一行', [{ text: '第一行', left: 10, top: 20 }]],
      ['第二行', [{ text: '第二行', left: 10, top: 44 }]],
    ]));
    const root = mount(svgWith(fo('第一行<br/>第二行')));

    expect(replaceForeignObjectsWithText(root).converted).toBe(1);

    const texts = Array.from(root.getElementsByTagName('text'));
    expect(texts.map((t) => t.textContent)).toEqual(['第一行', '第二行']);
    const xs = texts.map((t) => Number(t.getElementsByTagName('tspan')[0].getAttribute('x')));
    const ys = texts.map((t) => Number(t.getElementsByTagName('tspan')[0].getAttribute('y')));
    expect(xs[0]).toBe(xs[1]);
    expect(ys[1]).toBeGreaterThan(ys[0]);
  });

  it('单个文本节点被浏览器自动折行：断行跟真实行盒走，不靠量宽度猜', () => {
    installLayout(new Map([['第一行第二行', [
      { text: '第一行', left: 10, top: 20 },
      { text: '第二行', left: 10, top: 44 },
    ]]]));
    const root = mount(svgWith(fo('第一行第二行')));

    expect(replaceForeignObjectsWithText(root).converted).toBe(1);

    const texts = Array.from(root.getElementsByTagName('text'));
    expect(texts.map((t) => t.textContent)).toEqual(['第一行', '第二行']);
  });

  it('<switch> 里的 foreignObject 直接移除，由 mermaid 自带的后备文本接管', () => {
    const root = mount(svgWith(
      '<switch><foreignObject width="10" height="10">'
      + '<div xmlns="http://www.w3.org/1999/xhtml">x</div></foreignObject>'
      + '<text x="0" y="0">后备</text></switch>',
    ));

    const report = replaceForeignObjectsWithText(root);

    expect(report).toEqual({ converted: 0, fallback: 1, empty: 0 });
    expect(root.getElementsByTagName('foreignobject')).toHaveLength(0);
    expect(root.textContent).toContain('后备');
  });

  it('没有可见文字的标签直接移除，不留污染源', () => {
    installLayout(new Map());
    const root = mount(svgWith(fo('')));

    expect(replaceForeignObjectsWithText(root)).toEqual({ converted: 0, fallback: 0, empty: 1 });
    expect(root.getElementsByTagName('foreignobject')).toHaveLength(0);
  });
});

describe('换不动必须显式报错（不得静默丢内容）', () => {
  it('公式标签：抛 formula', () => {
    const root = mount(svgWith(fo('<math><mi>x</mi></math>')));
    expect(() => replaceForeignObjectsWithText(root)).toThrowError(SvgRasterUnsupportedError);
    try {
      replaceForeignObjectsWithText(root);
    } catch (e) {
      expect((e as SvgRasterUnsupportedError).reason).toBe('formula');
    }
  });

  it('嵌入图片：抛 embedded-image', () => {
    const root = mount(svgWith(fo('<img src="https://example.com/a.png" />')));
    try {
      replaceForeignObjectsWithText(root);
      throw new Error('应当抛错');
    } catch (e) {
      expect((e as SvgRasterUnsupportedError).reason).toBe('embedded-image');
    }
  });

  it('量不到尺寸（无 getScreenCTM）：抛 unmeasurable', () => {
    delete (SVGElement.prototype as any).getScreenCTM;
    const root = mount(svgWith(fo('开始')));
    try {
      replaceForeignObjectsWithText(root);
      throw new Error('应当抛错');
    } catch (e) {
      expect((e as SvgRasterUnsupportedError).reason).toBe('unmeasurable');
    }
  });
});

describe('toStandaloneSvg', () => {
  it('产出不含 foreignObject 的独立 SVG，且用完即卸载宿主', () => {
    installLayout(new Map([['开始', [{ text: '开始', left: 10, top: 20 }]]]));
    const { markup: out, report } = toStandaloneSvg(svgWith(fo('开始')));

    expect(report.converted).toBe(1);
    expect(hasForeignObject(out)).toBe(false);
    expect(out).toContain('开始');
    expect(document.body.children).toHaveLength(0);
  });

  it('没有 foreignObject 时零改动（不得平白重排）', () => {
    const { markup, report } = toStandaloneSvg(svgWith('<text x="0" y="0">开始</text>'));

    expect(report).toEqual({ converted: 0, fallback: 0, empty: 0 });
    expect(hasForeignObject(markup)).toBe(false);
    expect(markup).toContain('开始');
  });

  it('没有 <svg> 根节点时显式报错', () => {
    expect(() => toStandaloneSvg('<div>not svg</div>')).toThrow();
  });
});

describe('jsdom 无布局时的兜底', () => {
  it('Range 量不到行盒时按整段单行输出，文字不丢', () => {
    vi.spyOn(document, 'createRange').mockReturnValue({
      selectNodeContents() {},
      setStart() {},
      setEnd() {},
      getClientRects: () => [],
      getBoundingClientRect: () => ZERO_RECT,
    } as any);
    const root = mount(svgWith(fo('开始')));

    expect(replaceForeignObjectsWithText(root).converted).toBe(1);
    expect(root.textContent).toContain('开始');
  });
});
