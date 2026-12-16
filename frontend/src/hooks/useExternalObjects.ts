/**
 * 其他生效模型的对象清单（跨系统关系的目标候选）—— 录入框与体检判定共用一份。
 *
 * 为什么需要它（2026-12-16）：`objects[].links[].target` 允许指向别的模型
 * （两个系统各自建模、不合并成一个业务模型），但目标清单**不属于本模型正文**。
 * 没有同一份清单就会各写各的判定：
 *   - 变更点录入框只列本模型对象 → 跨系统目标选不出来，只能手输 key（违反 ui-resource-display §2）；
 *   - 建模体检/对象检查器把合法的跨模型引用报成「孤儿关系 · 发布前必须处理」
 *     （而服务端 activate 实际不拦 links 悬空，文案与口径都不实）。
 *
 * 口径纪律：
 *   - 真值源是服务端 `GET /models/{id}/external-objects`（只取 active 模型、同域才可比、
 *     按用户授权数据源收口），前端不再自己拼第二套判断；
 *   - 模块级短 TTL 缓存 + 同模型请求去重（建模页多个页签同读一份，不重复打接口）；
 *   - **读失败必须回 `error` 给调用方上屏**：拿不到清单时不得把跨系统引用当合法放行，
 *     也不得假装“本就没有跨系统关系”（no-silent-degradation）。
 */
import { useCallback, useEffect, useMemo, useState } from 'react';
import { ontologyApi, type ExternalObjectRow } from '@/api/ontology';

const TTL_MS = 60_000;
const cache = new Map<number, { at: number; items: ExternalObjectRow[]; note: string }>();
const inflight = new Map<number, Promise<{ items: ExternalObjectRow[]; note: string }>>();

function fetchExternal(modelId: number): Promise<{ items: ExternalObjectRow[]; note: string }> {
  const hit = cache.get(modelId);
  if (hit && Date.now() - hit.at < TTL_MS) return Promise.resolve({ items: hit.items, note: hit.note });
  const running = inflight.get(modelId);
  if (running) return running;
  const task = ontologyApi.externalObjects(modelId)
    .then(({ data }) => {
      const items = Array.isArray(data?.items) ? data.items : [];
      const note = String(data?.note || '');
      cache.set(modelId, { at: Date.now(), items, note });
      return { items, note };
    })
    .finally(() => { inflight.delete(modelId); });
  inflight.set(modelId, task);
  return task;
}

/** 清空某模型的缓存并强制重取（发布/新建对象后调用，避免 60s 内清单滞后）。 */
export function invalidateExternalObjects(modelId: number) {
  cache.delete(modelId);
}

export function useExternalObjects(modelId: number, opts?: { enabled?: boolean }) {
  const enabled = opts?.enabled !== false;
  const [items, setItems] = useState<ExternalObjectRow[]>([]);
  const [note, setNote] = useState('');
  const [loading, setLoading] = useState(enabled);
  const [error, setError] = useState('');
  const [nonce, setNonce] = useState(0);

  useEffect(() => {
    if (!enabled || !modelId) {
      setItems([]); setNote(''); setLoading(false); setError('');
      return;
    }
    let cancelled = false;
    setLoading(true);
    setError('');
    fetchExternal(modelId)
      .then((r) => {
        if (cancelled) return;
        setItems(r.items);
        setNote(r.note);
        setLoading(false);
      })
      .catch((e: unknown) => {
        if (cancelled) return;
        const detail = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
        setItems([]);
        setNote('');
        setLoading(false);
        setError(typeof detail === 'string' && detail
          ? detail
          : String((e as { message?: string })?.message || e || ''));
      });
    return () => { cancelled = true; };
  }, [modelId, enabled, nonce]);

  const reload = useCallback(() => {
    cache.delete(modelId);
    setNonce((n) => n + 1);
  }, [modelId]);

  /** 归一后的小写 key 集（关系 target 与对象 key 的大小写/分隔符不敏感匹配） */
  const externalKeys = useMemo(
    () => new Set(items.map((r) => String(r.key || '').toLowerCase()).filter(Boolean)),
    [items]);

  const isExternal = useCallback(
    (key: string) => externalKeys.has(String(key || '').toLowerCase()),
    [externalKeys]);

  /** 显示用业务名：跨系统目标渲染成「业务名（模型名）」，不退回裸 key（ui-resource-display §1） */
  const nameOf = useCallback((key: string) => {
    const k = String(key || '').toLowerCase();
    const hit = items.find((r) => String(r.key || '').toLowerCase() === k);
    if (!hit) return String(key || '');
    const multi = hit.model_count > 1 ? ` 等 ${hit.model_count} 个模型` : '';
    return `${hit.display_name || hit.key}（${hit.model_name || ''}${multi}）`;
  }, [items]);

  return { items, note, loading, error, externalKeys, isExternal, nameOf, reload };
}
