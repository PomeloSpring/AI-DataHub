import client from './client';

export type OntologyStatus = 'draft' | 'active' | 'archived';

export interface OntologyModelSummary {
  id: number;
  datasource_id: number;
  name: string;
  /** 本体类型：source=源本体(某源物理表语义) / business=业务本体(跨源, 按业务域) / system=系统本体 */
  kind?: 'source' | 'business' | 'system' | '';
  /** 业务域归属（business 本体的归属键） */
  domain?: string;
  status: OntologyStatus;
  object_count: number;
  /** 部署摘要（部署绑定派生，事实源=部署绑定）：≥2 站即契约模型 */
  deployment_count?: number;
  deployments?: { site: string; datasource: string }[];
  kb_id?: number | null;
  /** 模型级同步目标知识库 id 清单（空/缺省 = 沿用全局默认同步目标） */
  kb_ids?: number[];
  /** 有未发布的草案（服务端派生布尔，不含正文）：左侧列表据此提醒“AS-BOT 改了但还没生效” */
  has_draft?: boolean;
  created_by: string;
  created_at: string;
  updated_at: string;
}

export interface OntologyModel extends OntologyModelSummary {
  json_content: string;
  yaml_content: string;
  md_content: string;
}

/** 草案差异项（对象级）：key 为身份键，display_name 为业务显示名 */
export interface DraftObjectDiff {
  key: string;
  display_name: string;
  /** 该对象在草案里的状态（审阅面板按此着色/分组） */
  state?: DraftObjectState;
  /** 变更明细（仅 changed 有值；added/removed 为 null） */
  delta?: DraftObjectDelta | null;
  primary_table?: string;
  property_count?: number;
  link_count?: number;
}

export type DraftObjectState = 'added' | 'changed' | 'removed' | 'unchanged';

/** 对象级变更明细：服务端算好的“人可读 diff”，前端不再拿 JSON 自己比 */
export interface DraftObjectDelta {
  properties_added: { key: string; name: string }[];
  properties_removed: { key: string; name: string }[];
  properties_modified: {
    key: string;
    name: string;
    from: string;
    to: string;
    /** 枚举码值级明细：只给计数等于让人自己猜改了哪个码 */
    enum_added?: { code: string; label: string }[];
    enum_removed?: { code: string; label: string }[];
    enum_changed?: { code: string; from: string; to: string }[];
    /** 属性标量字段级变化（属性名/类型/描述/是否主键） */
    field_changes?: { field: string; from: string; to: string }[];
  }[];
  links_added: { key: string; label: string }[];
  links_removed: { key: string; label: string }[];
  aliases_added: string[];
  aliases_removed: string[];
  renamed_from?: string;
  table_changed?: boolean;
  primary_table_from?: string;
  primary_table_to?: string;
  description_changed?: boolean;
}

/** GET /models/{id}/draft 响应：草案状态 + 与生效版的可视化审阅差异 */
export interface DraftStatus {
  has_draft: boolean;
  draft_updated_at?: string;
  draft_updated_by?: string;
  effective_object_count: number;
  draft_object_count: number;
  /** 全量审阅清单（含未改动对象），按 added→changed→removed→unchanged 排序 */
  objects?: DraftObjectDiff[];
  added: DraftObjectDiff[];
  removed: DraftObjectDiff[];
  changed: DraftObjectDiff[];
  unchanged_count?: number;
  /** 草案正文解析不出对象：审阅面板必须显式报错，不得渲成“无改动” */
  draft_parse_error?: boolean;
  /** 生效版在草案写入后又被人改动：此时发布会被并发保护阻断 */
  base_stale: boolean;
}

/** 模型级适用站点的一项：站点 + 该站路由到的数据源业务名 */
export interface ModelSiteRow {
  site_code: string;
  display_name: string;
  /** 已配置的路由目标（未选时为空串） */
  datasource: string;
  /** 该站点已被选中 */
  selected: boolean;
  /** 该站点内可选的数据源业务名 */
  datasource_options: string[];
}

/** 对象契约行（一份契约的形状描述，不再逐站重复登记） */
/** 属性列漂移条目（服务端实时对着列元数据判，不落库快照）
 *  verdict: bad=该列不在这张表的实存列里（换库/改表后最常见）; unverified=表列元数据缺失，无法核验 */
export interface PropertyDriftEntry {
  property: string;
  column: string;
  table: string;
  verdict: 'bad' | 'unverified' | string;
}

export interface ContractObjectRow {
  object_key: string;
  object_name: string;
  datasource: string;
  physical_table: string;
  bind_kind: string;
  column_count: number;
  sync_state: string;
  product_ref: string;
  /** 对象级站点白名单：显式限定的站点 code；空 = 不收紧（上方勾选的站点全可用） */
  allowed_sites: string[];
  /** 绑定来源：缺省 = 部署绑定层（业务/源本体）；platform = 系统本体内置对象（随版本发布，不参与取数） */
  binding_source?: 'platform' | '';
}

/** 其他生效模型的对象（跨系统关系的可选目标）：关系录入选择框与建模体检共用一份清单 */
export interface ExternalObjectRow {
  key: string;
  display_name: string;
  model_id: number;
  model_name: string;
  /** 同一 key 命中多个模型时的模型数（>1 时选项标注，不拿它当唯一目标） */
  model_count: number;
}

/** 对象属性列候选（「编辑对象 → 属性列映射」选择框的选项；与漂移判定同源，仅列元数据已同步时有值） */
export interface ObjectColumnOption {
  name: string;
  type: string;
  /** 列业务名（列注释/业务描述），作为选项主标签 */
  comment: string;
}

export interface ObjectColumnOptions {
  object_key: string;
  table: string;
  bind_kind: string;
  dataset_ref: string;
  columns: ObjectColumnOption[];
  /** 拿不到候选时的可读原因（不假装有候选，也不让前端猜列名） */
  note: string;
}

/** 发布级联的口径收编小结（doc 顶层声明的指标/维度 → 指标字典）。
 *  字典才是取数权威：“看着有指标、问数解不出”就靠本小结驱除。 */
export interface SemanticAssetSummary {
  metrics_created: string[];
  metrics_merged: string[];
  dimensions_created: string[];
  dimensions_merged: string[];
  /** 未收编条目与原因（同名口径已挂别的对象/公式列不存在等），命名与口径由人拍板 */
  blocked: { kind: string; name: string; object_key: string; reason: string }[];
}

export interface OntologyObjectHit {
  object_key: string;
  display_name: string;
  aliases: string;
  description: string;
  distance: number | null;
  object: Record<string, any> | null;
}

/** 『生成本体模型』后台任务状态（服务端进程内后台执行，进度同时写 AS-BOT 会话转录）。 */
export interface GenerateTask {
  conversation_id: number;
  workspace_id: number;
  datasource_id: number;
  datasource_name: string;
  /** interrupted = 服务重启导致任务失去宿主（不当成功看） */
  status: 'running' | 'done' | 'error' | 'cancelled' | 'interrupted';
  progress: { stage: string; detail: string }[];
  model_id: number | null;
  object_count: number;
  warnings: string[];
  error: string;
  started_at?: string | number;
  finished_at?: string | number;
}

/** 对象片段（变更点提交的读侧）：canonical 片段 + 指纹 + 计数。
 *  `fingerprint` 必须原样回传给 patchObject 的 base_object_fingerprint（对象级乐观锁）。 */
export interface ObjectFragment {
  model_id: number;
  object_key: string;
  /** 读的是哪一份：有草案优先草案（与提交侧 base 同源），否则生效版 */
  source: 'draft' | 'active';
  has_draft: boolean;
  object: {
    key: string;
    display_name?: string;
    description?: string;
    primary_table?: string;
    aliases?: string[];
    properties?: {
      name?: string; column?: string; type?: string; is_key?: boolean;
      description?: string; enum?: Record<string, string> | string[];
    }[];
    links?: {
      type?: string; target?: string; join?: string; cardinality?: string; description?: string;
    }[];
  };
  fingerprint: string;
  counts: { properties: number; links: number; metrics: number };
  /** 请求的投影档位（json|yaml|md），与 text 对应 */
  as?: 'json' | 'yaml' | 'md';
  /** 按 as 投影好的正文；json/yaml 是对象定义原文，md 是 hydrate 后的单对象段 */
  text?: string;
  /** md 档为 true（先 hydrate 字典口径再渲染）；json/yaml 为 false（与指纹同源的原文） */
  hydrated?: boolean;
  /** 图谱里该对象的类 IRI（前缀形式 adh:obj:{key}，与写入侧同源） */
  class_iri?: string;
  /** 同上的绝对 IRI：单对象档生成固定 SPARQL 用，前端直接包 <>，不自己声明 PREFIX */
  class_iri_full?: string;
}

/** 对象级变更点提交回执：变更明细 + 草案风险（写入口即告知“发布会不会被阻断”） */
export interface ObjectPatchResult {
  mode: 'created' | 'updated' | 'unchanged';
  key: string;
  model_id: number;
  changed_fields: string[];
  properties_added: string[];
  properties_column_resolved: string[];
  properties_modified: string[];
  properties_removed: string[];
  links_added: string[];
  links_updated: string[];
  links_removed: string[];
  links_join_derived: string[];
  kept_properties: number;
  kept_links: number;
  draft_pending: boolean;
  warnings?: string[];
  destructive?: boolean;
  note?: string;
}

/** doc 顶层标量变更点提交回执（不支持 name：草案改名会绕过撞名检查） */
export interface ModelScalarsPatchResult {
  mode: 'updated' | 'unchanged';
  model_id: number;
  changed_fields: string[];
  draft_pending: boolean;
  warnings?: string[];
  destructive?: boolean;
  note?: string;
}

/** 发布前快照行（**不含正文**：正文可达百 KB，列表只给人判“该回哪一份”） */
export interface OntologySnapshotRow {
  id: number;
  base_fingerprint: string;
  object_count: number;
  size_bytes: number;
  created_by: string;
  created_at: string;
}

export interface SnapshotRollbackResult {
  mode: string;
  model_id: number;
  snapshot_id: number;
  snapshot_base_fingerprint: string;
  snapshot_created_at: string;
  draft_pending: boolean;
  warnings: string[];
  destructive: boolean;
  note: string;
}

export const GENERATE_TASK_DONE_STATUSES = ['done', 'error', 'cancelled', 'interrupted'];

export interface StartOntologyGenerateOptions {
  /** 目标数据源（可选）：0/省略 = 无数据源模式（纯业务描述本体，不绑定物理表与数据集） */
  datasourceId?: number;
  /** 辅助生成的知识库（服务端校验后按名参与检索，id 不进 LLM 视野） */
  kbIds?: number[];
  /** 业务物料（需求文档/表结构说明/样例表格/图片等）；有文件时走 multipart，提交后作为会话附件透传给 Agent */
  files?: File[];
  /** 补充说明（业务域/命名偏好等；服务端仅作背景参考，不得覆写归纳规范） */
  instructions?: string;
}

/** 派发『生成本体模型』后台任务（立即返回，不随页面/面板关闭而中止）。
 * 有业务物料时以 multipart（payload + files）上传，无物料保持 JSON；服务端同一入口处理。
 * 未选数据源（datasourceId=0/省略）时不传 datasource_id（服务端按无数据源模式处理）。 */
export async function startOntologyGenerate(options: StartOntologyGenerateOptions): Promise<GenerateTask> {
  const { datasourceId = 0, kbIds = [], files = [], instructions = '' } = options;
  const body: Record<string, unknown> = { kb_ids: kbIds };
  if (datasourceId > 0) body.datasource_id = datasourceId;
  const note = instructions.trim();
  if (note) body.instructions = note;
  if (files.length) {
    const form = new FormData();
    form.append('payload', JSON.stringify(body));
    files.forEach((f) => form.append('files', f));
    const { data } = await client.post<GenerateTask>('/catalog/ontology/generate', form);
    return data;
  }
  const { data } = await client.post<GenerateTask>('/catalog/ontology/generate', body);
  return data;
}

/** 任务进度/终态（轮询用；与 AS-BOT 侧边栏看到的内容同源）。 */
export async function getOntologyGenerateTask(conversationId: number): Promise<GenerateTask> {
  const { data } = await client.get<GenerateTask>(`/catalog/ontology/generate/tasks/${conversationId}`);
  return data;
}

/** 本用户的后台生成任务清单（页面重进时挂回正在跑的任务）。 */
export async function listOntologyGenerateTasks(activeOnly = true): Promise<GenerateTask[]> {
  const { data } = await client.get<{ items: GenerateTask[] }>('/catalog/ontology/generate/tasks',
    { params: { active_only: activeOnly } });
  return Array.isArray(data?.items) ? data.items : [];
}

/** 取消正在后台执行的任务（写动作，服务端同样经权限码把关）。 */
export async function cancelOntologyGenerateTask(conversationId: number): Promise<GenerateTask> {
  const { data } = await client.post<GenerateTask>(
    `/catalog/ontology/generate/tasks/${conversationId}/cancel`);
  return data;
}

export const ontologyApi = {
  list: (datasourceId?: number, includeArchived = false) =>
    client.get<{ items: OntologyModelSummary[] }>('/catalog/ontology/models', {
      params: { ...(datasourceId ? { datasource_id: datasourceId } : {}), include_archived: includeArchived },
    }),
  get: (id: number) => client.get<OntologyModel>(`/catalog/ontology/models/${id}`),
  /** 业务本体适用站点 + 对象契约清单 */
  sites: (id: number) =>
    client.get<{
      kind: string;
      sites: ModelSiteRow[];
      selected: { site_code: string; datasource: string }[];
      contract_objects: ContractObjectRow[];
      /** 对象 key → 属性列漂移清单（建模页唯一能看到"列改名了"的地方，缺省按无漂移） */
      property_drift?: Record<string, PropertyDriftEntry[]>;
    }>(`/catalog/ontology/models/${id}/sites`),
  /** 对象属性的实存列候选（建模页修「列待修」的唯一列名清单；table 为弹窗内表名覆盖值） */
  objectColumns: (id: number, objectKey: string, table = '') =>
    client.get<ObjectColumnOptions>(
      `/catalog/ontology/models/${id}/objects/${encodeURIComponent(objectKey)}/columns`,
      { params: table ? { table } : {} }),
  /** 其他生效模型的对象清单（跨系统关系的目标候选）：只读，空授权/无同域模型时回空清单 + note */
  externalObjects: (id: number) =>
    client.get<{ items: ExternalObjectRow[]; note?: string }>(
      `/catalog/ontology/models/${id}/external-objects`),
  saveSites: (
    id: number,
    sites: { site_code: string; datasource: string }[],
    objectSiteRules?: Record<string, string[]>,
  ) =>
    client.put<{
      success: boolean;
      sites: { site_code: string; datasource: string }[];
      object_site_rules?: Record<string, string[]>;
      pruned?: string[];
    }>(`/catalog/ontology/models/${id}/sites`, {
      sites,
      ...(objectSiteRules === undefined ? {} : { object_site_rules: objectSiteRules }),
    }),
  syncDoc: (id: number) =>
    client.get<{ markdown: string }>(`/catalog/ontology/models/${id}/sync-doc`),
  /** 只读文档投影（当前**生效版**）：服务端先 hydrate 字典口径再渲染成 json/yaml/md。
   *  只读，不走 save_draft/activate，存储的 canonical json_content 不变。 */
  docView: (id: number, as: 'json' | 'yaml' | 'md', format: 'internal' | 'palantir' = 'internal') =>
    client.get<{ format: string; as: string; text: string; cached?: boolean }>(
      `/catalog/ontology/models/${id}/view`, { params: { format, as } }),
  versions: (id: number) =>
    client.get<{ items: OntologyModelSummary[] }>(`/catalog/ontology/models/${id}/versions`),
  save: (id: number, jsonContent: string, name?: string) =>
    client.put<OntologyModel>(`/catalog/ontology/models/${id}`, {
      json_content: jsonContent,
      name,
    }),
  /** 两段式：只存草案，不碰生效内容、不级联（等 publish 才生效）。
   *  回执带 `validation_warnings`（草案是沙箱但不能静默：哪些定义会丢 / 发布会被阻断）——
   *  页面必须上屏，不能只报「保存成功」（no-silent-degradation）。 */
  saveDraft: (id: number, jsonContent: string, name?: string) =>
    client.put<OntologyModel & {
      draft_pending?: boolean; note?: string;
      /** 服务端告警（含「发布会被阻断：…」）；`destructive` = 存在阻断项 */
      validation_warnings?: string[]; destructive?: boolean;
    }>(
      `/catalog/ontology/models/${id}/draft`, { json_content: jsonContent, name }),
  /** 发布草案：生效 + 级联（重展开对象/登记部署绑定/收编口径字典/重建图谱），需 ontology:publish；
   *  知识库不在本请求内同步，由后台对账重推（本体建模工具栏可手动「同步知识库」） */
  publishDraft: (id: number) =>
    client.post<{
      success: boolean; object_count?: number;
      /** 口径收编小结：收进字典几条 / 几条因何未收（页面必须如实告知） */
      semantic_assets?: SemanticAssetSummary;
      /** 级联告警（属性列漂移等），不致命但用户要知道 */
      warnings?: string[];
      /** 发布前已自动留底（回滚入口在版本管理里）；deduped=true = 生效版未变、未新增行 */
      snapshot?: {
        snapshot_id?: number; deduped?: boolean; base_fingerprint?: string;
        object_count?: number; kept?: number;
      };
    }>(`/catalog/ontology/models/${id}/publish`, {}),
  /** 对象片段 + 指纹（变更点提交前必读：指纹原样回传，服务端据此判冲突） */
  /** `as`（json|yaml|md）只影响 text 投影；object 永远是原文 dict（变更点提交的 base） */
  objectFragment: (id: number, objectKey: string, as: 'json' | 'yaml' | 'md' = 'json') =>
    client.get<ObjectFragment>(
      `/catalog/ontology/models/${id}/objects/${encodeURIComponent(objectKey)}`,
      { params: { as } }),
  /** 对象级变更点：服务端按业务名局部合并，**只落草案**；指纹不一致回 409（只拒该对象） */
  patchObject: (
    id: number,
    objectKey: string,
    body: {
      patch: Record<string, unknown>;
      remove_properties?: string[];
      /** 关系身份：服务端按 `type→target` 归一，字符串或 {type,target} 都收（传对象免得自己拼分隔符） */
      remove_links?: (string | { type?: string; target?: string })[];
      base_object_fingerprint?: string;
    },
  ) =>
    client.patch<ObjectPatchResult>(
      `/catalog/ontology/models/${id}/objects/${encodeURIComponent(objectKey)}`, body),
  /** doc 顶层标量变更点（domain/description/sources）+ 模型改名（name，立即生效） */
  patchScalars: (id: number, patch: { domain?: string; description?: string; sources?: string[]; name?: string }) =>
    client.patch<ModelScalarsPatchResult>(`/catalog/ontology/models/${id}`, patch),
  /** 发布前快照清单（不含正文） */
  snapshots: (id: number) =>
    client.get<{ model_id: number; keep: number; items: OntologySnapshotRow[] }>(
      `/catalog/ontology/models/${id}/snapshots`),
  /** 回滚到某份快照：以快照内容落新草案（不直写生效内容），需再独立 publish */
  rollbackSnapshot: (id: number, snapshotId: number) =>
    client.post<SnapshotRollbackResult>(
      `/catalog/ontology/models/${id}/snapshots/${snapshotId}/rollback`, {}),
  /** 草案状态 + 对象级差异（服务端真值，不信本地布尔）；不含草案正文 */
  getDraft: (id: number) =>
    client.get<DraftStatus>(`/catalog/ontology/models/${id}/draft`),
  /** 草案正文预览（只读）：发布前要能核对 AS-BOT 到底改了什么 */
  getDraftContent: (id: number) =>
    client.get<{
      id: number; name: string; status: string; has_draft: boolean;
      draft_json_content: string; effective_json_content: string;
    }>(`/catalog/ontology/models/${id}/draft/content`),
  /** 撤销草案（丢弃整份未发布草案，只清草案列，生效版不动），需 ontology:save */
  discardDraft: (id: number) =>
    client.delete<DraftStatus & { discarded?: boolean }>(`/catalog/ontology/models/${id}/draft`),
  activate: (id: number) => client.post<OntologyModel>(`/catalog/ontology/models/${id}/activate`),
  archive: (id: number) => client.post<OntologyModel>(`/catalog/ontology/models/${id}/archive`),
  restore: (id: number) => client.post<OntologyModel>(`/catalog/ontology/models/${id}/restore`),
  syncKb: (id: number, kbId?: number | null) => client.post<
    { synced?: number; removed?: number; skipped?: string; targets?: string[]; error?: string;
      failed_targets?: string[];
      unavailable_targets?: { id: number; name: string; reason: string }[] }>(
    `/catalog/ontology/models/${id}/kb-sync`, null,
    { params: kbId ? { kb_id: kbId } : {} }),
  /** 模型级同步目标多选（P5）：空数组 = 清空绑定，沿用全局默认路由；需 kb:manage */
  setKbTargets: (id: number, kbIds: number[]) =>
    client.put<{
      success: boolean; model_id: number; kb_ids: number[];
      mode: 'explicit' | 'default'; target_names: string[]; removed_kb_ids: number[];
    }>(`/catalog/ontology/models/${id}/kb`, { kb_ids: kbIds }),
  kbSyncOptions: () =>
    client.get<{ items: { id: number; name: string }[] }>('/catalog/ontology/kb-sync-options'),
  remove: (id: number) => client.delete(`/catalog/ontology/models/${id}`),
  search: (q: string, datasourceId: number, limit = 5) =>
    client.get<{ items: OntologyObjectHit[] }>('/catalog/ontology/search', {
      params: { q, datasource_id: datasourceId, limit },
    }),
};
