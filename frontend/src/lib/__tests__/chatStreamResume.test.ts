// 撞时长上限后点「继续」= **续写同一张执行过程卡**（不是另起一轮对话）。
//
// 用户实测缺陷：点继续会发出一条新的用户气泡「继续，不要重复已完成的查询」，
// 并新开一个「执行过程」回合，而旧的错误卡还挂着、上面的「取消」还能点。
// 这里锁三件事：
// 1. 续跑指令走 `system_event`（不是用户输入），请求体不带 question 文本；
// 2. 不新建任何行：新回合的工具调用/耗时**累加进原来那条 assistant 消息**；
// 3. 定稿合并口径（done 只带本回合清单）：工具清单接续编号、两轮耗时求和、
//    新回合没给出的 sql/result 不被抹掉，并留下 resumedTurns 事实。
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { toast } from 'sonner'
import { useChatStore } from '../../stores/chatStore'
import type { ChatMessage } from '../../stores/chatStore'
import {
  applyStreamEvent, createStreamAccumulator, finalizeAssistantMessage,
} from '@/lib/chatStream'

vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn(), info: vi.fn() } }))
vi.mock('../../api/client', () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}))

const timedOut = (): ChatMessage => ({
  role: 'assistant',
  content: '已输出的半截结论',
  question: '国际站接口成功率最近下滑，问题集中在哪些服务和时段',
  thinking: '先按站点分组看趋势',
  sql: 'SELECT 1',
  result: { columns: ['a'], row_count: 1, rows: [['x']] },
  tool_calls: [
    { step: 1, tool_call_id: 't1', tool: 'mcp__datahub_query__run_semantic_query' },
    { step: 2, tool_call_id: 't2', tool: 'mcp__datahub_query__execute_sql' },
  ] as never,
  executionStats: { tool_call_count: 2, elapsed_ms: 300000, timed_out: true, queries: 2 } as never,
  elapsed_ms: 300000,
  error: '已达单次任务时长上限（300s），本轮已停止',
  errorKind: 'timeout',
});

function seed(msgs: ChatMessage[]) {
  useChatStore.setState({
    currentConvId: 42, loading: false, stopping: false, pipelineMode: null as never,
    messages: msgs, abortController: null,
  });
}

describe('finalizeAssistantMessage — 续跑合并', () => {
  it('done 只带本回合清单时，两轮工具接续编号且耗时求和', () => {
    const prev = timedOut();
    const acc = createStreamAccumulator({ text: prev.content, thinking: prev.thinking });
    acc.streamingText += '\n补完的部分';
    const { message } = finalizeAssistantMessage({
      doneData: {
        reply: '最终答案：集中在 sg 站的 /api/x',
        tool_calls: [{ step: 1, tool_call_id: 't3', tool: 'mcp__datahub_render/render_chart' }],
        stats: { elapsed_ms: 5000, tool_call_count: 1, num_turns: 3, queries: 1 },
      },
      existing: { ...prev, tool_calls: [...(prev.tool_calls || []),
        { step: 3, tool_call_id: 't3', tool: 'mcp__datahub_render/render_chart' } ] } as never,
      acc, question: '', elapsed: 5000, resumeFrom: prev,
    });

    expect(message.tool_calls?.map(tc => tc.step)).toEqual([1, 2, 3]);
    expect(message.tool_calls?.map(tc => tc.tool_call_id)).toEqual(['t1', 't2', 't3']);
    expect(message.executionStats?.tool_call_count).toBe(3);
    expect(message.executionStats?.elapsed_ms).toBe(305000);
    expect(message.elapsed_ms).toBe(305000);
    expect(message.resumedTurns).toBe(1);
    // 原提问保留：否则卡片上的「本轮问题」与重发入口都指向空
    expect(message.question).toBe(prev.question);
    // 新回合没给出 sql/result，不能被 undefined 抹掉（续跑不是重来）
    expect(message.sql).toBe('SELECT 1');
    expect(message.result?.row_count).toBe(1);
    expect(message.error).toBeFalsy();
  });

  it('续跑回合再次超时：错误与分类按新回合事实重写，resumedTurns 累加', () => {
    const prev = { ...timedOut(), resumedTurns: 1 } as ChatMessage;
    const acc = createStreamAccumulator({ text: prev.content });
    const { message, doneError } = finalizeAssistantMessage({
      doneData: { error: '已达单次任务时长上限（300s），本轮已停止', error_kind: 'timeout', stats: { elapsed_ms: 300000 } },
      existing: prev, acc, question: '', elapsed: 300000, resumeFrom: prev,
    });
    expect(doneError).toContain('时长上限');
    expect(message.errorKind).toBe('timeout');
    expect(message.resumedTurns).toBe(2);
    // 失败回合保留已输出正文（含上一轮那半截）
    expect(message.content).toContain('已输出的半截结论');
  });
});

describe('chatStore.continueLastTurn — 续写同一张卡', () => {
  // zustand store 是模块级单例：上一例用 spy 盖掉 sendMessage 会泄漏到下一例，
  // 必须每例开头换回真实现（否则“测了个 spy”的假绿）。
  const realSendMessage = useChatStore.getState().sendMessage;
  beforeEach(() => {
    vi.clearAllMocks();
    useChatStore.setState({ sendMessage: realSendMessage });
  });

  it('指令走 system_event，不再作为用户消息发送', async () => {
    seed([{ role: 'user', content: '国际站接口成功率最近下滑' }, timedOut()]);
    const sendSpy = vi.fn().mockResolvedValue(undefined);
    useChatStore.setState({ sendMessage: sendSpy as never });

    await useChatStore.getState().continueLastTurn();

    expect(sendSpy).toHaveBeenCalledTimes(1);
    const call = sendSpy.mock.calls[0] as unknown as [string, unknown, unknown, Record<string, unknown>];
    expect(call[0]).toBe('');
    expect(call[3].resumeAssistant).toBe(true);
    // 指令走系统事件（不依赖具体译文，只定“它是系统事件不是用户提问”）
    expect(String(call[3].systemEvent || '')).toBeTruthy();
  });

  it('要续跑的那一轮已不在（会话被改动）时显式报错，不静默另起一轮', async () => {
    seed([{ role: 'user', content: '随便一句' }]);   // 最后一条不是 assistant
    const fetchSpy = vi.fn();
    vi.stubGlobal('fetch', fetchSpy);

    await useChatStore.getState().sendMessage('', undefined, undefined, {
      systemEvent: '系统事件：续跑', resumeAssistant: true,
    });

    expect(fetchSpy).not.toHaveBeenCalled();
    expect(toast.error).toHaveBeenCalled();
    // 没往会话里插任何行（不静默退化成“另起一轮”）
    expect(useChatStore.getState().messages).toHaveLength(1);
    expect(useChatStore.getState().loading).toBe(false);
    vi.unstubAllGlobals();
  });

  it('续跑不新建用户气泡/新卡片，错误卡立刻收起，两轮产出落在同一条消息上', async () => {
    seed([{ role: 'user', content: '国际站接口成功率最近下滑' }, timedOut()]);
    const sse = 'event: done\ndata: ' + JSON.stringify({
      reply: '补完后的最终答案',
      tool_calls: [{ step: 1, tool_call_id: 't3', tool: 'mcp__datahub_query__execute_sql' }],
      stats: { elapsed_ms: 4000, tool_call_count: 1 },
    }) + '\n\n';
    const reader = {
      read: vi.fn()
        .mockResolvedValueOnce({ done: false, value: new TextEncoder().encode(sse) })
        .mockResolvedValueOnce({ done: true, value: undefined }),
    };
    const fetchSpy = vi.fn().mockResolvedValue({ ok: true, status: 200, body: { getReader: () => reader } });
    vi.stubGlobal('fetch', fetchSpy);

    await useChatStore.getState().sendMessage('', undefined, undefined, {
      systemEvent: '系统事件：上一回合因达到单次任务时长上限被中止。', resumeAssistant: true,
    });
    vi.unstubAllGlobals();

    const msgs = useChatStore.getState().messages;
    // 行数不变：没有新用户气泡，也没有第二条执行过程卡
    expect(msgs.map(m => m.role)).toEqual(['user', 'assistant']);
    const card = msgs[1];
    expect(card.error).toBeFalsy();
    expect(card.resumedTurns).toBe(1);
    expect(card.tool_calls?.map(tc => tc.tool_call_id)).toEqual(['t1', 't2', 't3']);
    expect(card.content).toBe('补完后的最终答案');
    // 请求体：question 为空 + system_event 承载指令
    const body = JSON.parse((fetchSpy.mock.calls[0] as any)[1].body);
    expect(body.question).toBe('');
    expect(String(body.system_event || '')).toBeTruthy();
  });
});

describe('createStreamAccumulator — 续跑播种', () => {
  it('带 seed 时新 token 接在已输出正文之后，而不是盖掉它', () => {
    const acc = createStreamAccumulator({ text: '前半段', thinking: '原思考' });
    const last: ChatMessage = { role: 'assistant', content: '前半段', thinking: '原思考' };
    applyStreamEvent('token', { text: '后半段' }, last, acc);
    expect(acc.streamingText).toBe('前半段后半段');
    expect(last.content).toBe('前半段');   // 纯函数：只写 acc，不改入参
  });

  it('不传 seed 时与旧行为一致（普通回合从空串起步）', () => {
    expect(createStreamAccumulator().streamingText).toBe('');
  });
});

describe('finalizeAssistantMessage — 场景使用事实透传', () => {
  const finalize = (doneData: Record<string, unknown>) => finalizeAssistantMessage({
    doneData: { reply: '结论', ...doneData },
    existing: undefined, acc: createStreamAccumulator(), question: '客诉集中在哪', elapsed: 1000,
  }).message;

  it('done 带场景事实时原样落进消息（侧栏据此出卡片）', () => {
    const message = finalize({
      scenes_used: [{ id: '4248', title: '客户投诉定位与闭环质量分析', pinned: true }],
      scenes_rejected: [{ id: '77', title: '订单履约分析', reason: '当前角色无该主体权限' }],
    });
    expect(message.scenes_used).toEqual([{ id: '4248', title: '客户投诉定位与闭环质量分析', pinned: true }]);
    expect(message.scenes_rejected).toEqual([{ id: '77', title: '订单履约分析', reason: '当前角色无该主体权限' }]);
  });

  it('done 整片缺键时保持缺失：旧服务端 = 没记账，不是「本轮没选场景」', () => {
    const message = finalize({});
    expect(message.scenes_used).toBeUndefined();
    expect(message.scenes_rejected).toBeUndefined();
  });

  it('裸 id 数组也归一成对象（不归一会在渲染层抛 TypeError）', () => {
    expect(finalize({ scenes_used: ['123'] }).scenes_used)
      .toEqual([{ id: '123', title: '', pinned: false }]);
  });
});
