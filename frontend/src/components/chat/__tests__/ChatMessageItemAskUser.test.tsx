/**
 * ask_user 交互卡契约：**点选 ≠ 发送**，必须再点「确认发送」才上送。
 *
 * 用户拍板的原问题：过去点一下选项就立刻把答案作为新一轮消息发给模型，手滑点错没有任何
 * 反悔机会（而这条答案会被当成用户的新指令进入上下文，直接决定下一轮取数口径）。
 * 锁死四件事：
 * 1. 点选项只切换选中态（aria-pressed），**不得**调用 onAskRespond；
 * 2. 未选中/未输入时「确认发送」必须禁用；选中后点它才发送，且发的是选中项原文；
 * 3. 可改选（后点的覆盖先点的），也可再点一次取消；
 * 4. 取消只清卡，不得把答案发出去。
 */
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ChatMessageItem from '../ChatMessageItem';
import type { ChatMessage } from '../../../stores/chatStore';

const ASK = { request_id: 'req-1', question: '您要统计哪个时间范围？', options: ['近 7 天', '近 30 天', '本月'] };

function renderCard() {
  const onAskRespond = vi.fn();
  const onAskCancel = vi.fn();
  const msg: ChatMessage = { role: 'assistant', content: '', pendingAsk: ASK };
  render(
    <ChatMessageItem
      msg={msg}
      idx={0}
      isLast
      onAskRespond={onAskRespond}
      onAskCancel={onAskCancel}
    />,
  );
  return { onAskRespond, onAskCancel };
}

afterEach(cleanup);

const confirmBtn = () => screen.getByRole('button', { name: '确认发送' });

describe('ChatMessageItem — ask_user 交互卡（两段式确认）', () => {
  it('点选项只选中，不发送', () => {
    const { onAskRespond } = renderCard();
    fireEvent.click(screen.getByRole('button', { name: '近 7 天' }));
    expect(onAskRespond).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '近 7 天' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('button', { name: '近 30 天' })).toHaveAttribute('aria-pressed', 'false');
  });

  it('未选中时确认按钮禁用；选中后点确认才发送选中项', () => {
    const { onAskRespond } = renderCard();
    const confirm = confirmBtn();
    expect(confirm).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '本月' }));
    expect(confirmBtn()).toBeEnabled();
    fireEvent.click(confirmBtn());
    expect(onAskRespond).toHaveBeenCalledTimes(1);
    expect(onAskRespond).toHaveBeenCalledWith(ASK.request_id, '本月');
  });

  it('可改选（后点覆盖先点），也可再点一次取消选中', () => {
    const { onAskRespond } = renderCard();
    fireEvent.click(screen.getByRole('button', { name: '近 7 天' }));
    fireEvent.click(screen.getByRole('button', { name: '近 30 天' }));
    expect(screen.getByRole('button', { name: '近 7 天' })).toHaveAttribute('aria-pressed', 'false');
    fireEvent.click(screen.getByRole('button', { name: '近 30 天' }));
    expect(confirmBtn()).toBeDisabled();
    fireEvent.click(confirmBtn());
    expect(onAskRespond).not.toHaveBeenCalled();
  });

  it('手输答案按 Enter 即确认发送（显式动作）', () => {
    const { onAskRespond } = renderCard();
    const input = document.querySelector('input[data-ask-reply]') as HTMLInputElement;
    fireEvent.change(input, { target: { value: '  上季度  ' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(onAskRespond).toHaveBeenCalledWith(ASK.request_id, '上季度');
  });

  it('取消只清卡，不发送答案', () => {
    const { onAskRespond, onAskCancel } = renderCard();
    fireEvent.click(screen.getByRole('button', { name: '近 7 天' }));
    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    expect(onAskRespond).not.toHaveBeenCalled();
    expect(onAskCancel).toHaveBeenCalledWith(ASK.request_id);
  });
});
