/**
 * MermaidBlock（Chat 流程图控件）口径：
 *
 * 1. 右上角工具条**常驻**——原先缩放/下载只在有 title 时挂在标题栏，
 *    无标题的大流程图（状态机、多对象流程）既不能缩也看不全；
 * 2. 缩放走**宽度百分比**而不是 `transform: scale()`（transform 不参与布局：
 *    放大后右侧被容器裁掉、缩小后下方留一大片空白）；
 * 3. 展开（全屏）挂到 `document.body`：Chat 消息容器可能带 transform，会让 `fixed` 失效；
 *    ESC / 「收起」都能退出，且退出后必须恢复页面滚动；
 * 4. 无标题时内容区顶部让位，工具条不压住流程图右上角；
 * 5. **下载必须有反馈有结局**：PNG 画布尺寸取 `viewBox`（mermaid 的 `width="100%"` 没有固有尺寸，
 *    旧实现拿 `img.width` 当画布 → 0×0 → `toBlob` 回 null → 点了完全没反应）；
 *    生成中按钮禁用并转圈，失败必须显式报错，不允许静默无反应；
 * 6. **渲染失败的异常日志不许上页面**：mermaid 默认会把「Syntax error in text」错误 SVG 挂到
 *    document.body 且失败路径不清理（页面左下角堆叠英文报错），必须 suppressErrorRendering + 兜底清临时容器；
 *    页面只给中文原因，英文原文与内部资源 URL 进控制台。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, cleanup, fireEvent, act, within } from '@testing-library/react';

// mermaid v12 真实产物形态：width="100%" + style max-width + viewBox，无 height
const REAL_SVG = vi.hoisted(() =>
  '<svg id="m1" width="100%" xmlns="http://www.w3.org/2000/svg" class="flowchart" '
  + 'style="max-width: 136px;" viewBox="-8 -8 136 40" role="graphics-document document"></svg>');

// mermaid 默认产出的形态：标签是 <foreignObject> 里的 HTML——直接画到画布会污染画布
const foSvg = (label: string) =>
  '<svg id="m2" width="100%" xmlns="http://www.w3.org/2000/svg" style="max-width: 136px;" viewBox="-8 -8 136 40">'
  + '<g class="label"><foreignObject width="640px" height="640px">'
  + `<div xmlns="http://www.w3.org/1999/xhtml"><span class="nodeLabel">${label}</span></div>`
  + '</foreignObject></g></svg>';
const FO_SVG = foSvg('开始');
const FORMULA_SVG = foSvg('<math><mi>x</mi></math>');

const mermaidSvg = vi.hoisted(() => ({ current: '' }));

/**
 * 渲染结局按调用顺序消费（缺省/null = 成功，Error = 抛错），用来复刻
 * 「模块加载失败重试一次」与「语法错误不重试」两条链路。
 */
const mermaidState = vi.hoisted(() => ({
  outcomes: [] as (Error | null)[],
  initializeCalls: [] as any[],
  renderIds: [] as string[],
  /** 送进 mermaid 的源码：锁"主题按 front matter 注入"这条链路（改全局 initialize 会串色） */
  renderCodes: [] as string[],
}));

// 字模库替身：主题接线要读字模，而全局 zustand 单例在整文件跑完后会带着上一次用例的
// error 状态串进来（表现为"降级提示"抢了"未注入提示"的位置）。这里给固定态，用例互不干扰。
vi.mock('@/hooks/useVisLibrary', () => ({
  useVisLibrary: () => ({ items: [], loading: false, error: null, loaded: true, refresh: () => {} }),
}));

vi.mock('mermaid', () => ({
  default: {
    initialize: (config: any) => { mermaidState.initializeCalls.push(config); },
    render: async (id: string, code: string) => {
      mermaidState.renderIds.push(id);
      mermaidState.renderCodes.push(code);
      // 复刻真实 mermaid：先在 body 建临时容器，成功自己清掉，**失败原样留下**
      //（线上左下角堆叠的英文报错就是这些残留）
      const temp = document.createElement('div');
      temp.id = `d${id}`;
      document.body.appendChild(temp);
      const outcome = mermaidState.outcomes.shift();
      if (outcome) throw outcome;
      temp.remove();
      return { svg: mermaidSvg.current };
    },
  },
}));

const toastCalls = vi.hoisted(() => [] as { kind: string; message: string; options?: any }[]);
vi.mock('@/lib/toast', () => ({
  toast: {
    error: (message: string, options?: any) => { toastCalls.push({ kind: 'error', message, options }); },
    success: (message: string, options?: any) => { toastCalls.push({ kind: 'success', message, options }); },
    info: (message: string, options?: any) => { toastCalls.push({ kind: 'info', message, options }); },
    warning: (message: string, options?: any) => { toastCalls.push({ kind: 'warning', message, options }); },
  },
}));

import MermaidBlock, { computeFitScale, resolveExportBackground, resolveSvgSize, withIntrinsicSize } from '../MermaidBlock';

const CODE = 'graph TD; A-->B';

async function renderBlock(title?: string) {
  const utils = render(<MermaidBlock code={CODE} title={title} />);
  await act(async () => {}); // flush mermaid.render 的 promise
  return utils;
}

/** 图形宿主 = 唯一带 style width 的 div（工具条与内容区都不带 width） */
const host = (container: HTMLElement) => container.querySelector('div[style*="width"]') as HTMLElement;
const scroller = (container: HTMLElement) => host(container).parentElement as HTMLElement;

// —— 下载链路的环境替身：jsdom 既不加载图片也不实现 canvas ——
type ImageMode = 'load' | 'error' | 'manual';
let imageMode: ImageMode = 'load';
let releaseImage: (() => void) | null = null;

class FakeImage {
  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  width = 0;
  height = 0;
  set src(_value: string) {
    if (imageMode === 'load') queueMicrotask(() => this.onload?.());
    else if (imageMode === 'error') queueMicrotask(() => this.onerror?.());
    else releaseImage = () => this.onload?.();
  }
}

const ctx = { scale: vi.fn(), drawImage: vi.fn(), fillRect: vi.fn(), fillStyle: '' };
const createdCanvases: HTMLCanvasElement[] = [];
let toBlob: ReturnType<typeof vi.spyOn>;
let anchorClick: ReturnType<typeof vi.spyOn>;
let getContext: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  mermaidSvg.current = REAL_SVG;
  mermaidState.outcomes.length = 0;
  mermaidState.renderIds.length = 0;
  imageMode = 'load';
  releaseImage = null;
  createdCanvases.length = 0;
  toastCalls.length = 0;
  ctx.scale.mockClear();
  ctx.drawImage.mockClear();
  ctx.fillRect.mockClear();
  ctx.fillStyle = '';

  vi.stubGlobal('Image', FakeImage);
  getContext = vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(ctx as any);
  toBlob = vi.spyOn(HTMLCanvasElement.prototype, 'toBlob')
    .mockImplementation(((cb: BlobCallback) => cb(new Blob(['png'], { type: 'image/png' }))) as any);
  anchorClick = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
  vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:mock');
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});

  const realCreateElement = document.createElement.bind(document);
  vi.spyOn(document, 'createElement').mockImplementation(((tag: any, options?: any) => {
    const el = realCreateElement(tag, options);
    if (String(tag).toLowerCase() === 'canvas') createdCanvases.push(el as HTMLCanvasElement);
    return el;
  }) as any);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  delete (SVGElement.prototype as any).getScreenCTM;
});

describe('MermaidBlock 流程图控件', () => {
  it('无标题也常驻右上角工具条：缩小 / 放大 / 还原 / 展开 / 下载', async () => {
    const { container } = await renderBlock();
    for (const label of ['缩小', '放大', '适应全貌', '展开全屏查看', '下载 SVG', '下载 PNG']) {
      expect(within(container).getByLabelText(label)).toBeInTheDocument();
    }
  });

  it('缩放按宽度百分比生效（放大可横向滚动、缩小真变小），还原回 100%', async () => {
    const { container } = await renderBlock();
    expect(host(container).style.width).toBe('100%');

    fireEvent.click(within(container).getByLabelText('缩小'));
    expect(host(container).style.width).toBe('80%');

    fireEvent.click(within(container).getByLabelText('放大'));
    fireEvent.click(within(container).getByLabelText('放大'));
    expect(host(container).style.width).toBe('120%');

    fireEvent.click(within(container).getByLabelText('适应全貌'));
    expect(host(container).style.width).toBe('100%');
  });

  it('缩放有上下限：不会无限放大、也不会缩到看不见', async () => {
    const { container } = await renderBlock();
    const zoomOut = within(container).getByLabelText('缩小');
    for (let i = 0; i < 12; i += 1) fireEvent.click(zoomOut);
    expect(host(container).style.width).toBe('10%');

    const zoomIn = within(container).getByLabelText('放大');
    for (let i = 0; i < 20; i += 1) fireEvent.click(zoomIn);
    expect(host(container).style.width).toBe('300%');
  });

  it('展开挂到 document.body 的全屏层（fixed 不被消息容器 transform 破坏），ESC 收起并恢复滚动', async () => {
    const { container } = await renderBlock();
    fireEvent.click(within(container).getByLabelText('展开全屏查看'));

    const layer = document.body.querySelector('.fixed.inset-0') as HTMLElement;
    expect(layer).not.toBeNull();
    expect(within(layer).getByText('流程图')).toBeInTheDocument();
    expect(within(layer).getByLabelText('收起')).toBeInTheDocument();
    expect(document.body.style.overflow).toBe('hidden');

    fireEvent.keyDown(window, { key: 'Escape' });
    expect(document.body.querySelector('.fixed.inset-0')).toBeNull();
    expect(document.body.style.overflow).toBe('');
  });

  it('全屏层里的「收起」按钮同样能退出', async () => {
    const { container } = await renderBlock();
    fireEvent.click(within(container).getByLabelText('展开全屏查看'));
    const layer = document.body.querySelector('.fixed.inset-0') as HTMLElement;
    fireEvent.click(within(layer).getByLabelText('收起'));
    expect(document.body.querySelector('.fixed.inset-0')).toBeNull();
  });

  it('无标题时内容区顶部让位，工具条不压住流程图右上角', async () => {
    const { container } = await renderBlock();
    expect(scroller(container).className).toContain('pt-11');
  });

  it('有标题时标题栏右侧留出工具条宽度，正文不再额外让位', async () => {
    const { container } = await renderBlock('订单状态机');
    expect(within(container).getByText('订单状态机')).toBeInTheDocument();
    expect(scroller(container).className).toContain('pt-3');
    expect(scroller(container).className).not.toContain('pt-11');
  });
});

describe('鼠标滚轮缩放', () => {
  it('卡片内普通滚轮不缩放（不劫持 Chat 长会话滚动），按住 Ctrl / ⌘ 才缩放', async () => {
    const { container } = await renderBlock();
    expect(host(container).style.width).toBe('100%');

    fireEvent.wheel(scroller(container), { deltaY: -100 });
    expect(host(container).style.width).toBe('100%');

    fireEvent.wheel(scroller(container), { deltaY: -100, ctrlKey: true });
    expect(host(container).style.width).toBe('110%');

    fireEvent.wheel(scroller(container), { deltaY: 100, ctrlKey: true });
    expect(host(container).style.width).toBe('100%');

    fireEvent.wheel(scroller(container), { deltaY: -100, metaKey: true });
    expect(host(container).style.width).toBe('110%');
  });

  it('全屏层直接滚轮缩放（不必按 Ctrl），上下限与按钮一致', async () => {
    const { container } = await renderBlock();
    fireEvent.click(within(container).getByLabelText('展开全屏查看'));

    const layer = document.body.querySelector('.fixed.inset-0') as HTMLElement;
    const fullHost = layer.querySelector('div[style*="width"]') as HTMLElement;
    const fullScroller = fullHost.parentElement as HTMLElement;
    expect(fullHost.style.width).toBe('100%');

    fireEvent.wheel(fullScroller, { deltaY: -100 });
    expect(fullHost.style.width).toBe('110%');

    for (let i = 0; i < 40; i += 1) fireEvent.wheel(fullScroller, { deltaY: -100 });
    expect(fullHost.style.width).toBe('300%');
  });

  it('滚轮缩放后「适应全貌」仍能回到自适应值', async () => {
    const { container } = await renderBlock();
    fireEvent.wheel(scroller(container), { deltaY: -100, ctrlKey: true });
    expect(host(container).style.width).toBe('110%');

    fireEvent.click(within(container).getByLabelText('适应全貌'));
    expect(host(container).style.width).toBe('100%');
  });
});

describe('PNG 导出尺寸解析', () => {
  it('mermaid 的 width="100%" 不当像素，优先取 viewBox', () => {
    expect(resolveSvgSize(REAL_SVG)).toEqual({ width: 136, height: 40 });
  });

  it('没有 viewBox 时取绝对 width/height；百分比或缺失一律判未知（不许猜）', () => {
    expect(resolveSvgSize('<svg width="640" height="480"></svg>')).toEqual({ width: 640, height: 480 });
    expect(resolveSvgSize('<svg width="100%" height="100%"></svg>')).toBeNull();
    expect(resolveSvgSize('<svg></svg>')).toBeNull();
    expect(resolveSvgSize('<div>not svg</div>')).toBeNull();
  });

  it('注入固有尺寸：去掉百分比宽高与 max-width，且不留重复属性', () => {
    const out = withIntrinsicSize(REAL_SVG, 136, 40);
    expect(out).toContain('width="136"');
    expect(out).toContain('height="40"');
    expect(out).not.toContain('100%');
    expect(out).not.toContain('max-width');
    expect(out.match(/\bwidth=/g)?.length).toBe(1);
    expect(out.match(/\bheight=/g)?.length).toBe(1);
  });
});

describe('下载：有反馈、有结局', () => {
  it('PNG 画布尺寸取 viewBox×2（不是 0×0），成功后真的触发下载', async () => {
    const { container } = await renderBlock();
    await act(async () => { fireEvent.click(within(container).getByLabelText('下载 PNG')); });

    expect(createdCanvases).toHaveLength(1);
    expect(createdCanvases[0].width).toBe(272);
    expect(createdCanvases[0].height).toBe(80);
    expect(getContext).toHaveBeenCalled();
    expect(ctx.drawImage).toHaveBeenCalledWith(expect.anything(), 0, 0, 136, 40);
    expect(toBlob).toHaveBeenCalled();
    expect(anchorClick).toHaveBeenCalledTimes(1);
    expect((anchorClick.mock.instances[0] as HTMLAnchorElement).download).toBe('diagram.png');
    expect(toastCalls).toHaveLength(0);
  });

  it('生成中有反馈：按钮禁用并转圈，结束后恢复可点', async () => {
    imageMode = 'manual';
    const { container } = await renderBlock();
    fireEvent.click(within(container).getByLabelText('下载 PNG'));

    const busy = within(container).getByLabelText('正在生成图片…');
    expect(busy).toBeDisabled();
    expect(busy.querySelector('.animate-spin')).not.toBeNull();

    await act(async () => { releaseImage?.(); });
    expect(within(container).getByLabelText('下载 PNG')).not.toBeDisabled();
  });

  it('图片载入失败必须显式报错（不静默），按钮恢复可点', async () => {
    imageMode = 'error';
    const { container } = await renderBlock();
    await act(async () => { fireEvent.click(within(container).getByLabelText('下载 PNG')); });

    expect(toastCalls.filter((c) => c.kind === 'error')).toHaveLength(1);
    expect(anchorClick).not.toHaveBeenCalled();
    expect(within(container).getByLabelText('下载 PNG')).not.toBeDisabled();
  });

  it('toBlob 返回 null（画布被污染等）同样报错，不得当成成功', async () => {
    toBlob.mockImplementation(((cb: BlobCallback) => cb(null)) as any);
    const { container } = await renderBlock();
    await act(async () => { fireEvent.click(within(container).getByLabelText('下载 PNG')); });

    expect(toastCalls.filter((c) => c.kind === 'error')).toHaveLength(1);
    expect(anchorClick).not.toHaveBeenCalled();
  });

  it('SVG 下载直接落文件，不走画布', async () => {
    const { container } = await renderBlock();
    fireEvent.click(within(container).getByLabelText('下载 SVG'));

    expect(anchorClick).toHaveBeenCalledTimes(1);
    expect((anchorClick.mock.instances[0] as HTMLAnchorElement).download).toBe('diagram.svg');
    expect(getContext).not.toHaveBeenCalled();
  });
});

describe('PNG 必须是实底：透明图贴到深色背景上白字与半透明标签框会看不见', () => {
  it('取图所在容器的实际不透明背景色，先铺底再画图', async () => {
    const { container } = await renderBlock();
    const card = container.firstElementChild as HTMLElement;
    card.style.backgroundColor = 'rgb(15, 23, 42)';

    await act(async () => { fireEvent.click(within(container).getByLabelText('下载 PNG')); });

    expect(ctx.fillStyle).toBe('rgb(15, 23, 42)');
    expect(ctx.fillRect).toHaveBeenCalledWith(0, 0, 136, 40);
    expect(ctx.drawImage).toHaveBeenCalled();
  });

  it('祖先链全透明 / 半透明时铺白，不得产出透底图', async () => {
    const { container } = await renderBlock();
    const card = container.firstElementChild as HTMLElement;
    card.style.backgroundColor = 'rgba(15, 23, 42, 0.5)'; // 半透明不算实底

    await act(async () => { fireEvent.click(within(container).getByLabelText('下载 PNG')); });

    expect(ctx.fillStyle).toBe('#ffffff');
    expect(ctx.fillRect).toHaveBeenCalled();
  });

  it('resolveExportBackground：就近取不透明色，忽略 transparent 与 rgba(…,0)', () => {
    const outer = document.createElement('div');
    const inner = document.createElement('div');
    outer.appendChild(inner);
    document.body.appendChild(outer);
    try {
      expect(resolveExportBackground(inner)).toBe('#ffffff');

      outer.style.backgroundColor = 'rgb(1, 2, 3)';
      inner.style.backgroundColor = 'rgba(0, 0, 0, 0)';
      expect(resolveExportBackground(inner)).toBe('rgb(1, 2, 3)');

      inner.style.backgroundColor = 'rgb(9, 9, 9)';
      expect(resolveExportBackground(inner)).toBe('rgb(9, 9, 9)');
    } finally {
      outer.remove();
    }
  });
});

/** jsdom 没有布局：给净化链路最小的几何替身（单行、零尺寸即可）。 */
const installRasterStubs = () => {
  (SVGElement.prototype as any).getScreenCTM = () => ({ a: 1, b: 0, c: 0, d: 1, e: 0, f: 0 });
  vi.spyOn(document, 'createRange').mockReturnValue({
    selectNodeContents() {},
    setStart() {},
    setEnd() {},
    getClientRects: () => [],
    getBoundingClientRect: () => ({ left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 }),
  } as any);
};

describe('含 foreignObject 的图：导出前必须净化', () => {
  it('HTML 标签先换成 SVG 文本再光栅化，导出成功（否则画布被污染）', async () => {
    mermaidSvg.current = FO_SVG;
    installRasterStubs();
    const { container } = await renderBlock();
    await act(async () => { fireEvent.click(within(container).getByLabelText('下载 PNG')); });

    expect(toastCalls.filter((c) => c.kind === 'error')).toHaveLength(0);
    expect(toBlob).toHaveBeenCalled();
    expect(anchorClick).toHaveBeenCalledTimes(1);
  });

  it('公式标签换不动：显式报错并指向 SVG 下载，不得出缺标签的图', async () => {
    mermaidSvg.current = FORMULA_SVG;
    installRasterStubs();
    const { container } = await renderBlock();
    await act(async () => { fireEvent.click(within(container).getByLabelText('下载 PNG')); });

    const errors = toastCalls.filter((c) => c.kind === 'error');
    expect(errors).toHaveLength(1);
    expect(String(errors[0].options?.description)).toContain('下载 SVG');
    expect(toBlob).not.toHaveBeenCalled();
    expect(anchorClick).not.toHaveBeenCalled();
  });

  it('浏览器判画布被污染（SecurityError）时给出可操作提示，而不是甩原始报错', async () => {
    toBlob.mockImplementation((() => {
      const error = new Error("Failed to execute 'toBlob' on 'HTMLCanvasElement': Tainted canvases may not be exported.");
      error.name = 'SecurityError';
      throw error;
    }) as any);
    const { container } = await renderBlock();
    await act(async () => { fireEvent.click(within(container).getByLabelText('下载 PNG')); });

    const errors = toastCalls.filter((c) => c.kind === 'error');
    expect(errors).toHaveLength(1);
    expect(String(errors[0].options?.description)).toContain('下载 SVG');
    expect(anchorClick).not.toHaveBeenCalled();
  });
});

// 很高的图（纵向状态机）：默认必须缩到一屏看全貌
const TALL_SVG = '<svg id="m3" width="100%" xmlns="http://www.w3.org/2000/svg" '
  + 'style="max-width: 136px;" viewBox="-8 -8 136 800"></svg>';
// 很宽的图（横向流程图）：默认不放大超过容器宽度
const WIDE_SVG = '<svg id="m4" width="100%" xmlns="http://www.w3.org/2000/svg" '
  + 'style="max-width: 800px;" viewBox="-8 -8 800 136"></svg>';

/** jsdom 没有布局：给容器宽度与视口高度，让自适应算得出来。 */
const stubLayout = (clientWidth: number, viewportHeight: number) => {
  Object.defineProperty(HTMLElement.prototype, 'clientWidth', { configurable: true, get: () => clientWidth });
  const prev = window.innerHeight;
  Object.defineProperty(window, 'innerHeight', { configurable: true, writable: true, value: viewportHeight });
  return () => {
    delete (HTMLElement.prototype as any).clientWidth;
    Object.defineProperty(window, 'innerHeight', { configurable: true, writable: true, value: prev });
  };
};

describe('默认自适应：一屏看全貌，细节交给放大 / 全屏', () => {
  it('图比一屏高：默认缩到整张图落在可用高度内，而不是 100%', async () => {
    mermaidSvg.current = TALL_SVG;
    const restore = stubLayout(900, 900);
    try {
      const { container } = await renderBlock();
      const width = Number.parseInt(host(container).style.width, 10);
      expect(width).toBeLessThan(100);

      const size = resolveSvgSize(TALL_SVG)!;
      const renderedHeight = (900 - 24) * (width / 100) * (size.height / size.width);
      expect(renderedHeight).toBeLessThanOrEqual(Math.round(900 * 0.65));
    } finally { restore(); }
  });

  it('放大以自适应值为基数；「适应全貌」回到自适应值（不是固定 100%）', async () => {
    mermaidSvg.current = TALL_SVG;
    const restore = stubLayout(900, 900);
    try {
      const { container } = await renderBlock();
      const fitWidth = host(container).style.width;
      expect(fitWidth).toBe('11%');

      fireEvent.click(within(container).getByLabelText('放大'));
      expect(host(container).style.width).toBe('31%');

      fireEvent.click(within(container).getByLabelText('适应全貌'));
      expect(host(container).style.width).toBe(fitWidth);
    } finally { restore(); }
  });

  it('宽图不放大：算出的 scale > 1 时夹到 100%', async () => {
    mermaidSvg.current = WIDE_SVG;
    const restore = stubLayout(900, 900);
    try {
      const { container } = await renderBlock();
      expect(host(container).style.width).toBe('100%');
    } finally { restore(); }
  });

  it('computeFitScale：量不到尺寸（无 viewBox / 容器未布局）返回 1，不猜', () => {
    expect(computeFitScale({ viewBoxWidth: 0, viewBoxHeight: 800, containerWidth: 876, viewportHeight: 900 })).toBe(1);
    expect(computeFitScale({ viewBoxWidth: 136, viewBoxHeight: 800, containerWidth: 0, viewportHeight: 900 })).toBe(1);
    expect(computeFitScale({ viewBoxWidth: 136, viewBoxHeight: 800, containerWidth: 876, viewportHeight: 900 })).toBe(0.11);
    // 超长图夹到下限，不会缩到看不见
    expect(computeFitScale({ viewBoxWidth: 136, viewBoxHeight: 20000, containerWidth: 876, viewportHeight: 900 })).toBe(0.1);
  });
});

describe('渲染失败：异常日志不许上页面', () => {
  const syntaxError = () => new Error("Parse error on line 2:\ngraph TD; A --\n--------------^\nExpecting 'STR'");
  const loadError = () => new Error(
    'Failed to fetch dynamically imported module: https://datapilot.example.com/assets/sequenceDiagram-P04LG4MO.js',
  );

  beforeEach(() => {
    // 上一个用例重试的尾巴（600ms 后才发第二次 render）可能把残留带过来，用例内断言必须从干净 body 开始
    document.querySelectorAll('div[id^="dmermaid-"]').forEach((el) => el.remove());
    vi.spyOn(console, 'error').mockImplementation(() => {});
    vi.spyOn(console, 'warn').mockImplementation(() => {});
  });

  it('initialize 关掉 mermaid 自带的错误 SVG（否则它会画到 body 且失败不清理）', () => {
    expect(mermaidState.initializeCalls[0]).toMatchObject({ suppressErrorRendering: true });
  });

  it('失败后 body 不留临时容器（页面左下角不再堆叠英文报错）', async () => {
    mermaidState.outcomes.push(syntaxError());
    await renderBlock();
    expect(document.querySelectorAll('div[id^="dmermaid-"]')).toHaveLength(0);
  });

  it('页面只给中文原因 + 控制台提示，不显示英文原文与内部资源 URL', async () => {
    vi.useFakeTimers();
    try {
      mermaidState.outcomes.push(loadError(), loadError());
      const { container } = render(<MermaidBlock code={CODE} />);
      await act(async () => {});
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });

      expect(within(container).getByText('Mermaid 渲染失败')).toBeInTheDocument();
      expect(within(container).getByText('流程图组件资源加载失败，请刷新页面重试')).toBeInTheDocument();
      expect(within(container).getByText('详细错误信息已输出到浏览器控制台')).toBeInTheDocument();
      expect(container.textContent).not.toContain('dynamically imported module');
      expect(container.textContent).not.toContain('datapilot.example.com');
    } finally {
      vi.useRealTimers();
    }
  });

  it('语法错误给的是语法类提示，且不重试（重试没意义）', async () => {
    mermaidState.outcomes.push(syntaxError());
    const { container } = await renderBlock();

    expect(within(container).getByText('图表语法有误，无法渲染')).toBeInTheDocument();
    expect(mermaidState.renderIds).toHaveLength(1);
  });

  it('原文完整进控制台（失败必须可诊断）', async () => {
    const error = syntaxError();
    mermaidState.outcomes.push(error);
    await renderBlock();

    expect(console.error).toHaveBeenCalledWith('[MermaidBlock] 渲染失败', error);
  });

  it('模块加载失败重试一次：重试成功就正常出图', async () => {
    vi.useFakeTimers();
    try {
      mermaidState.outcomes.push(loadError(), null);
      const { container } = render(<MermaidBlock code={CODE} />);
      await act(async () => {});
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });

      expect(mermaidState.renderIds).toHaveLength(2);
      expect(host(container).style.width).toBe('100%');
      expect(within(container).queryByText('Mermaid 渲染失败')).toBeNull();
      expect(document.querySelectorAll('div[id^="dmermaid-"]')).toHaveLength(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it('模块加载失败两次仍失败：显式报错，不静默出空白', async () => {
    vi.useFakeTimers();
    try {
      mermaidState.outcomes.push(loadError(), loadError());
      const { container } = render(<MermaidBlock code={CODE} />);
      await act(async () => {});
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });

      expect(mermaidState.renderIds).toHaveLength(2);
      expect(within(container).getByText('流程图组件资源加载失败，请刷新页面重试')).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('主题同源：mermaid 按图注入字模库令牌', () => {
  beforeEach(() => {
    mermaidState.outcomes = [];
    mermaidState.renderIds = [];
    mermaidState.renderCodes = [];
    mermaidState.initializeCalls = [];
    mermaidSvg.current = REAL_SVG;
  });
  afterEach(() => cleanup());

  it('普通图：渲染前注入 front matter（theme=base + themeVariables），而不是改全局 initialize', async () => {
    render(<MermaidBlock code="graph TD; A-->B" />);
    await act(async () => {});
    const sent = mermaidState.renderCodes[0] || '';
    expect(sent.startsWith('---\nconfig:')).toBe(true);
    expect(sent).toContain("theme: 'base'");
    expect(sent).toContain('themeVariables:');
    expect(sent).toContain('graph TD; A-->B');
    // 主题按图走，全局配置不得被逐图改写（并发多图会互相覆盖）
    expect(mermaidState.initializeCalls.length).toBeLessThanOrEqual(1);
  });

  it('图自带 front matter 时不覆盖，并在卡片上说明未套用系统主题', async () => {
    const own = '---\ntitle: 自带配置\n---\ngraph TD; A-->B';
    const { getByText } = render(<MermaidBlock code={own} />);
    await act(async () => {});
    expect(mermaidState.renderCodes[0]).toBe(own);
    expect(getByText('该图自带配色配置，未套用系统主题（不覆盖图内设置）')).toBeTruthy();
  });
});
