// 任务表单「既定执行过程（固化内容）」的查看与修改契约。
//
// 这份过程是任务复跑的依据（按属主当初会话里实际跑通的那一次），所以可看可改；
// 但它同时是**唯一真值源裁决过**的形状，锁四件事：
// 1. 未固化的任务只说明现状，不给一个空表单让人以为能在任务页凭空造一份；
// 2. 技能从角色 AS-BOT 绑定的候选里选（显示可读名），过程点名但候选里没有的技能
//    分「已解绑 / 已绑定但无作业细则」两类显式标出，不静默消失；
// 3. 业务名填错的后果由使用者承担（用户拍板），但不合法输入（缺对象 / limit 非数字 /
//    extra 不是 JSON 对象）必须**报错不提交**，不得静默丢掉这一步；
// 4. PUT 是整体覆盖 task_config：保存必须保住表单没覆盖的键（site_code），
//    全清 = 取消固化（不写 process 键），内部标识（as_bot_key/datasource_id）不带回去。
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { render, screen, waitFor, cleanup, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { Dialog, DialogContent } from '@/components/ui/dialog';
import * as api from '@/api/scheduledTask';
import ScheduledTaskForm, {
  splitList, stepToDraft, draftToStep, type StepDraft,
} from '@/pages/admin/ScheduledTaskForm';
import { toast } from '@/lib/toast';

vi.mock('@/api/scheduledTask', () => ({
  listNotificationChannels: vi.fn(), createScheduledTask: vi.fn(),
  updateScheduledTask: vi.fn(), regenerateWebhookToken: vi.fn(),
  listSkillOptions: vi.fn(),
  listTaskAsBotOptions: vi.fn(),
}));
vi.mock('@/stores/workspaceStore', () => ({ useWorkspaceStore: () => ({ currentWorkspaceId: 3 }) }));
vi.mock('@/hooks/useVisLibrary', () => ({ useVisLibrary: () => ({ items: [] }) }));
vi.mock('@/components/CronInput', () => ({ default: () => null }));
vi.mock('@/lib/toast', () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() },
}));

const PROCESS = {
  version: 1,
  // data-analysis 有正文（在候选里）；ghost 绑了但没正文；retired 已解绑
  skills: ['data-analysis', 'ghost', 'retired'],
  steps: [
    { tool: 'run_semantic_query', intent: { object: '订单', metrics: ['订单数'], time_window: '30d' } },
  ],
  sql_steps: 0, incomplete: false, steps_omitted: 0,
};

const SKILL_OPTIONS = {
  items: [{ name: 'data-analysis', display_name: '数据分析', description: '查数口径' }],
  bound: ['data-analysis', 'ghost'],
  reason: '',
};

const taskWith = (extra: Record<string, unknown>) => ({
  id: 12, name: '日报', workspace_id: 3, owner_id: 7, task_type: 'agent',
  task_config: { questions: [{ title: '数量', question: '统计订单' }], ...extra },
  cron_expression: '0 9 * * *', trigger_type: 'cron', is_active: true,
  timeout_seconds: 300, max_retries: 0, notify_on_success: true, notify_on_failure: true,
} as unknown as api.ScheduledTask);

const openForm = (task: api.ScheduledTask | null = null) => render(
  <Dialog open><DialogContent><ScheduledTaskForm task={task} onClose={() => {}} /></DialogContent></Dialog>,
);

const BASE_DRAFT: StepDraft = {
  tool: 'run_semantic_query', object: '订单', metrics: '', dimensions: '',
  time_window: '', time_grain: '', limit: '', site: '', extra: '',
};

beforeEach(() => {
  vi.mocked(api.listNotificationChannels).mockResolvedValue([]);
  vi.mocked(api.listSkillOptions).mockResolvedValue(SKILL_OPTIONS);
  // 执行智能体候选（表单挂载即拉）：本文件只测固化过程区块，给一个空清单即可
  vi.mocked(api.listTaskAsBotOptions).mockResolvedValue({ items: [], default_as_bot_key: '', reason: '' });
  vi.mocked(api.updateScheduledTask).mockResolvedValue({ id: 12 } as never);
  Element.prototype.hasPointerCapture = () => false;
  Element.prototype.setPointerCapture = () => {};
  Element.prototype.releasePointerCapture = () => {};
});
afterEach(() => { cleanup(); vi.resetAllMocks(); });

describe('过程草稿 ↔ 步骤互转', () => {
  it('业务名清单按顿号/逗号/分号拆开，只去空白不猜语义', () => {
    expect(splitList('订单数、金额, 客单价；数量')).toEqual(['订单数', '金额', '客单价', '数量']);
    expect(splitList('   ')).toEqual([]);
  });

  it('往返不丢字段：常用字段进表单，其余（filters/having…）进 extra JSON', () => {
    const step = {
      tool: 'run_semantic_query',
      intent: {
        object: '订单', metrics: ['订单数', '金额'], dimensions: ['站点'],
        time_window: '30d', limit: 10,
        filters: [{ field: '国家', op: '=', value: '中国' }],
      },
    };
    const draft = stepToDraft(step);
    expect(draft.metrics).toBe('订单数、金额');
    expect(draft.limit).toBe('10');
    expect(JSON.parse(draft.extra)).toEqual({ filters: [{ field: '国家', op: '=', value: '中国' }] });
    expect(draftToStep(draft)).toEqual({ step });
  });

  it('不合法就回原因，不静默丢字段', () => {
    expect(draftToStep({ ...BASE_DRAFT, object: '  ' }))
      .toEqual({ error: expect.stringContaining('业务对象') });
    expect(draftToStep({ ...BASE_DRAFT, limit: 'abc' }))
      .toEqual({ error: expect.stringContaining('limit') });
    expect(draftToStep({ ...BASE_DRAFT, extra: '{' }))
      .toEqual({ error: expect.stringContaining('JSON') });
    expect(draftToStep({ ...BASE_DRAFT, extra: '[1]' }))
      .toEqual({ error: expect.stringContaining('JSON 对象') });
  });

  it('extra 里的常用字段以表单为准（不两处各改一半）', () => {
    const result = draftToStep({
      ...BASE_DRAFT, object: '订单',
      extra: JSON.stringify({ object: '客户', having: { 订单数: '>10' } }),
    });
    expect(result).toEqual({
      step: { tool: 'run_semantic_query', intent: { object: '订单', having: { 订单数: '>10' } } },
    });
  });
});

describe('任务表单：查看与修改固化过程', () => {
  it('新建任务不出现过程区块：过程由会话事实派生，不在任务页凭空造一份', () => {
    openForm(null);
    expect(screen.queryByTestId('process-section')).not.toBeInTheDocument();
  });

  it('未固化的任务只说明现状，不给一个空表单', async () => {
    openForm(taskWith({ site_code: 'cn' }));
    expect(await screen.findByTestId('process-none')).toBeInTheDocument();
    expect(screen.queryByTestId('process-step-0')).not.toBeInTheDocument();
    expect(screen.queryByTestId('process-clear')).not.toBeInTheDocument();
  });

  it('已固化：技能显示可读名；候选里没有的技能分两类标出，不静默消失', async () => {
    openForm(taskWith({ process: PROCESS }));
    const label = (await screen.findByText('数据分析')).closest('label')!;
    expect(label.textContent).toContain('data-analysis');
    expect(label.textContent).toContain('查数口径');
    expect(within(screen.getByTestId('process-skill-extra-ghost'))
      .getByText('已绑定但无作业细则')).toBeInTheDocument();
    expect(within(screen.getByTestId('process-skill-extra-retired'))
      .getByText('已解绑')).toBeInTheDocument();

    const step = screen.getByTestId('process-step-0');
    expect(within(step).getByDisplayValue('订单')).toBeInTheDocument();
    expect(within(step).getByDisplayValue('订单数')).toBeInTheDocument();
    expect(within(step).getByDisplayValue('30d')).toBeInTheDocument();
  });

  it('保存保住表单没覆盖的键（site_code），并写回改过的过程', async () => {
    openForm(taskWith({ site_code: 'cn', process: PROCESS }));
    const step = await screen.findByTestId('process-step-0');
    const metrics = within(step).getByDisplayValue('订单数');
    await userEvent.clear(metrics);
    await userEvent.type(metrics, '订单数、金额');
    await userEvent.click(screen.getByRole('button', { name: '更新' }));

    await waitFor(() => expect(api.updateScheduledTask).toHaveBeenCalled());
    const [, payload] = vi.mocked(api.updateScheduledTask).mock.calls[0];
    const cfg = payload.task_config!;
    expect(cfg.site_code).toBe('cn');
    expect(cfg.process!.version).toBe(1);
    expect(cfg.process!.skills).toEqual(PROCESS.skills);
    expect(cfg.process!.steps[0].intent).toEqual({
      object: '订单', metrics: ['订单数', '金额'], time_window: '30d',
    });
  });

  it('取消固化：清空后保存不写 process 键（回到通用口径），其余键仍在', async () => {
    openForm(taskWith({ site_code: 'cn', process: PROCESS }));
    await userEvent.click(await screen.findByTestId('process-clear'));
    await userEvent.click(screen.getByRole('button', { name: '更新' }));

    await waitFor(() => expect(api.updateScheduledTask).toHaveBeenCalled());
    const [, payload] = vi.mocked(api.updateScheduledTask).mock.calls[0];
    expect(payload.task_config).not.toHaveProperty('process');
    expect(payload.task_config!.site_code).toBe('cn');
  });

  it('步骤不合法时不提交，并把原因说给人（不静默丢掉这一步）', async () => {
    openForm(taskWith({ process: PROCESS }));
    const step = await screen.findByTestId('process-step-0');
    await userEvent.clear(within(step).getByDisplayValue('订单'));
    await userEvent.click(screen.getByRole('button', { name: '更新' }));

    await waitFor(() => expect(vi.mocked(toast.error)).toHaveBeenCalled());
    expect(String(vi.mocked(toast.error).mock.calls[0][0])).toContain('第 1 步不可用');
    expect(api.updateScheduledTask).not.toHaveBeenCalled();
  });

  it('候选为空时把服务端给的原因写出来，不显示一个空选择框', async () => {
    vi.mocked(api.listSkillOptions).mockResolvedValue({
      items: [], bound: [], reason: '当前角色的 AS-BOT 没有绑定带作业细则的技能',
    });
    openForm(taskWith({ process: { ...PROCESS, skills: [] } }));
    expect(await screen.findByTestId('skill-reason')).toHaveTextContent('没有绑定带作业细则的技能');
  });

  it('候选加载失败也写明原因（不静默当作“没有技能”）', async () => {
    vi.mocked(api.listSkillOptions).mockRejectedValue(new Error('boom'));
    openForm(taskWith({ process: { ...PROCESS, skills: [] } }));
    expect(await screen.findByTestId('skill-reason')).toHaveTextContent('技能候选加载失败');
  });
});
