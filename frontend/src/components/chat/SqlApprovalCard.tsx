// SOLO档 SQL 审批卡（`sql_approval=ask` 档下 execute_sql 挂起时渲染）。
//
// 口径（与后端 sql_approval.py 同源）：
// - **SQL 不走 SSE、不进聊天历史**：卡片挂载后走专用 REST `GET /chat/sql-approvals/{id}` 取
//   base SQL + 治理结论，SQL 只活在本组件的局部 state 里（不写 store、不落库）。
// - 预览面**只有 base SQL + 治理结论**：改写后的 secured SQL 与连接凭据服务端不回。
// - 决定走 `POST /chat/sql-approvals/{id}/decide`，并把**卡片上实际预览到的 digest** 一并递上去：
//   服务端据此防“看完预览后 SQL 被换掉”（TOCTOU）。
// - 失败（digest 不一致 / 复验不过 / 已处理）显式报错且不清卡，由 store 的 decideSqlApproval 负责。
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ShieldAlert, ShieldCheck, ShieldX } from 'lucide-react';
import client from '@/api/client';
import { Button, Spinner } from '@/components/ui';

/** 专用 REST 的预览面（服务端 sql_approval.preview 的返回形状）。 */
export interface SqlApprovalPreview {
  id: number;
  status: string;
  chat_mode: string;
  sql: string;
  digest: string;
  verdict: string;
  check: Record<string, any>;
  created_at: string;
}

interface Props {
  approvalId: number;
  /** 当前会话 id（传了服务端才校审批单归属该会话；不传只校属主） */
  conversationId: number | null;
  /** SSE 事件里带的治理结论档位（预览没回来前先显示，不当权威） */
  verdict: string;
  /**
   * 同流等待状态：waiting=本轮还在等（决定直接回到本轮）；
   * expired=本轮已不再等（超时/回合结束）—— 决定仍有效，但会作为系统事件新一轮回灌。
   * 必须让用户看得见这个差别，否则他会以为批了就本轮接着跑。
   */
  status?: string;
  onDecide: (approvalId: number, decision: 'approve' | 'reject', digest: string) => void;
}

/** 治理结论里的数组/对象统一转成一行可读文本（不猜结构，缺什么就少显示什么）。 */
function asList(value: unknown): string[] {
  if (Array.isArray(value)) return value.map(v => (typeof v === 'string' ? v : JSON.stringify(v)));
  if (value == null || value === '') return [];
  return [typeof value === 'string' ? value : JSON.stringify(value)];
}

export default function SqlApprovalCard({ approvalId, conversationId, verdict, status, onDecide }: Props) {
  const { t } = useTranslation('chat');
  const [preview, setPreview] = useState<SqlApprovalPreview | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [submitting, setSubmitting] = useState<'approve' | 'reject' | ''>('');

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    setError('');
    setPreview(null);
    client.get(`/chat/sql-approvals/${approvalId}`, {
      params: { conversation_id: conversationId || 0 },
    })
      .then(({ data }) => {
        if (cancelled) return;
        setPreview(data as SqlApprovalPreview);
      })
      .catch((e: any) => {
        if (cancelled) return;
        // 读不到就是读不到：必须显式给原因，不能渲染一张空卡让人以为“没有待审批 SQL”
        // 服务端原因优先（digest 不一致 / 已处理 / 越权都会带可读 detail），
        // 拿不到 detail 才退到通用文案 —— 不把失败显示成一张空卡。
        const detail = String(e?.response?.data?.detail || '').trim();
        setError(detail || t('sqlApproval.loadFailed', { reason: '' }));
      })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [approvalId, conversationId, t]);

  const shownVerdict = preview?.verdict || verdict || '';
  // 结论档位只有四种取值：显式映射成字面量 key（i18n 的键是强类型的，
  // 拼模板串会落进“键不存在”的类型错误；未知档位统一显示“结论未取到”，不编造结论）。
  const verdictText = shownVerdict === 'ok' ? t('sqlApproval.verdict.ok')
    : shownVerdict === 'warn' ? t('sqlApproval.verdict.warn')
      : shownVerdict === 'blocked' ? t('sqlApproval.verdict.blocked')
        : t('sqlApproval.verdict.unknown');
  const permission = (preview?.check?.permission || {}) as Record<string, any>;
  const security = (preview?.check?.security || {}) as Record<string, any>;
  const limit = (preview?.check?.limit || {}) as Record<string, any>;
  const warnings = asList(preview?.check?.warnings);
  const pending = (preview?.status || 'pending') === 'pending';

  const decide = (decision: 'approve' | 'reject') => {
    // digest 取**卡片上预览到的那一条**，不是别处缓存的值
    const digest = preview?.digest || '';
    setSubmitting(decision);
    onDecide(approvalId, decision, digest);
    // 成功由 store 清卡（组件随之卸载）；失败要恢复可点，否则用户只能刷新
    window.setTimeout(() => setSubmitting(''), 1500);
  };

  return (
    <div className="mt-3 rounded-xl border border-amber-500/40 bg-amber-500/5 p-3 text-xs shadow-sm">
      <div className="flex items-center gap-2">
        {shownVerdict === 'blocked' ? (
          <ShieldX className="h-4 w-4 shrink-0 text-destructive" />
        ) : shownVerdict === 'warn' ? (
          <ShieldAlert className="h-4 w-4 shrink-0 text-amber-500" />
        ) : (
          <ShieldCheck className="h-4 w-4 shrink-0 text-emerald-500" />
        )}
        <span className="font-medium text-foreground">
          {t('sqlApproval.title', { id: approvalId })}
        </span>
        <span className="text-muted-foreground">
          {verdictText}
        </span>
      </div>

      {loading && (
        <div className="mt-2 flex items-center gap-2 text-muted-foreground" role="status">
          <Spinner className="h-3.5 w-3.5" />
          {t('sqlApproval.loading')}
        </div>
      )}

      {!loading && error && (
        <p className="mt-2 text-destructive" role="alert">{error}</p>
      )}

      {!loading && !error && preview && (
        <>
          <p className="mt-2 text-muted-foreground">{t('sqlApproval.sqlLabel')}</p>
          <pre
            data-testid="sql-approval-sql"
            className="mt-1 max-h-56 overflow-auto rounded-lg border border-border/70 bg-muted/40 p-2 font-mono text-[11px] leading-relaxed whitespace-pre-wrap break-all"
          >
            {preview.sql}
          </pre>

          {/* 治理结论：只列服务端给的，缺项就不显示（不编造“已通过”） */}
          <div className="mt-2 space-y-1">
            {warnings.length > 0 && (
              <div>
                <span className="font-medium">{t('sqlApproval.warningsLabel')}</span>
                <ul className="mt-0.5 list-disc pl-4">
                  {warnings.map((w, i) => <li key={i}>{w}</li>)}
                </ul>
              </div>
            )}
            {security.detail && (
              <p><span className="font-medium">{t('sqlApproval.securityLabel')}：</span>{String(security.detail)}</p>
            )}
            {limit.note && (
              <p><span className="font-medium">{t('sqlApproval.limitLabel')}：</span>{String(limit.note)}</p>
            )}
            {Array.isArray(permission.denied_tables) && permission.denied_tables.length > 0 && (
              <div>
                <span className="font-medium text-destructive">{t('sqlApproval.deniedTablesLabel')}</span>
                <ul className="mt-0.5 list-disc pl-4">
                  {permission.denied_tables.map((d: any, i: number) => (
                    <li key={i}>{String(d?.table || '')}：{String(d?.reason || '')}</li>
                  ))}
                </ul>
              </div>
            )}
            {asList(permission.hidden_columns).length > 0 && (
              <p><span className="font-medium">{t('sqlApproval.hiddenColumnsLabel')}：</span>
                {asList(permission.hidden_columns).join('、')}</p>
            )}
            {permission.masked_columns && Object.keys(permission.masked_columns).length > 0 && (
              <p><span className="font-medium">{t('sqlApproval.maskedColumnsLabel')}：</span>
                {Object.entries(permission.masked_columns).map(([k, v]) => `${k}→${String(v)}`).join('、')}</p>
            )}
            {asList(permission.row_filter_tables).length > 0 && (
              <p><span className="font-medium">{t('sqlApproval.rowFilterLabel')}：</span>
                {asList(permission.row_filter_tables).join('、')}</p>
            )}
            {asList(permission.policies_applied).length > 0 && (
              <p><span className="font-medium">{t('sqlApproval.policiesLabel')}：</span>
                {asList(permission.policies_applied).join('、')}</p>
            )}
            {permission.governance_note && (
              <p className="text-muted-foreground">{String(permission.governance_note)}</p>
            )}
            {permission.preview_error && (
              <p className="text-destructive">{String(permission.preview_error)}</p>
            )}
            {preview.check?.guidance && (
              <p className="text-muted-foreground">{String(preview.check.guidance)}</p>
            )}
          </div>

          <p className="mt-2 text-[11px] text-muted-foreground">
            {t('sqlApproval.digestLabel')}：<code>{String(preview.digest || '').slice(0, 12)}</code>
          </p>
        </>
      )}

      {!loading && !error && preview && !pending && (
        <p className="mt-2 text-muted-foreground">
          {t('sqlApproval.handled', { status: preview.status })}
        </p>
      )}

      {!loading && !error && preview && pending && (
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            className="h-7 px-2.5 text-xs"
            disabled={!!submitting || shownVerdict === 'blocked'}
            title={shownVerdict === 'blocked' ? t('sqlApproval.blockedNoApprove') : undefined}
            onClick={() => decide('approve')}
          >
            {submitting === 'approve' ? t('sqlApproval.submitting') : t('sqlApproval.approve')}
          </Button>
          <Button
            variant="outline"
            size="sm"
            className="h-7 px-2.5 text-xs"
            disabled={!!submitting}
            onClick={() => decide('reject')}
          >
            {submitting === 'reject' ? t('sqlApproval.submitting') : t('sqlApproval.reject')}
          </Button>
          <span className="text-[11px] text-muted-foreground">
            {status === 'expired' ? t('sqlApproval.expiredNote') : t('sqlApproval.note')}
          </span>
        </div>
      )}
    </div>
  );
}
