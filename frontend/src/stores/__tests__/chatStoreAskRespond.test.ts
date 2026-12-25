// ask_user 同流挂起的前端契约（与后端 pending_interactions 同源）。
//
// 锁四件事：
// 1. 作答走 `POST /chat/ask/{id}/respond`，**不再新开一轮**（不调 sendMessage、不渲染用户气泡）；
// 2. 送达后卡片锁定为 answered（回显作答），用户看得见"模型拿到的是哪句话"；
// 3. 服务端说"没人在等了"（404/409）→ **显式告知**后把作答退化为新一轮消息（旧通道），
//    不静默吞掉用户刚点下的答案；
// 4. 同一个 request_id 的 status 事件按位合并；done 到达时仍在等待的卡片标 expired
//    （否则留一张点不动的假卡）。
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { toast } from 'sonner'
import { useChatStore } from '../chatStore'
import type { ChatMessage } from '../chatStore'
import { applyStreamEvent, createStreamAccumulator, finalizeAssistantMessage } from '@/lib/chatStream'

vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn(), info: vi.fn() } }))
vi.mock('../../api/client', () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}))

import client from '../../api/client'
const mockClient = vi.mocked(client)

const ASK = { request_id: 'r1', question: '按哪个口径统计？', options: ['下单口径', '支付口径'] };

function seedAsk(over: Partial<NonNullable<ChatMessage['pendingAsk']>> = {}) {
  useChatStore.setState({
    currentConvId: 42,
    loading: true,
    stopping: false,
    messages: [
      { role: 'user', content: '最近的客诉主要是哪些问题' },
      { role: 'assistant', content: '', pendingAsk: { ...ASK, waitSeconds: 120, status: 'waiting', ...over } },
    ],
  });
}

const askOf = () => useChatStore.getState().messages[useChatStore.getState().messages.length - 1]?.pendingAsk;

describe('chatStore.respondToAsk — 同流挂起', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    seedAsk();
  });

  it('作答送回挂起中的那次工具调用，不新开一轮', async () => {
    mockClient.post.mockResolvedValue({ data: { status: 'delivered' } });
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ sendMessage: sendSpy as never });

    await useChatStore.getState().respondToAsk(ASK.request_id, '支付口径');

    expect(mockClient.post).toHaveBeenCalledWith('/chat/ask/r1/respond', {
      answer: '支付口径', action: 'answer', conversation_id: 42,
    });
    expect(sendSpy).not.toHaveBeenCalled();
    expect(askOf()?.status).toBe('answered');
    expect(askOf()?.answer).toBe('支付口径');
    expect(toast.info).not.toHaveBeenCalled();
  });

  it('本轮已结束时显式告知，并把作答退化为新一轮消息', async () => {
    mockClient.post.mockRejectedValue({ response: { status: 404, data: { detail: '提问不存在' } } });
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ sendMessage: sendSpy as never, loading: false });

    await useChatStore.getState().respondToAsk(ASK.request_id, '支付口径');

    expect(toast.info).toHaveBeenCalled();
    expect(sendSpy).toHaveBeenCalledWith('支付口径');
    expect(askOf()).toBeUndefined();
  });

  it('送达失败（非 404/409）时保留卡片可重提，不丢用户输入', async () => {
    mockClient.post.mockRejectedValue({ response: { status: 500, data: { detail: '服务异常' } } });
    const sendSpy = vi.fn();
    useChatStore.setState({ sendMessage: sendSpy as never });

    await useChatStore.getState().respondToAsk(ASK.request_id, '支付口径');

    expect(sendSpy).not.toHaveBeenCalled();
    expect(askOf()?.status).toBe('waiting');
    expect(toast.error).toHaveBeenCalledWith('服务异常', expect.anything());
  });

  it('多问题作答：整组一并提交（POST 契约不变），并记录逐项答案用于回显', async () => {
    const questions = [
      { question: '按哪个通道？', options: ['全部渠道', '仅官网'] },
      { question: '时间区间？', options: [] },
    ];
    seedAsk({ request_id: 'r-multi', question: '', options: [], questions });
    mockClient.post.mockResolvedValue({ data: { status: 'delivered' } });
    const composed = '1) 按哪个通道？\n答：仅官网\n2) 时间区间？\n答：近 7 天';

    await useChatStore.getState().respondToAsk('r-multi', composed, ['仅官网', '近 7 天']);

    expect(mockClient.post).toHaveBeenCalledWith('/chat/ask/r-multi/respond', {
      answer: composed, action: 'answer', conversation_id: 42,
    });
    expect(askOf()?.status).toBe('answered');
    expect(askOf()?.answer).toBe(composed);
    expect(askOf()?.questions).toEqual(questions);
    expect(askOf()?.answers).toEqual(['仅官网', '近 7 天']);
  });

  it('取消也告知服务端（否则本轮会挂到超时）', async () => {
    mockClient.post.mockResolvedValue({ data: { status: 'delivered' } });
    mockClient.put.mockResolvedValue({ data: {} });

    await useChatStore.getState().cancelAsk(ASK.request_id);

    expect(mockClient.post).toHaveBeenCalledWith('/chat/ask/r1/respond', {
      answer: '', action: 'cancel', conversation_id: 42,
    });
    expect(askOf()?.status).toBe('cancelled');
  });
});

describe('chatStream — ask_user 事件与定稿', () => {
  const base = (): ChatMessage => ({ role: 'assistant', content: '好的', pendingAsk: { ...ASK, status: 'waiting' } });

  it('同 request_id 的 status 事件按位合并（不重建卡片、不丢问题与候选）', () => {
    const acc = createStreamAccumulator();
    const patch = applyStreamEvent('ask_user',
      // 服务端形态：状态更新不带 question/options，chat_service 会把缺失字段填成 ""/[]
      { request_id: ASK.request_id, status: 'answered', question: '', options: [], wait_seconds: 120 },
      base(), acc);
    const merged = (patch.message as ChatMessage).pendingAsk;
    expect(merged?.question).toBe(ASK.question);
    expect(merged?.options).toEqual(ASK.options);
    expect(merged?.status).toBe('answered');
  });

  it('多问题的 status 更新不丢 questions 与本地已记的回显答案', () => {
    const acc = createStreamAccumulator();
    const questions = [
      { question: '按哪个通道？', options: ['全部渠道', '仅官网'] },
      { question: '时间区间？', options: [] },
    ];
    const existing: ChatMessage = {
      role: 'assistant', content: '好的',
      pendingAsk: {
        request_id: 'r-multi', question: '', options: [], questions,
        status: 'answered', answer: '1) 按哪个通道？\n答：仅官网', answers: ['仅官网', '近 7 天'],
      },
    };
    const patch = applyStreamEvent('ask_user',
      { request_id: 'r-multi', status: 'answered', question: '', options: [], questions: [], wait_seconds: 120 },
      existing, acc);
    const merged = (patch.message as ChatMessage).pendingAsk;
    expect(merged?.questions).toEqual(questions);
    expect(merged?.answer).toBe('1) 按哪个通道？\n答：仅官网');
    expect(merged?.answers).toEqual(['仅官网', '近 7 天']);
    expect(merged?.status).toBe('answered');
  });

  it('done 定稿时仍在等待的卡片标成 expired（不留点不动的假卡）', () => {
    const existing = base();
    const { message } = finalizeAssistantMessage({
      doneData: { reply: '好的' }, existing, acc: createStreamAccumulator(),
      question: '最近的客诉主要是哪些问题', elapsed: 1000,
    });
    expect(message.pendingAsk?.status).toBe('expired');
  });

  it('已作答的卡片不被 done 覆盖成 expired', () => {
    const existing = { ...base(), pendingAsk: { ...ASK, status: 'answered' as const, answer: '支付口径' } };
    const { message } = finalizeAssistantMessage({
      doneData: { reply: '好的' }, existing, acc: createStreamAccumulator(),
      question: '最近的客诉主要是哪些问题', elapsed: 1000,
    });
    expect(message.pendingAsk?.status).toBe('answered');
  });
});
