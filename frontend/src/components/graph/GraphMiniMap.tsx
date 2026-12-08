import { forwardRef, useEffect, useImperativeHandle, useMemo, useRef, type PointerEvent as ReactPointerEvent } from 'react';
import type { Node } from '@xyflow/react';

/**
 * 画布版缩略图（替换 ReactFlow 自带 `<MiniMap>`）。
 *
 * 为什么不用自带的：自带 MiniMap 订阅 viewport store，**平移/缩放每一帧**都要把
 * 上千个节点重新协调成 SVG `<rect>` 并重绘——在 1200 节点图上它自己就是拖画布卡顿的
 * 主要来源之一。这里改成：
 * - 节点层用 `<canvas>` 一次性绘制（不进 React 协调、不进 DOM 树）；
 * - 视口框是一个绝对定位的 div，由调用方在 `onMove` 里**直接改 style**（imperative，
 *   不 setState、不触发组件重渲染）。
 * 信息口径与自带 MiniMap 一致：画的就是当前渲染在画布上的那批节点，按类型着色。
 */

export interface GraphMiniMapHandle {
  /** 视口矩形（flow 坐标）。传 null 隐藏。 */
  setViewportRect: (rect: { x: number; y: number; width: number; height: number } | null) => void;
}

interface GraphMiniMapProps {
  nodes: Node[];
  colorOf: (node: Node) => string;
  width?: number;
  height?: number;
  /** 点击/拖动缩略图时回调 flow 坐标，由调用方决定如何移动视口 */
  onNavigate?: (flowX: number, flowY: number) => void;
  className?: string;
}

const PAD = 4;

const GraphMiniMap = forwardRef<GraphMiniMapHandle, GraphMiniMapProps>(function GraphMiniMap(
  { nodes, colorOf, width = 140, height = 90, onNavigate, className },
  ref,
) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const rectRef = useRef<HTMLDivElement>(null);
  const dragRef = useRef(false);

  // 包围盒 → 缩略图坐标换算（画布与视口框共用同一套换算）
  const bounds = useMemo(() => {
    let x0 = Infinity;
    let y0 = Infinity;
    let x1 = -Infinity;
    let y1 = -Infinity;
    for (const node of nodes) {
      const w = node.width ?? 72;
      const h = node.height ?? 72;
      x0 = Math.min(x0, node.position.x);
      y0 = Math.min(y0, node.position.y);
      x1 = Math.max(x1, node.position.x + w);
      y1 = Math.max(y1, node.position.y + h);
    }
    if (!Number.isFinite(x0)) return null;
    const bw = Math.max(x1 - x0, 1);
    const bh = Math.max(y1 - y0, 1);
    const scale = Math.min((width - PAD * 2) / bw, (height - PAD * 2) / bh);
    return {
      x0, y0, bw, bh, scale,
      ox: (width - bw * scale) / 2 - x0 * scale,
      oy: (height - bh * scale) / 2 - y0 * scale,
    };
  }, [nodes, width, height]);

  const boundsRef = useRef(bounds);
  boundsRef.current = bounds;

  useImperativeHandle(ref, () => ({
    setViewportRect(rect) {
      const el = rectRef.current;
      const b = boundsRef.current;
      if (!el) return;
      if (!rect || !b) {
        el.style.display = 'none';
        return;
      }
      el.style.display = 'block';
      el.style.left = `${rect.x * b.scale + b.ox}px`;
      el.style.top = `${rect.y * b.scale + b.oy}px`;
      el.style.width = `${Math.max(2, rect.width * b.scale)}px`;
      el.style.height = `${Math.max(2, rect.height * b.scale)}px`;
    },
  }), []);

  // 节点层：只在节点集合/坐标变化时重画（拖节点时每帧重画，但只是 canvas 填充，不进 React）
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas || !bounds) return;
    let raf = 0;
    const draw = () => {
      raf = 0;
      const dpr = (typeof window !== 'undefined' && window.devicePixelRatio) || 1;
      canvas.width = Math.round(width * dpr);
      canvas.height = Math.round(height * dpr);
      let ctx: CanvasRenderingContext2D | null = null;
      try {
        // 非浏览器环境（jsdom 等）没有 2d 上下文：拿不到就跳过绘制，缩略图退化为空框。
        ctx = canvas.getContext('2d');
      } catch {
        ctx = null;
      }
      if (!ctx) return;
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, width, height);
      for (const node of nodes) {
        const w = (node.width ?? 72) * bounds.scale;
        const h = (node.height ?? 72) * bounds.scale;
        const x = node.position.x * bounds.scale + bounds.ox;
        const y = node.position.y * bounds.scale + bounds.oy;
        ctx.fillStyle = colorOf(node);
        // 圆角矩形：与自带 MiniMap 的 nodeBorderRadius 观感一致（老浏览器无 roundRect 时退化为直角）
        const r = Math.min(w, h) / 2;
        ctx.beginPath();
        if (typeof ctx.roundRect === 'function') {
          ctx.roundRect(x, y, Math.max(w, 1.5), Math.max(h, 1.5), r);
        } else {
          ctx.rect(x, y, Math.max(w, 1.5), Math.max(h, 1.5));
        }
        ctx.fill();
      }
    };
    raf = requestAnimationFrame(draw);
    return () => cancelAnimationFrame(raf);
  }, [nodes, bounds, width, height, colorOf]);

  const toFlow = (event: ReactPointerEvent<HTMLDivElement>) => {
    const b = boundsRef.current;
    if (!b || !onNavigate) return;
    const box = event.currentTarget.getBoundingClientRect();
    const px = event.clientX - box.left;
    const py = event.clientY - box.top;
    onNavigate((px - b.ox) / b.scale, (py - b.oy) / b.scale);
  };

  return (
    <div
      className={className}
      style={{ width, height }}
      onPointerDown={(event) => {
        dragRef.current = true;
        event.currentTarget.setPointerCapture?.(event.pointerId);
        toFlow(event);
      }}
      onPointerMove={(event) => {
        if (dragRef.current) toFlow(event);
      }}
      onPointerUp={() => { dragRef.current = false; }}
      onPointerCancel={() => { dragRef.current = false; }}
    >
      <canvas ref={canvasRef} style={{ width, height, display: 'block' }} />
      <div
        ref={rectRef}
        className="pointer-events-none absolute border border-primary/70 bg-primary/10"
        style={{ display: 'none' }}
      />
    </div>
  );
});

export default GraphMiniMap;
