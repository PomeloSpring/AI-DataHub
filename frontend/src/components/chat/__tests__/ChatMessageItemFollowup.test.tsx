/**
 * 「建议追问」chip 的渲染契约（Chat 与侧边 AS-BOT 共用同一份 ChatMessageItem）。
 *
 * 锁三件事：
 * 1. 正文里的 `[{label,question}]` 块**不得**再画给用户（裸 JSON 是内部结构）；
 * 2. 传了 `onFillInput` 才渲染成按钮，点击把**完整问题**填进输入框（不直接发问）；
 * 3. 没传回调时只列成不可点文本 —— 不给一个点了没反应的空承诺。
 */
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ChatMessageItem from '../ChatMessageItem';
import type { ChatMessage } from '../../../stores/chatStore';

const BLOCK = JSON.stringify([
  { label: '当前停留该版本的设备数', question: '设备台账中软件当前版本为1.0.46.1的设备有多少台' },
  { label: '该版本的案例使用量', question: '近90天用ScanPro 1.0.46.1产生的案例数' },
]);

function renderMsg(msg: Partial<ChatMessage>, onFillInput?: (q: string) => void) {
  render(
    <ChatMessageItem
      msg={{ role: 'assistant', content: '', ...msg } as ChatMessage}
      idx={0}
      isLast
      onFillInput={onFillInput}
    />,
  );
}

afterEach(cleanup);

describe('ChatMessageItem — 建议追问 chips', () => {
  it('裸 JSON 块不再出现在正文里，改为可点的建议', () => {
    const onFillInput = vi.fn();
    renderMsg({ content: `需要说明的三点：略。\n${BLOCK}` }, onFillInput);
    expect(screen.queryByText(/"label"/)).toBeNull();
    expect(screen.getByText('可以继续追问：')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '当前停留该版本的设备数' }));
    // 填的是完整问题，不是短标签
    expect(onFillInput).toHaveBeenCalledWith('设备台账中软件当前版本为1.0.46.1的设备有多少台');
  });

  it('围栏代码块形态同样收成 chips，正文不再出现裸 JSON', () => {
    const onFillInput = vi.fn();
    renderMsg({ content: '```json\n' + BLOCK + '\n```' }, onFillInput);
    expect(screen.queryByText(/"question"/)).toBeNull();
    expect(screen.getByRole('button', { name: '该版本的案例使用量' })).toBeInTheDocument();
  });

  it('没传 onFillInput 时只列文本，不给点了没反应的按钮', () => {
    renderMsg({ content: BLOCK });
    expect(screen.getByText('当前停留该版本的设备数')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '当前停留该版本的设备数' })).toBeNull();
  });

  it('普通正文（含 JSON 代码块但不是建议形状）一律不动', () => {
    const text = '示例：\n```json\n{"a": 1}\n```';
    renderMsg({ content: text });
    expect(screen.queryByText('可以继续追问：')).toBeNull();
    expect(screen.getByText(/"a": 1/)).toBeInTheDocument();
  });
});
