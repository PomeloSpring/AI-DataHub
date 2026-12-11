/**
 * 图节点详情字段口径（唯一实现）——本体工作区图谱页与独立知识图谱页共用。
 *
 * 为什么需要它：详情面板原先把 `node.properties` 原样 `Object.entries` 平铺，
 * 用户看到的是 `adh:fstep:user_s03__1` / `step_order` 这类内部键与编号，
 * 「这个节点到底在说什么」读不出来（ui-resource-display：展示可读名，不展示内部标识）。
 *
 * 口径：
 * - 只渲染白名单字段（后端 `_SEM_DETAIL_PROPS` 投影过来的业务语义明细），
 *   渲染层的字段名一律走 i18n，不把 RDF 谓词名/属性键直接给人看；
 * - 枚举值（执行通道/触发阶段/动作性质/是否只读）译成业务说法，原值不外泄；
 * - 内部标识（action_key / 节点 id）只在需要排查时作为次要信息出现，不当标题。
 */
import { t } from '@/i18n/runtime';

type ValueFormatter = (raw: string) => string;

/** 枚举值 → 业务说法；未登记的值原样显示（不编造译名） */
const enumText = (map: Record<string, string>): ValueFormatter => (raw) => {
  const key = map[raw.trim().toLowerCase()];
  return key ? t(key) : raw;
};

/** xsd:boolean 的 "1"/"0" 与 "true"/"false" 两种写法都要认 */
const boolText: ValueFormatter = (raw) => {
  const v = raw.trim().toLowerCase();
  if (v === '1' || v === 'true') return t('k_30160a21b9');
  if (v === '0' || v === 'false') return t('k_8bf5c10ad9');
  return raw;
};

export interface DetailField {
  /** 后端属性键（`_SEM_DETAIL_PROPS` 的值） */
  key: string;
  /** 字段显示名的 i18n key */
  labelKey: string;
  format?: ValueFormatter;
}

export const DETAIL_FIELDS: DetailField[] = [
  // 流程步骤
  { key: 'step_order', labelKey: 'k_1d5b682633' },
  { key: 'step_channel', labelKey: 'k_98819f126f',
    format: enumText({ ai: 'k_fd99968bb1', human: 'k_fa07639e04' }) },
  { key: 'step_perm', labelKey: 'k_b78f06da8c' },
  { key: 'step_produces', labelKey: 'k_6931bb1da1' },
  { key: 'step_consumes', labelKey: 'k_c77f5c7a72' },
  // 行为
  { key: 'action_key', labelKey: 'k_9679d90431' },
  { key: 'action_nature', labelKey: 'k_1014d76f3c',
    format: enumText({ static: 'k_7d9800b4db', dynamic: 'k_1e21d54759' }) },
  { key: 'read_only', labelKey: 'k_85541bd9f7', format: boolText },
  { key: 'action_trigger', labelKey: 'k_d7c5e2d894' },
  { key: 'action_actor', labelKey: 'k_456afc25ae' },
  { key: 'action_precondition', labelKey: 'k_cf1747c9f0' },
  { key: 'risk', labelKey: 'k_a90f1e5591' },
  // 规则
  { key: 'rule_type', labelKey: 'k_7655f477f1' },
  { key: 'rule_category', labelKey: 'k_ab6aff13bb' },
  { key: 'rule_phase', labelKey: 'k_5ab24abd64',
    format: enumText({
      before: 'k_1dd8d423d8', after: 'k_b527d749d4',
      when: 'k_edb8cfa0e2', invariant: 'k_97b452bbaf',
    }) },
  // 场景
  { key: 'scenario_trigger', labelKey: 'k_f5c9506c34' },
  { key: 'scenario_result', labelKey: 'k_fde8b3aad4' },
  { key: 'scenario_actor', labelKey: 'k_a138f7e174' },
  // 状态流转 / 长尾边界
  { key: 'sm_property', labelKey: 'k_a60eb3214e' },
  { key: 'sm_dimension', labelKey: 'k_e50c55302b' },
  { key: 'sm_derivation', labelKey: 'k_b5f1c0a4fd' },
  { key: 'is_initial', labelKey: 'k_a6bc049451', format: boolText },
  { key: 'transition_condition', labelKey: 'k_bbf16270ec' },
  { key: 'situation', labelKey: 'k_5142ffa963' },
];

export interface DetailRow {
  key: string;
  label: string;
  value: string;
}

/** 节点属性 → 可读明细行（按 DETAIL_FIELDS 顺序，只含有值的字段） */
export function detailRows(properties: Record<string, unknown> | undefined | null): DetailRow[] {
  if (!properties) return [];
  const rows: DetailRow[] = [];
  for (const f of DETAIL_FIELDS) {
    const raw = (properties as Record<string, unknown>)[f.key];
    if (raw === undefined || raw === null) continue;
    const text = String(raw).trim();
    if (!text) continue;
    rows.push({
      key: f.key,
      // 个别历史 key 的语言包值带前导空格，显示前统一 trim
      label: t(f.labelKey).trim(),
      value: f.format ? f.format(text) : text,
    });
  }
  return rows;
}

/** 节点标题：业务名优先，绝不拿裸 id 当标题（ui-resource-display） */
export function nodeTitle(node: { id?: string; properties?: Record<string, unknown> } | null | undefined): string {
  if (!node) return '';
  const p = (node.properties || {}) as Record<string, unknown>;
  return String(p.label || p.name || p.name_cn || node.id || '');
}
