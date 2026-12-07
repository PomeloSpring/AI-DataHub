// 分析场景（quick_path）用户面 API —— 挂 /api/chat（chat:use 派生，不新增权限码）。
//
// 与管理面 /api/admin/knowledge* 的分工：
//  - 用户面只回「本人可见」的场景（归属可见性 private/role/public **AND** 主体授权），
//    写口限属主，普通用户不能勾「不限主体」；
//  - 管理面给 knowledge:read/manage 看全部。
// 两侧共用服务端同一个裁决点（scenario_access），前端不另拼可见性判断。
import client from './client';

export type ScenarioVisibility = 'private' | 'role' | 'public';

export interface SceneDraft {
  title: string;
  scenario: string;
  content: string;
  triggers: string[];
  /** 服务端已收敛到「本人可见主体」内的 object_key */
  subjects: string[];
  subject_names: string[];
  /** 越界被剔除的主体（业务名）：显式回给用户，不静默丢 */
  subjects_dropped: string[];
  /** 业务名对应多个可见主体，服务端不猜：需用户在编辑器里手动选 */
  subjects_ambiguous: string[];
  /** 草稿带来的提示（服务端原文，属业务文案，不进语言包） */
  notes: string[];
  conversation_id: number;
  message_uuid: string;
}

/**
 * 把一轮问答总结成分析场景草稿。
 *
 * 草稿**不写库**：只预填编辑器，由用户确认内容与可见范围后自己保存（AI 不落库）。
 * 服务端 400/403/502 都带可诊断原因（会话未落库 / 越权 / 模型没给出合规 JSON），
 * 调用方必须把 detail 原样端给用户，不得压成「总结失败，请重试」。
 */
export async function createSceneDraft(payload: {
  conversation_id: number; message_index?: number; message_uuid?: string;
}): Promise<SceneDraft> {
  const { data } = await client.post(
    `/chat/conversations/${payload.conversation_id}/scene-draft`,
    { message_index: payload.message_index, message_uuid: payload.message_uuid || '' },
  );
  return data;
}
