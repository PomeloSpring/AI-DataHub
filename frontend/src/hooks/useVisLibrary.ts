import { useEffect, useMemo } from 'react';
import { create } from 'zustand';
import { fetchVisComponents, type VisComponent } from '@/api/visLibrary';

interface LibraryState {
  items: VisComponent[]; loading: boolean; error: string | null; loaded: boolean;
  refresh: () => Promise<void>;
}
let inflight: Promise<void> | null = null;
let againRequested = false;

/**
 * 拉取全量字模清单到全局 store。
 * 并发调用不丢弃“保存后又改了一次”的刷新：进行中再次触发时记 againRequested，
 * 本轮完成后紧接着再拉一轮，保证字模库保存后系统外壳与看板即时吃到最新定义。
 */
export function refreshVisLibrary(): Promise<void> {
  if (inflight) {
    againRequested = true;
    return inflight;
  }
  inflight = (async () => {
    useLibrary.setState({ loading: true, error: null });
    try {
      do {
        againRequested = false;
        // 清单一次取全（含下架与禁用），可见性在各消费口按口径过滤：
        // 管理页要能把禁用的字模列出来再启用，渲染/选择面则只认在用字模
        const items = await fetchVisComponents(true, true);
        useLibrary.setState({ items, loaded: true });
      } while (againRequested);
    } catch (error) {
      useLibrary.setState({ error: error instanceof Error && error.message.startsWith('字模接口')
        ? error.message : '字模库加载失败，请重试' });
    } finally {
      inflight = null;
      useLibrary.setState({ loading: false });
    }
  })();
  return inflight;
}

const useLibrary = create<LibraryState>(() => ({
  items: [], loading: false, error: null, loaded: false,
  refresh: refreshVisLibrary,
}));
export function useVisLibrary(includeInactive = false, includeDisabled = false) {
  const state = useLibrary();
  useEffect(() => { if (!state.loaded && !state.error) void state.refresh(); }, [state.loaded, state.error, state.refresh]);
  // 默认口径 = 在用字模（未下架且未禁用）：禁用后不得被任何选用面拿到（ui-vis-library-style §1）
  const items = useMemo(() => state.items.filter(c =>
    (includeInactive || !!c.is_active) && (includeDisabled || c.is_enabled !== 0)),
  [includeInactive, includeDisabled, state.items]);
  return { ...state, items };
}
