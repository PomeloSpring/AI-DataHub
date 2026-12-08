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
 *    生成中按钮禁用并转圈，失败必须显式报错，不允许静默无反应。
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, cleanup, fireEvent, act, within } from '@testing-library/react';

// mermaid v12 真实产物形态：width="100%" + style max-width + viewBox，无 height
const REAL_SVG = vi.hoisted(() =>
  '<svg id="m1" width="100%" xmlns="http://www.w3.org/2000/svg" class="flowchart" '
  + 'style="max-width: 136px;" viewBox="-8 -8 136 40" role="graphics-document document"></svg>');

vi.mock('mermaid', () => ({
  default: {
    initialize: () => {},
    render: async () => ({ svg: REAL_SVG }),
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

import MermaidBlock, { resolveSvgSize, withIntrinsicSize } from '../MermaidBlock';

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

const ctx = { scale: vi.fn(), drawImage: vi.fn() };
const createdCanvases: HTMLCanvasElement[] = [];
let toBlob: ReturnType<typeof vi.spyOn>;
let anchorClick: ReturnType<typeof vi.spyOn>;
let getContext: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  imageMode = 'load';
  releaseImage = null;
  createdCanvases.length = 0;
  toastCalls.length = 0;
  ctx.scale.mockClear();
  ctx.drawImage.mockClear();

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
});

describe('MermaidBlock 流程图控件', () => {
  it('无标题也常驻右上角工具条：缩小 / 放大 / 还原 / 展开 / 下载', async () => {
    const { container } = await renderBlock();
    for (const label of ['缩小', '放大', '还原大小', '展开全屏查看', '下载 SVG', '下载 PNG']) {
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

    fireEvent.click(within(container).getByLabelText('还原大小'));
    expect(host(container).style.width).toBe('100%');
  });

  it('缩放有上下限：不会无限放大、也不会缩到看不见', async () => {
    const { container } = await renderBlock();
    const zoomOut = within(container).getByLabelText('缩小');
    for (let i = 0; i < 12; i += 1) fireEvent.click(zoomOut);
    expect(host(container).style.width).toBe('20%');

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
