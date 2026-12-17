/**
 * ask_user 交互卡契约（同流挂起）：**点选 ≠ 发送** + **状态机可见**。
 *
 * 用户拍板的原问题：过去点一下选项就立刻把答案发出去，手滑点错没有任何
 * 反悔机会。现在作答走 `/chat/ask/{id}/respond` 直接接回本轮推理（不新开一轮），
 * 所以卡片还必须把“本轮在等你 / 已送回 / 本轮不再等”三种状态显式说出来。
 * 锁六件事：
 * 1. 点选项只切换选中态（aria-pressed），**不得**调用 onAskRespond；
 * 2. 未选中/未输入时「确认发送」必须禁用；选中后点它才发送，且发的是选中项原文；
 * 3. 可改选（后点的覆盖先点的），也可再点一次取消；
 * 4. 取消只清卡，不得把答案发出去；
 * 5. answered/cancelled 后卡片**默认收成一行**（过程物不该继续占对话流），但留展开入口
 *    可回看原问题与候选，展开态仍锁定（不可重提）；
 * 6. expired 显式说明“再点会作为新消息发出”，但**仍保留可提交**（不让答案无处可去）。
 */
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ChatMessageItem from '../ChatMessageItem';
import type { ChatMessage } from '../../../stores/chatStore';

const ASK = { request_id: 'req-1', question: '您要统计哪个时间范围？', options: ['近 7 天', '近 30 天', '本月'] };

function renderCard(askOver: Partial<NonNullable<ChatMessage['pendingAsk']>> = {}) {
  const onAskRespond = vi.fn();
  const onAskCancel = vi.fn();
  const msg: ChatMessage = { role: 'assistant', content: '', pendingAsk: { ...ASK, ...askOver } };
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

  it('waiting 时显式告知“本轮在等作答”（不让用户以为要另发一个问题）', () => {
    renderCard({ status: 'waiting', waitSeconds: 120 });
    expect(screen.getByRole('status').textContent).toContain('本轮正在等你作答');
    expect(screen.getByRole('status').textContent).toContain('120');
  });

  it('answered 后默认收成一行：不再显示问题与候选，只留「已作答：<原文>」', () => {
    const { onAskRespond } = renderCard({ status: 'answered', answer: '近 30 天' });
    const chip = screen.getByRole('button', { expanded: false });
    expect(chip.textContent).toContain('已作答');
    expect(chip.textContent).toContain('近 30 天');
    expect(screen.queryByText(ASK.question)).toBeNull();
    expect(screen.queryByRole('button', { name: '近 7 天' })).toBeNull();
    expect(onAskRespond).not.toHaveBeenCalled();
  });

  it('点折叠条可回看原问题与候选；展开态仍锁定，再点「收起」复位', () => {
    const { onAskRespond } = renderCard({ status: 'answered', answer: '近 30 天' });
    fireEvent.click(screen.getByRole('button', { expanded: false }));
    expect(screen.getByText(ASK.question)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '近 30 天' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.queryByRole('button', { name: '确认发送' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '近 7 天' }));
    expect(onAskRespond).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '收起' }));
    expect(screen.queryByText(ASK.question)).toBeNull();
  });

  it('cancelled 同样收成一行并说出“已取消本次提问”', () => {
    renderCard({ status: 'cancelled' });
    expect(screen.getByRole('button', { expanded: false }).textContent).toContain('已取消本次提问');
    expect(screen.queryByText(ASK.question)).toBeNull();
  });

  it('expired 仍保留可提交，并把“会作为新消息发出”说出来', () => {
    const { onAskRespond } = renderCard({ status: 'expired' });
    expect(screen.getByRole('status').textContent).toContain('本轮已不再等待');
    fireEvent.click(screen.getByRole('button', { name: '近 7 天' }));
    fireEvent.click(confirmBtn());
    expect(onAskRespond).toHaveBeenCalledWith(ASK.request_id, '近 7 天');
  });

  it('submitting 期间不可重复提交（防双发）', () => {
    const { onAskRespond } = renderCard({ status: 'submitting' });
    expect(screen.queryByRole('button', { name: '确认发送' })).toBeNull();
    expect(screen.getByRole('status').textContent).toContain('正在把作答送回本轮');
    expect(onAskRespond).not.toHaveBeenCalled();
  });
});
