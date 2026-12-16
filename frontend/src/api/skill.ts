import client from './client';

export interface Skill {
  name: string;
  display_name: string;
  description: string;
  category: string;
  source_type: 'system' | 'custom';
  is_builtin: boolean;
  /** 'skill_md' = Qoder 文件夹规范;  '' = 旧格式 */
  format?: string;
  // 仅详情接口返回
  system_prompt?: string;
  markdown?: string;
}

export interface SkillUpsert {
  name: string;
  display_name?: string;
  description?: string;
  category?: string;
  system_prompt?: string;
}

export interface SkillVersion {
  version: string;   // UTC 时间戳 YYYYMMDD-HHMMSS
  size: number;
  preview: string;
}

/** zip 导入结果（与后端 skill_loader.import_skill_zip 返回体同形） */
export interface SkillImportItem {
  name: string;
  display_name: string;
  refs: string[];
  files: number;
  overwritten: boolean;
  notes: string[];
}

export interface SkillImportIgnored {
  file: string;
  reason: string;
}

export interface SkillImportResult {
  success: boolean;
  imported: SkillImportItem[];
  ignored: SkillImportIgnored[];
}

export const skillApi = {
  /** List all skills (系统内置 + 自定义, 均来自本地文件夹) */
  list: (category?: string) =>
    client.get<Skill[]>('/admin/skills', { params: category ? { category } : {} }),

  /** Get a single skill by name (includes system_prompt + SKILL.md markdown) */
  get: (name: string) =>
    client.get<Skill>(`/admin/skills/${name}`),

  /** Create a custom skill (落盘为 config/skills/{name}/SKILL.md) */
  create: (data: SkillUpsert) =>
    client.post<{ name: string; success: boolean }>('/admin/skills', data),

  /** Update a custom skill (内置技能拒绝) */
  update: (name: string, data: SkillUpsert) =>
    client.put<{ name: string; success: boolean }>(`/admin/skills/${name}`, data),

  /** Delete a custom skill (内置技能拒绝) */
  delete: (name: string) =>
    client.delete<{ name: string; success: boolean }>(`/admin/skills/${name}`),

  /** 版本历史(SKILL.md 快照, 新→旧); 保存时自动快照, 保留最近 20 份 */
  versions: (name: string) =>
    client.get<{ versions: SkillVersion[] }>(`/admin/skills/${name}/versions`),

  /** 回滚到指定快照(当前版先自动快照) */
  rollback: (name: string, version: string) =>
    client.post<{ name: string; success: boolean }>(`/admin/skills/${name}/rollback`, { version }),

  /**
   * 上传 zip 导入整个技能目录（`<技能名>/SKILL.md` + `references/`，一个包可含多个技能）。
   * overwrite=false 时同名技能一律拒收（内置技能永远不可覆盖）；导入落盘与表单新建同一入口。
   */
  importZip: (file: File, overwrite = false) => {
    const fd = new FormData();
    fd.append('file', file);
    return client.post<SkillImportResult>('/admin/skills/import-zip', fd, {
      params: { overwrite },
      headers: { 'Content-Type': 'multipart/form-data' },
    });
  },
};
