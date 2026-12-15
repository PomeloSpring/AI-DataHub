/**
 * 关键词搜索框：停手 delay 后才把值提交到服务端（防抖），提交时回到第 1 页。
 *
 * 为什么单独成 hook：任务监控与评测中心都是「服务端筛选 + 分页」的列表页，
 * 各写一份防抖曾踩过同一类缺陷（effect 在首次挂载时也触发，翻页被“弹回”第 1 页）。
 * 口径只留这一处。
 *
 * 用法：`const kw = useKeywordFilter(() => setPage(1))`；请求参数取
 * `kw.committed`（不是 `kw.input`），输入框绑 `kw.input` / `kw.setInput`。
 */
import { useCallback, useEffect, useRef, useState } from 'react';

export interface KeywordFilter {
  /** 输入框实时值 */
  input: string;
  setInput: (v: string) => void;
  /** 已提交给服务端的值（防抖后） */
  committed: string;
  /** 清空输入与已提交值（重置筛选时用） */
  clear: () => void;
}

export function useKeywordFilter(resetPage: () => void, delay = 300): KeywordFilter {
  const [input, setInput] = useState('');
  const [committed, setCommitted] = useState('');
  const resetRef = useRef(resetPage);
  resetRef.current = resetPage;
  useEffect(() => {
    // input === committed 时（首次挂载或外部回写）不启动定时器，否则翻页会被弹回第 1 页
    if (input === committed) return;
    const timer = setTimeout(() => { setCommitted(input); resetRef.current(); }, delay);
    return () => clearTimeout(timer);
  }, [input, committed, delay]);
  const clear = useCallback(() => { setInput(''); setCommitted(''); resetRef.current(); }, []);
  return { input, setInput, committed, clear };
}

export default useKeywordFilter;
