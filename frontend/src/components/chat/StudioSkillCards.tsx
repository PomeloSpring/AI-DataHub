// Studio 主区空态的「技能卡片」—— 点一张卡 = 把该技能的预制对话模板填进输入框。
//
// 为什么是它（用户 2026-12-12 口径）：系统能力清单已经由**最左侧菜单**承担，主区再铺一遍
// 「系统能力全景」是同一个入口画两处；空态真正缺的是「我该从哪问起」—— 技能卡片给的正是
// 一句能直接发出去的起手式。模板的事实源是 SKILL.md frontmatter 的 `starter`（服务端下发），
// 前端不另写一份模板清单（两处各写一份必然与技能漂移）。
//
// 三条口径：
// 1. 清单 = 会话 AS-BOT **实际绑定**的技能（`/slash-options` 的 skills，与 `/` 菜单同一份；
//    本组件不另发请求、不另造清单）；
// 2. 没配预制模板的技能**照样列出并写明原因**（不可点）—— 藏起来等于把「没配模板」演成「没这技能」；
// 3. 候选拉失败必须显式报错（`error`），不静默成「没有技能」（no-silent-degradation）。
//
// 卡面只放**业务名 + 一句短描述**（用户口径：别在卡上铺一堆文案）：长说明与预制模板都收进
// hover（`title`），模板点一下就进输入框，不必先在卡上读一遍。
import { AlertTriangle, Loader2, Sparkles } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import type { SlashSkillOption } from './SlashCommandMenu';

export default function StudioSkillCards({
  skills, loading, error, onPick,
}: {
  /** 会话 AS-BOT 实际绑定的技能（`/slash-options` 的 skills 原样传入） */
  skills: SlashSkillOption[];
  /** 候选还没回来（第一次请求未落定） */
  loading: boolean;
  /** 候选拉失败的原因（非空必须显式显示，不得当成「没有技能」） */
  error: string;
  /** 点一张有模板的卡：把模板填进输入框（发不发由用户决定） */
  onPick: (skill: SlashSkillOption) => void;
}) {
  const { t } = useTranslation('chat');

  return (
    <section aria-label={t('studioSkills.title')} className="w-full min-w-0">
      <header className="mb-3 space-y-1">
        <h2 className="text-sm font-semibold">{t('studioSkills.title')}</h2>
        <p className="text-xs text-muted-foreground">{t('studioSkills.sub')}</p>
      </header>

      {error && (
        <div role="alert" className="flex items-start gap-2 rounded-md border border-destructive/40 bg-destructive/5 p-2 text-xs text-destructive">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span className="min-w-0 flex-1 break-words">{error}</span>
        </div>
      )}

      {!error && loading && (
        <p className="flex items-center gap-1.5 text-xs text-muted-foreground">
          <Loader2 className="h-3.5 w-3.5 animate-spin" />
          {t('studioSkills.loading')}
        </p>
      )}

      {!error && !loading && skills.length === 0 && (
        <p className="text-xs text-muted-foreground">{t('studioSkills.empty')}</p>
      )}

      {!error && skills.length > 0 && (
        <div className="grid gap-3 sm:grid-cols-2">
          {skills.map(skill => {
            const starter = (skill.starter || '').trim();
            const intent = (skill.intent || '').trim();
            return (
              <button
                key={skill.name}
                type="button"
                disabled={!starter}
                // 完整说明放 hover；不可点的那张先说清「为什么不可点」
                title={starter ? (skill.description || skill.name) : t('studioSkills.noTemplate')}
                onClick={() => { if (starter) onPick(skill); }}
                className={`flex flex-col gap-1 rounded-xl border bg-card p-3 text-left transition-colors ${
                  starter ? 'hover:border-primary/50 hover:bg-accent/40' : 'cursor-not-allowed opacity-60'
                }`}
              >
                <div className="flex items-center gap-2">
                  <Sparkles className="h-4 w-4 shrink-0 text-primary" />
                  {/* 显示业务名；技术名与长说明都不占版面（ui-resource-display） */}
                  <span className="min-w-0 flex-1 truncate text-sm font-semibold">
                    {skill.display_name || skill.name}
                  </span>
                </div>
                {intent && (
                  <p className="truncate text-xs text-muted-foreground">{intent}</p>
                )}
                {!starter && (
                  <span className="text-[11px] text-muted-foreground">{t('studioSkills.noTemplate')}</span>
                )}
              </button>
            );
          })}
        </div>
      )}
    </section>
  );
}
