import { useState, useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import { Switch } from '@/components/ui/switch';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { DialogHeader, DialogTitle, DialogDescription } from '@/components/ui/dialog';
import { toast } from '@/lib/toast';
import { Plus, Trash2, Copy, RefreshCw, Webhook, ArrowUp, ArrowDown } from 'lucide-react';
import CronInput from '@/components/CronInput';
import { Badge } from '@/components/ui/badge';
import {
  createScheduledTask,
  updateScheduledTask,
  regenerateWebhookToken,
  listNotificationChannels,
  listSkillOptions,
  listTaskAsBotOptions,
  type TaskAsBotOption,
  type ScheduledTask,
  type ScheduledTaskCreateRequest,
  type TaskQuestion,
  type NotificationChannel,
  type ProcessStep,
  type ProcessIntent,
  type SkillOption,
  type AnalysisProcess,
} from '@/api/scheduledTask';
import { useVisLibrary } from '@/hooks/useVisLibrary';

import { useWorkspaceStore } from '@/stores/workspaceStore';

interface Props {
  task: ScheduledTask | null;
  onClose: (refresh?: boolean) => void;
}

// ── 既定执行过程（固化内容）的表单草稿 ────────────────────────────────
// 形状的唯一真值源在服务端 core.analysis_process；这里只负责「可读可改」，
// 不重复实现字段白名单 —— 禁固化字段（SQL / 内部标识）由服务端 sanitize 显式拒，
// 两套清单必然漂移（漂移方向就是"固化进去一个物理列名"）。
const COMMON_INTENT_KEYS = ['object', 'metrics', 'dimensions', 'time_window', 'time_grain', 'limit', 'site'] as const;
const MAX_STEPS = 12;
const MAX_SKILLS = 8;

// 服务端 scheduled_task_service.TASK_CONFIG_INTERNAL_KEYS 的镜像：这些键落库后没人读，
// 表单保存时不带回去（服务端也会剥，这里只是不在 UI 往返里再暴露一次）。
const INTERNAL_TASK_CONFIG_KEYS = [
  'as_bot_key', 'waker_key', 'datasource_id', 'datasource_ids',
  'agent_name', 'agent_names', 'mcp_server_id', 'mcp_server_ids',
];

export interface StepDraft {
  tool: string;
  object: string;
  metrics: string;
  dimensions: string;
  time_window: string;
  time_grain: string;
  limit: string;
  site: string;
  /** 其余意图字段（filters/having/order/params…）的 JSON 对象文本；空 = 无 */
  extra: string;
}

const asText = (value: unknown): string => (value === undefined || value === null ? '' : String(value));

/** 逗号/顿号/分号分隔的业务名清单 → 数组（只去空白，不猜语义） */
export function splitList(text: string): string[] {
  return text.split(/[,，、;；]/).map(s => s.trim()).filter(Boolean);
}

export function stepToDraft(step: ProcessStep): StepDraft {
  const intent = (step?.intent || {}) as Record<string, unknown>;
  const extra: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(intent)) {
    if (!(COMMON_INTENT_KEYS as readonly string[]).includes(key)) extra[key] = value;
  }
  return {
    tool: step?.tool || 'run_semantic_query',
    object: asText(intent.object),
    metrics: Array.isArray(intent.metrics) ? intent.metrics.map(asText).join('、') : asText(intent.metrics),
    dimensions: Array.isArray(intent.dimensions) ? intent.dimensions.map(asText).join('、') : asText(intent.dimensions),
    time_window: asText(intent.time_window),
    time_grain: asText(intent.time_grain),
    limit: asText(intent.limit),
    site: asText(intent.site),
    extra: Object.keys(extra).length ? JSON.stringify(extra, null, 2) : '',
  };
}

/** 草稿 → 步骤；不合法就回原因（不静默丢字段） */
export function draftToStep(draft: StepDraft): { step: ProcessStep } | { error: string } {
  const intent: Record<string, unknown> = {};
  if (draft.object.trim()) intent.object = draft.object.trim();
  const metrics = splitList(draft.metrics);
  if (metrics.length) intent.metrics = metrics;
  const dimensions = splitList(draft.dimensions);
  if (dimensions.length) intent.dimensions = dimensions;
  if (draft.time_window.trim()) intent.time_window = draft.time_window.trim();
  if (draft.time_grain.trim()) intent.time_grain = draft.time_grain.trim();
  if (draft.limit.trim()) {
    const limit = Number(draft.limit);
    if (!Number.isFinite(limit) || limit <= 0) return { error: 'limit 必须是正整数' };
    intent.limit = Math.floor(limit);
  }
  if (draft.site.trim()) intent.site = draft.site.trim();
  if (draft.extra.trim()) {
    let parsed: unknown;
    try {
      parsed = JSON.parse(draft.extra);
    } catch {
      return { error: '其它字段不是合法 JSON' };
    }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { error: '其它字段必须是 JSON 对象' };
    }
    for (const [key, value] of Object.entries(parsed as Record<string, unknown>)) {
      // 常用字段以表单为准，避免两处各改一半
      if ((COMMON_INTENT_KEYS as readonly string[]).includes(key)) continue;
      intent[key] = value;
    }
  }
  if (!intent.object) return { error: '每一步都要填业务对象名（如「订单」）' };
  return { step: { tool: draft.tool || 'run_semantic_query', intent: intent as ProcessIntent } };
}

export default function ScheduledTaskForm({ task, onClose }: Props) {
  const { t } = useTranslation(['workspace', 'common']);
  const { currentWorkspaceId } = useWorkspaceStore();
  const isEdit = !!task;
  const workspaceId = task?.workspace_id ?? currentWorkspaceId;

  // ── Form state ────────────────────────────────────────────────
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');

  // Questions
  const [questions, setQuestions] = useState<TaskQuestion[]>([{ title: '', question: '' }]);
  const [context, setContext] = useState('');

  // Schedule
  const [cronExpression, setCronExpression] = useState('0 9 * * *');
  const [triggerType, setTriggerType] = useState<'cron' | 'webhook' | 'both'>('cron');
  const [webhookSecret, setWebhookSecret] = useState('');
  const [webhookToken, setWebhookToken] = useState<string | null>(null);

  // Notification
  const [channelId, setChannelId] = useState<number | null>(null);
  const [notifyOnSuccess, setNotifyOnSuccess] = useState(true);
  const [notifyOnFailure, setNotifyOnFailure] = useState(true);
  const [reportTemplateKey, setReportTemplateKey] = useState('');
  // 执行智能体（'' = 沿用属主角色默认）。可选，不可扩权：候选已由服务端按角色可达性
  // 过滤并排除 Studio 表面，保存/执行还会各复核一次（越权 422 / 执行显式失败）。
  const [asBotKey, setAsBotKey] = useState('');
  const [asBotOptions, setAsBotOptions] = useState<TaskAsBotOption[]>([]);
  const [asBotReason, setAsBotReason] = useState('');

  // Advanced
  const [timeoutSeconds, setTimeoutSeconds] = useState(300);
  const [maxRetries, setMaxRetries] = useState(0);
  const [isActive, setIsActive] = useState(true);
  const [saving, setSaving] = useState(false);

  // 既定执行过程（固化内容）：只有已固化的任务才可看可改，手工新建的任务不固化
  const [hadProcess, setHadProcess] = useState(false);
  const [processSkills, setProcessSkills] = useState<string[]>([]);
  const [stepDrafts, setStepDrafts] = useState<StepDraft[]>([]);
  const [processMeta, setProcessMeta] = useState({ sql_steps: 0, incomplete: false, steps_omitted: 0 });
  const [skillOptions, setSkillOptions] = useState<SkillOption[]>([]);
  const [boundSkills, setBoundSkills] = useState<string[]>([]);
  const [skillReason, setSkillReason] = useState('');

  // ── Dropdown data ─────────────────────────────────────────────
  const [channels, setChannels] = useState<NotificationChannel[]>([]);
  const { items: visItems } = useVisLibrary(true);
  const reportTemplates = visItems.filter(i => i.category === 'report_template');

  useEffect(() => {
    // Load channels without workspace filter to ensure saved channels are always visible
    listNotificationChannels().then(setChannels).catch(() => {});
  }, [currentWorkspaceId]);

  // ── Populate form when editing ────────────────────────────────
  useEffect(() => {
    if (!task) return;
    setName(task.name);
    setDescription(task.description || '');

    const cfg = task.task_config || {};
    setQuestions(cfg.questions || []);
    setContext(cfg.context || '');
    // 固化过程原样回显（不改写、不补全）：过程是「属主当初看到的那一次」的复跑依据
    const proc = cfg.process;
    setHadProcess(!!proc);
    setProcessSkills(proc?.skills ?? []);
    setStepDrafts((proc?.steps ?? []).map(stepToDraft));
    setProcessMeta({
      sql_steps: proc?.sql_steps ?? 0,
      incomplete: !!proc?.incomplete,
      steps_omitted: proc?.steps_omitted ?? 0,
    });
    setCronExpression(task.cron_expression || '');
    const tt = task.trigger_type;
    setTriggerType(tt === 'webhook' || tt === 'both' ? tt : 'cron');
    setWebhookSecret(task.webhook_secret || '');
    setWebhookToken(task.webhook_token || null);
    setChannelId(task.channel_id);
    setNotifyOnSuccess(task.notify_on_success);
    setNotifyOnFailure(task.notify_on_failure);
    setReportTemplateKey(task.report_template_key || '');
    setAsBotKey(task.as_bot_key || '');
    setTimeoutSeconds(task.timeout_seconds);
    setMaxRetries(task.max_retries);
    setIsActive(task.is_active);
  }, [task]);

  // ── Questions helpers ─────────────────────────────────────────
  const addQuestion = () => {
    setQuestions([...questions, { title: '', question: '' }]);
  };

  const removeQuestion = (index: number) => {
    setQuestions(questions.filter((_, i) => i !== index));
  };

  const updateQuestion = (index: number, field: string, value: string) => {
    const updated = [...questions];
    updated[index] = { ...updated[index], [field]: value };
    setQuestions(updated);
  };

  // ── 既定执行过程的编辑辅助 ───────────────────────────────────
  const updateDraft = (index: number, field: keyof StepDraft, value: string) => {
    setStepDrafts(prev => prev.map((d, i) => (i === index ? { ...d, [field]: value } : d)));
  };

  const addStep = () => {
    setStepDrafts(prev => (prev.length >= MAX_STEPS ? prev : [
      ...prev,
      { tool: 'run_semantic_query', object: '', metrics: '', dimensions: '', time_window: '', time_grain: '', limit: '', site: '', extra: '' },
    ]));
  };

  const removeStep = (index: number) => {
    setStepDrafts(prev => prev.filter((_, i) => i !== index));
  };

  const moveStep = (index: number, delta: number) => {
    setStepDrafts(prev => {
      const target = index + delta;
      if (target < 0 || target >= prev.length) return prev;
      const next = [...prev];
      [next[index], next[target]] = [next[target], next[index]];
      return next;
    });
  };

  const toggleSkill = (name: string, checked: boolean) => {
    setProcessSkills(prev => {
      if (checked) return prev.includes(name) ? prev : [...prev, name].slice(0, MAX_SKILLS);
      return prev.filter(s => s !== name);
    });
  };

  /** 取消固化：清空后保存即不写 process 键，任务回到通用口径（与 chat 同一套渐进披露） */
  const clearProcess = () => {
    setProcessSkills([]);
    setStepDrafts([]);
    setProcessMeta(prev => ({ ...prev, sql_steps: 0, steps_omitted: 0, incomplete: false }));
  };

  // 智能体候选：新建与编辑都要（新建时默认项就是"留空=按角色默认"的那个）。
  // 没有候选时把原因写给人看，不摆一个空的、点了没反应的选择框。
  useEffect(() => {
    let cancelled = false;
    listTaskAsBotOptions(workspaceId)
      .then(res => {
        if (cancelled) return;
        setAsBotOptions(res.items || []);
        setAsBotReason(res.reason || '');
      })
      .catch(() => { if (!cancelled) setAsBotReason(t('schedule.form.asBotLoadFailed')); });
    return () => { cancelled = true; };
  }, [workspaceId, t]);

  // 技能候选按当前用户角色实时解析（任务不持有 AS-BOT）；没有候选时把原因写给人看
  useEffect(() => {
    if (!task) return;
    let cancelled = false;
    listSkillOptions(workspaceId)
      .then(res => {
        if (cancelled) return;
        setSkillOptions(res.items || []);
        setBoundSkills(res.bound || []);
        setSkillReason(res.reason || '');
      })
      .catch(() => {
        if (!cancelled) setSkillReason(t('schedule.form.processSkillLoadFailed'));
      });
    return () => { cancelled = true; };
  }, [task, workspaceId, t]);

  // ── Submit ────────────────────────────────────────────────────
  const handleSubmit = async () => {
    if (!name.trim()) { toast.error(t('schedule.form.nameRequired')); return; }
    if (triggerType !== 'webhook' && !cronExpression.trim()) {
      toast.error(t('schedule.form.cronRequired')); return;
    }

    // 任务带问题清单 + （可选）执行智能体。数据源仍然不选：可查范围由角色授权唯一裁决，
    // 让用户去选一个他看不见也管不了的内部标识，等于把平台职责推给使用者。
    // 智能体是用户能理解的业务身份（"数据分析师"），所以允许点名，但选定不扩权——
    // 服务端按属主角色可达性复核，越权与 Studio 表面都在保存口 422。
    if (questions.some(q => !q.question?.trim())) {
      toast.error(t('schedule.form.questionRequired')); return;
    }

    // PUT 是整体覆盖 task_config：只写表单字段会把表单没覆盖的键（site_code、固化的 process…）
    // 一起静默抹掉（历史缺陷）。所以以既有配置为底，只覆盖表单字段；
    // 但内部标识一律不带回去——服务端 sanitize 也会剥（scheduled_task_service.TASK_CONFIG_INTERNAL_KEYS），
    // 让它们在 UI 往返里出现等于让用户看见/改到他不该管的东西。
    const taskConfig: any = { ...(task?.task_config ?? {}) };
    for (const key of INTERNAL_TASK_CONFIG_KEYS) delete taskConfig[key];
    taskConfig.questions = questions;
    if (context.trim()) taskConfig.context = context.trim();
    else delete taskConfig.context;

    if (hadProcess) {
      const steps: ProcessStep[] = [];
      for (let i = 0; i < stepDrafts.length; i++) {
        const result = draftToStep(stepDrafts[i]);
        if ('error' in result) {
          toast.error(`${t('schedule.form.processStepInvalid', { index: i + 1 })}：${result.error}`);
          return;
        }
        steps.push(result.step);
      }
      const process: AnalysisProcess = {
        version: 1,
        skills: processSkills,
        steps,
        sql_steps: processMeta.sql_steps,
        incomplete: processMeta.incomplete,
        steps_omitted: processMeta.steps_omitted,
      };
      // 全空 = 取消固化：不写 process 键（与「从未固化」同形，消费侧走通用口径）
      if (!process.skills.length && !process.steps.length && !process.sql_steps) delete taskConfig.process;
      else taskConfig.process = process;
    }

    const req: ScheduledTaskCreateRequest = {
      name: name.trim(),
      description: description.trim(),
      task_config: taskConfig,
      cron_expression: triggerType === 'webhook' ? '' : cronExpression.trim(),
      trigger_type: triggerType,
      webhook_secret: webhookSecret.trim() || undefined,
      channel_id: channelId || undefined,
      notify_on_success: notifyOnSuccess,
      notify_on_failure: notifyOnFailure,
      report_template_key: reportTemplateKey || undefined,
      // 显式带值（含空串）：PUT 是整体覆盖，不带就等于每次保存都把已选智能体静默清掉
      as_bot_key: asBotKey || null,
      timeout_seconds: timeoutSeconds,
      max_retries: maxRetries,
      is_active: isActive,
      workspace_id: workspaceId,
    };

    setSaving(true);
    try {
      if (isEdit && task) {
        await updateScheduledTask(task.id, req);
        toast.success(t('schedule.form.updateSuccess'));
      } else {
        await createScheduledTask(req);
        toast.success(t('schedule.form.createSuccess'));
      }
      onClose(true);
    } catch (e: any) {
      toast.error(e?.response?.data?.detail || t('common:state.saveFailed'));
    } finally {
      setSaving(false);
    }
  };

  // ── Labels ──────────────────────────────────────────────────
  const questionLabel = t('schedule.form.questions');

  // 根容器不写 overflow-hidden：输入框是 w-full，focus 环（ring-2 + ring-offset-2 = 4px）
  // 本来就要画到盒子外；这里再剪一刀，左右两段圆弧就没了（只剩上下两条，看着像提示线断了）。
  // 横向不撑爆弹窗自有 DialogContent 的 overflow-x-hidden + [&>*]:min-w-0 负责。
  return (
    <div className="space-y-4 min-w-0">
      <DialogHeader>
        <DialogTitle>{isEdit ? t('schedule.form.editTitle') : t('schedule.form.createTitle')}</DialogTitle>
        <DialogDescription>
          {t('schedule.subtitle')}
        </DialogDescription>
      </DialogHeader>

      {/* ── Basic Info ──────────────────────────────────────── */}
      <div className="space-y-1.5">
        <Label>{t('schedule.form.nameLabel')}</Label>
        <Input value={name} onChange={e => setName(e.target.value)} placeholder={t('schedule.form.namePlaceholder')} />
      </div>

      {/* ── 执行身份（新架构：零选择，按当前用户角色继承）──────────────────
          这里刻意不放 AS-BOT 与数据源选择器：
          - AS-BOT 由角色绑定决定（一个角色一份配置），任务跟着角色走，换绑即生效；
          - 数据源对用户是黑盒（护栏 §7），用户既看不见也不该选；可查范围就是角色授权集。
          范围有歧义时由 Agent 按站点业务名自解析，跨站需求写进问题或上下文即可。 */}
      <div className="rounded-lg border bg-muted/30 p-3 space-y-1">
        <Label className="text-xs font-normal text-muted-foreground">{t('schedule.form.identity')}</Label>
        <p className="text-xs text-muted-foreground leading-5">
          {t('schedule.form.identityNote')}
        </p>
      </div>

      {/* ── Questions ───────────────────────────────────────── */}
      <div className="space-y-2">
        <div className="flex items-center justify-between">
          <Label>{questionLabel}</Label>
          <Button variant="outline" size="sm" onClick={addQuestion}>
            <Plus className="w-3 h-3 mr-1" />{t('common:action.add')}
          </Button>
        </div>
        {questions.map((q, idx) => (
          <div key={idx} className="border rounded-lg p-3 space-y-2">
            <div className="flex items-center gap-2">
              <Input
                value={q.title}
                onChange={e => updateQuestion(idx, 'title', e.target.value)}
                placeholder={t('schedule.form.questionTitlePlaceholder')}
                className="flex-1"
              />
              {questions.length > 1 && (
                <Button variant="ghost" size="sm" onClick={() => removeQuestion(idx)}>
                  <Trash2 className="w-4 h-4 text-destructive" />
                </Button>
              )}
            </div>
            <Textarea
              value={q.question || ''}
              onChange={e => updateQuestion(idx, 'question', e.target.value)}
              placeholder={t('schedule.form.questionPlaceholder')}
              rows={2}
            />
          </div>
        ))}
      </div>

      {/* ── Context ─────────────────────────────────────────── */}
      <div className="space-y-1.5">
        <Label>{t('schedule.form.context')}</Label>
        <Textarea
          value={context}
          onChange={e => setContext(e.target.value)}
          placeholder={t('schedule.form.contextPlaceholder')}
          rows={2}
        />
      </div>

      {/* ── 既定执行过程（固化内容）───────────────────────────────
          只有已固化的任务才展开：手工新建的任务不固化（过程由会话事实派生，
          不在任务页凭空造一份）；未固化时只说明现状，不给一个空表单让人以为能配。 */}
      {isEdit && (
        <div className="space-y-3 rounded-lg border p-3" data-testid="process-section">
          <div className="flex items-center justify-between gap-2">
            <Label>{t('schedule.form.processTitle')}</Label>
            {hadProcess && (
              <Button variant="ghost" size="sm" onClick={clearProcess} data-testid="process-clear">
                {t('schedule.form.processClear')}
              </Button>
            )}
          </div>
          <p className="text-xs text-muted-foreground leading-5">{t('schedule.form.processNote')}</p>

          {!hadProcess ? (
            <p className="text-xs text-muted-foreground" data-testid="process-none">
              {t('schedule.form.processNone')}
            </p>
          ) : (
            <>
              {/* 技能：从角色 AS-BOT 绑定的清单里选（选项显示可读名，不手输技能名） */}
              <div className="space-y-1.5">
                <Label className="text-sm">{t('schedule.form.processSkills')}</Label>
                {skillReason && (
                  <p className="text-xs text-destructive" data-testid="skill-reason">{skillReason}</p>
                )}
                <div className="space-y-1">
                  {skillOptions.map(opt => (
                    <label key={opt.name} className="flex items-start gap-2 text-sm">
                      <input
                        type="checkbox"
                        className="mt-1"
                        checked={processSkills.includes(opt.name)}
                        onChange={e => toggleSkill(opt.name, e.target.checked)}
                      />
                      <span className="min-w-0">
                        <span className="font-medium">{opt.display_name}</span>
                        <span className="ml-1 text-xs text-muted-foreground">（{opt.name}）</span>
                        {opt.description && (
                          <span className="block text-xs text-muted-foreground">{opt.description}</span>
                        )}
                      </span>
                    </label>
                  ))}
                  {/* 过程点名但候选里没有的技能：分两类显式标出，不静默消失 */}
                  {processSkills.filter(s => !skillOptions.some(o => o.name === s)).map(s => (
                    <div key={s} className="flex items-center gap-2 text-sm" data-testid={`process-skill-extra-${s}`}>
                      <Badge variant={boundSkills.includes(s) ? 'outline' : 'destructive'}>
                        {boundSkills.includes(s)
                          ? t('schedule.form.processSkillNoBody')
                          : t('schedule.form.processSkillUnbound')}
                      </Badge>
                      <span className="font-mono text-xs">{s}</span>
                      <Button variant="ghost" size="sm" onClick={() => toggleSkill(s, false)}>
                        {t('common:action.delete')}
                      </Button>
                    </div>
                  ))}
                </div>
              </div>

              {/* 步骤：业务名可改；写错/查不到/无权限的后果由使用者承担（执行时会显式失败） */}
              <div className="space-y-2">
                <div className="flex items-center justify-between">
                  <Label className="text-sm">{t('schedule.form.processSteps')}</Label>
                  <Button variant="outline" size="sm" onClick={addStep} disabled={stepDrafts.length >= MAX_STEPS}>
                    <Plus className="w-3 h-3 mr-1" />{t('common:action.add')}
                  </Button>
                </div>
                {stepDrafts.length === 0 && (
                  <p className="text-xs text-muted-foreground">{t('schedule.form.processNoSteps')}</p>
                )}
                {stepDrafts.map((draft, idx) => (
                  <div key={idx} className="border rounded-lg p-3 space-y-2" data-testid={`process-step-${idx}`}>
                    <div className="flex items-center justify-between gap-2">
                      <Badge variant="outline" className="font-mono text-xs">{draft.tool}</Badge>
                      <div className="flex items-center gap-1">
                        <Button variant="ghost" size="sm" disabled={idx === 0} onClick={() => moveStep(idx, -1)}>
                          <ArrowUp className="w-3 h-3" />
                        </Button>
                        <Button variant="ghost" size="sm" disabled={idx === stepDrafts.length - 1} onClick={() => moveStep(idx, 1)}>
                          <ArrowDown className="w-3 h-3" />
                        </Button>
                        <Button variant="ghost" size="sm" onClick={() => removeStep(idx)}>
                          <Trash2 className="w-4 h-4 text-destructive" />
                        </Button>
                      </div>
                    </div>
                    <div className="grid grid-cols-2 gap-2 min-w-0">
                      <div className="space-y-1 min-w-0">
                        <Label className="text-xs">{t('schedule.form.processObject')} *</Label>
                        <Input value={draft.object} onChange={e => updateDraft(idx, 'object', e.target.value)}
                          placeholder={t('schedule.form.processObjectPlaceholder')} />
                      </div>
                      <div className="space-y-1 min-w-0">
                        <Label className="text-xs">{t('schedule.form.processSite')}</Label>
                        <Input value={draft.site} onChange={e => updateDraft(idx, 'site', e.target.value)} />
                      </div>
                      <div className="space-y-1 min-w-0">
                        <Label className="text-xs">{t('schedule.form.processMetrics')}</Label>
                        <Input value={draft.metrics} onChange={e => updateDraft(idx, 'metrics', e.target.value)}
                          placeholder={t('schedule.form.processListHint')} />
                      </div>
                      <div className="space-y-1 min-w-0">
                        <Label className="text-xs">{t('schedule.form.processDimensions')}</Label>
                        <Input value={draft.dimensions} onChange={e => updateDraft(idx, 'dimensions', e.target.value)}
                          placeholder={t('schedule.form.processListHint')} />
                      </div>
                      <div className="space-y-1 min-w-0">
                        <Label className="text-xs">{t('schedule.form.processTimeWindow')}</Label>
                        <Input value={draft.time_window} onChange={e => updateDraft(idx, 'time_window', e.target.value)}
                          placeholder="7d / 30d / 1M" />
                      </div>
                      <div className="space-y-1 min-w-0">
                        <Label className="text-xs">{t('schedule.form.processTimeGrain')}</Label>
                        <Input value={draft.time_grain} onChange={e => updateDraft(idx, 'time_grain', e.target.value)}
                          placeholder="day / week / month" />
                      </div>
                      <div className="space-y-1 min-w-0">
                        <Label className="text-xs">{t('schedule.form.processLimit')}</Label>
                        <Input value={draft.limit} onChange={e => updateDraft(idx, 'limit', e.target.value)}
                          inputMode="numeric" />
                      </div>
                    </div>
                    <div className="space-y-1">
                      <Label className="text-xs">{t('schedule.form.processExtra')}</Label>
                      <Textarea value={draft.extra} onChange={e => updateDraft(idx, 'extra', e.target.value)}
                        rows={2} className="font-mono text-xs"
                        placeholder='{"filters": [{"field": "国家", "op": "=", "value": "中国"}]}' />
                      <p className="text-xs text-muted-foreground">{t('schedule.form.processExtraHint')}</p>
                    </div>
                  </div>
                ))}
              </div>

              <p className="text-xs text-muted-foreground">
                {t('schedule.form.processMeta', { sql: processMeta.sql_steps, omitted: processMeta.steps_omitted })}
              </p>
              {processMeta.incomplete && (
                <p className="text-xs text-muted-foreground">{t('schedule.form.processIncomplete')}</p>
              )}
            </>
          )}
        </div>
      )}

      {/* ── Trigger Type ──────────────────────────────────────── */}
      <div className="space-y-1.5">
        <Label>{t('schedule.col.trigger')}</Label>
        <Select value={triggerType} onValueChange={(v: 'cron' | 'webhook' | 'both') => setTriggerType(v)}>
          <SelectTrigger><SelectValue /></SelectTrigger>
          <SelectContent>
            <SelectItem value="cron">{t('schedule.form.triggerCron')}</SelectItem>
            <SelectItem value="webhook">{t('schedule.form.triggerWebhook')}</SelectItem>
            <SelectItem value="both">{t('schedule.form.triggerBoth')}</SelectItem>
          </SelectContent>
        </Select>
      </div>

      {/* ── Cron (only for cron/both) ─────────────────────────── */}
      {triggerType !== 'webhook' && (
        <CronInput value={cronExpression} onChange={setCronExpression} />
      )}

      {/* ── Webhook Config (only for webhook/both) ────────────── */}
      {triggerType !== 'cron' && (
        <div className="space-y-3 rounded-lg border p-4 bg-muted/30">
          <div className="flex items-center gap-2">
            <Webhook className="h-4 w-4" />
            <Label className="font-medium">{t('schedule.form.webhookConfig')}</Label>
          </div>

          {/* Webhook URL — only in edit mode */}
          {isEdit && webhookToken && (
            <div className="space-y-1.5">
              <Label className="text-sm text-muted-foreground">Webhook URL</Label>
              <div className="flex gap-2">
                <Input
                  readOnly
                  value={`${window.location.origin}/api/webhook/tasks/${task?.id}/${webhookToken}`}
                  className="font-mono text-xs"
                />
                <Button
                  type="button"
                  variant="outline"
                  size="icon"
                  onClick={() => {
                    navigator.clipboard.writeText(`${window.location.origin}/api/webhook/tasks/${task?.id}/${webhookToken}`);
                    toast.success(t('schedule.webhookCopied'));
                  }}
                >
                  <Copy className="h-4 w-4" />
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  size="icon"
                  onClick={async () => {
                    if (!task) return;
                    try {
                      const res = await regenerateWebhookToken(task.id);
                      setWebhookToken(res.webhook_token);
                      toast.success(t('schedule.form.webhookRegenerated'));
                    } catch { toast.error(t('schedule.form.webhookRegenFailed')); }
                  }}
                >
                  <RefreshCw className="h-4 w-4" />
                </Button>
              </div>
              <p className="text-xs text-muted-foreground">
                {t('schedule.form.webhookNote')}
              </p>
            </div>
          )}

          {/* Webhook Secret */}
          <div className="space-y-1.5">
            <Label className="text-sm">{t('schedule.form.secret')}</Label>
            <Input
              type="password"
              value={webhookSecret}
              onChange={e => setWebhookSecret(e.target.value)}
              placeholder={t('schedule.form.secretPlaceholder')}
            />
            <p className="text-xs text-muted-foreground">
              {t('schedule.form.secretNoteBefore')}<code>X-Webhook-Signature</code>{t('schedule.form.secretNoteAfter')}
            </p>
          </div>
        </div>
      )}

      {/* ── 执行智能体 ─────────────────────────────────────── */}
      <div className="space-y-1.5">
        <Label>{t('schedule.form.asBot')}</Label>
        <Select value={asBotKey || 'default'} onValueChange={v => setAsBotKey(v === 'default' ? '' : v)}>
          <SelectTrigger><SelectValue placeholder={t('schedule.form.asBotDefault')} /></SelectTrigger>
          <SelectContent onCloseAutoFocus={(e: any) => e.preventDefault()}>
            <SelectItem value="default">
              {t('schedule.form.asBotDefault')}
              {asBotOptions.some(o => o.is_default) ? '' : t('schedule.form.asBotNoBound')}
            </SelectItem>
            {asBotOptions.map(opt => (
              <SelectItem key={opt.as_bot_key} value={opt.as_bot_key} disabled={opt.available === false}>
                {opt.display_name || opt.as_bot_key}
                {opt.available === false ? `（${opt.reason || t('schedule.form.asBotUnavailable')}）` : ''}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <p className="text-xs text-muted-foreground">
          {asBotReason || t('schedule.form.asBotNote')}
        </p>
      </div>

      {/* ── Notification & Report ───────────────────────────── */}
      <div className="grid grid-cols-2 gap-4 min-w-0">
        <div className="space-y-1.5 min-w-0">
          <Label>{t('schedule.form.channel')}</Label>
          <Select
            value={channelId ? String(channelId) : 'none'}
            onValueChange={v => setChannelId(v === 'none' ? null : Number(v))}
          >
            <SelectTrigger><SelectValue placeholder={t('schedule.form.noNotify')} /></SelectTrigger>
            <SelectContent onCloseAutoFocus={(e: any) => e.preventDefault()}>
              <SelectItem value="none">{t('schedule.form.noNotify')}</SelectItem>
              {channels.map(ch => (
                <SelectItem key={ch.id} value={String(ch.id)}>{ch.name}</SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        <div className="space-y-1.5">
          <Label>{t('schedule.form.template')}</Label>
          <Select
            value={reportTemplateKey || 'none'}
            onValueChange={v => setReportTemplateKey(v === 'none' ? '' : v)}
          >
            <SelectTrigger><SelectValue placeholder={t('schedule.form.noTemplate')} /></SelectTrigger>
            <SelectContent onCloseAutoFocus={(e: any) => e.preventDefault()}>
              <SelectItem value="none">{t('schedule.form.noTemplate')}</SelectItem>
              {reportTemplates.map(tpl => {
                const fmt = (tpl.style_config as any)?.format || 'markdown';
                return (
                  <SelectItem key={tpl.id} value={String(tpl.id)}>
                    {tpl.name}（{fmt === 'html' ? 'HTML' : 'MD'}）
                    {tpl.is_builtin ? t('schedule.form.builtinSuffix') : ''}
                  </SelectItem>
                );
              })}
            </SelectContent>
          </Select>
        </div>
      </div>

      {/* ── Options ─────────────────────────────────────────── */}
      <div className="grid grid-cols-3 gap-4 min-w-0">
        <div className="flex items-center gap-2 min-w-0">
          <Switch checked={notifyOnSuccess} onCheckedChange={setNotifyOnSuccess} />
          <Label className="text-sm">{t('schedule.form.notifySuccess')}</Label>
        </div>
        <div className="flex items-center gap-2">
          <Switch checked={notifyOnFailure} onCheckedChange={setNotifyOnFailure} />
          <Label className="text-sm">{t('schedule.form.notifyFailure')}</Label>
        </div>
        <div className="flex items-center gap-2">
          <Switch checked={isActive} onCheckedChange={setIsActive} />
          <Label className="text-sm">{t('schedule.col.enabled')}</Label>
        </div>
      </div>

      {/* ── Advanced ────────────────────────────────────────── */}
      <div className="grid grid-cols-2 gap-4 min-w-0">
        <div className="space-y-1.5 min-w-0">
          <Label>{t('schedule.form.timeout')}</Label>
          <Input type="number" value={timeoutSeconds} onChange={e => setTimeoutSeconds(Number(e.target.value))} />
        </div>
        <div className="space-y-1.5">
          <Label>{t('schedule.form.retries')}</Label>
          <Input type="number" value={maxRetries} onChange={e => setMaxRetries(Number(e.target.value))} />
        </div>
      </div>

      {/* ── Actions ─────────────────────────────────────────── */}
      <div className="flex justify-end gap-2 pt-2">
        <Button variant="outline" onClick={() => onClose()}>{t('common:action.cancel')}</Button>
        <Button onClick={handleSubmit} disabled={saving}>
          {saving ? t('common:action.saving') : isEdit ? t('schedule.form.update') : t('schedule.form.create')}
        </Button>
      </div>
    </div>
  );
}
