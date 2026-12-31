/** 双语元数据读写口径（编辑页 English 输入位与中文事实源必须解耦）的护栏。 */
import { describe, expect, it } from 'vitest';
import {
  configTextEn, diffI18nPatch, enValue, mergeI18n, mergeI18nPatch, parseI18nBlob, zhValue,
} from '../i18nValue';

describe('zhValue', () => {
  it('英文请求下读 `*_zh` 保留中文事实源（避免英文界面保存把英文写进中文列）', () => {
    expect(zhValue({ name: 'ISV Push Dashboard', name_zh: '外部合作方推送看板' }, 'name'))
      .toBe('外部合作方推送看板');
  });
  it('中文请求或字段未本地化时回落读原值', () => {
    expect(zhValue({ name: '外部合作方推送看板' }, 'name')).toBe('外部合作方推送看板');
  });
  it('缺字段返回空串而不是 undefined（避免受控输入跳变非受控）', () => {
    expect(zhValue({}, 'name')).toBe('');
  });
});

describe('enValue', () => {
  it('取 i18n[field][en-US]', () => {
    const row = { name: 'X', i18n: { name: { 'en-US': 'Ex' } } };
    expect(enValue(row, 'name')).toBe('Ex');
  });
  it('blob 缺该 field 或该 locale → 空串（触发前端 "留空 = 暂无英文"提示）', () => {
    expect(enValue({ name: 'X' }, 'name')).toBe('');
    expect(enValue({ name: 'X', i18n: { name: {} } }, 'name')).toBe('');
    expect(enValue({ name: 'X', i18n: { description: { 'en-US': 'D' } } }, 'name')).toBe('');
  });
});

describe('mergeI18n', () => {
  it('英文留空即清空该字段的 en-US（不落空串，避免前端显示成英文 "" 覆盖中文回落）', () => {
    const next = mergeI18n({ name: { 'en-US': 'Old' } }, 'name', '   ');
    expect(next.name).toBeUndefined();
  });
  it('trim 后写入 en-US；不动其他字段的 blob', () => {
    const blob = { description: { 'en-US': 'Kept' } };
    const next = mergeI18n(blob, 'name', '  ISV Push  ');
    expect(next).toEqual({ description: { 'en-US': 'Kept' }, name: { 'en-US': 'ISV Push' } });
  });
  it('不修改入参 blob（防止 React state 引用泄漏）', () => {
    const original = { name: { 'en-US': 'A' } };
    const snapshot = JSON.parse(JSON.stringify(original));
    mergeI18n(original, 'name', 'B');
    expect(original).toEqual(snapshot);
  });
});

describe('round-trip：编辑页 English 保存后中文事实源不动', () => {
  it('中文列 name 与 i18n.name.en-US 各写各的，不互相污染', () => {
    // 服务端下发一份英文界面下的行：name 已被本地化成英文，name_zh 才是中文事实源
    const incoming = {
      name: 'Machine Guess',
      name_zh: '外部合作方推送看板',
      i18n: { name: { 'en-US': 'Machine Guess' } },
    };
    // 用户在英文界面把 English 改成人工审过的译法
    const editedEn = 'ISV Push Dashboard';
    const zh = zhValue(incoming, 'name');
    const nextBlob = mergeI18n(incoming.i18n, 'name', editedEn);
    // 提交体必须：name=中文事实源，i18n.name.en-US=人工英文
    expect(zh).toBe('外部合作方推送看板');
    expect(nextBlob.name?.['en-US']).toBe('ISV Push Dashboard');
  });
});

describe('parseI18nBlob / mergeI18nPatch / diffI18nPatch（与后端 merge_i18n_patch 同契约）', () => {
  it('parseI18nBlob 兼容字符串、二次编码、dict；坏串/数组回 {}', () => {
    const obj = { name: { 'en-US': 'A' } };
    expect(parseI18nBlob(obj)).toEqual(obj);
    expect(parseI18nBlob(JSON.stringify(obj))).toEqual(obj);
    expect(parseI18nBlob(JSON.stringify(JSON.stringify(obj)))).toEqual(obj);
    expect(parseI18nBlob('{broken')).toEqual({});
    expect(parseI18nBlob('[1,2]')).toEqual({});
    expect(parseI18nBlob(null)).toEqual({});
  });

  it('mergeI18nPatch 深合并不动其它译文，空串/null 删除叶子并清理空壳父 dict', () => {
    const base = {
      name: { 'en-US': 'Old Name', 'fr-FR': 'Nom' },
      config: { 'en-US': { title: 'Title', description: 'Desc' } },
    };
    const snap = JSON.parse(JSON.stringify(base));
    const next = mergeI18nPatch(base, {
      name: { 'en-US': '  New Name  ' },
      config: { 'en-US': { title: '' } },
      extra: { 'en-US': '' },
    });
    expect(next).toEqual({
      name: { 'en-US': 'New Name', 'fr-FR': 'Nom' },
      config: { 'en-US': { description: 'Desc' } },
    });
    // 删除最后一个叶子时连父壳一起清掉
    const cleared = mergeI18nPatch(next, { config: { 'en-US': { description: null } } });
    expect(cleared).toEqual({ name: { 'en-US': 'New Name', 'fr-FR': 'Nom' } });
    expect(base).toEqual(snap);
  });

  it('mergeI18nPatch 顶层非对象抛错（不静默吞掉）', () => {
    expect(() => mergeI18nPatch({}, 'bad' as any)).toThrow();
    expect(() => mergeI18nPatch({}, null as any)).toThrow();
  });

  it('diffI18nPatch 只产最小 patch（新增/修改/删除），round-trip 等于目标归一值', () => {
    const dbBase = { name: { 'en-US': 'Old' }, config: { 'en-US': { title: 'T', description: 'D' } } };
    // 模拟管理页并发把 config.description 改成了新值（编辑器本地 unaware）
    const dbLatest = mergeI18nPatch(dbBase, { config: { 'en-US': { description: 'D2 from admin' } } });
    const localDesired = { name: { 'en-US': 'New' }, config: { 'en-US': { description: 'D' } } }; // title 被清空
    const patch = diffI18nPatch(dbBase, localDesired);
    expect(patch).toEqual({
      name: { 'en-US': 'New' },
      config: { 'en-US': { title: '' } },
    });
    // 在 DB 最新 blob 上应用 patch：不冲掉管理页并发改的 description
    expect(mergeI18nPatch(dbLatest, patch)).toEqual({
      name: { 'en-US': 'New' },
      config: { 'en-US': { description: 'D2 from admin' } },
    });
    // 单入口无并发时 round-trip 精确回到 desired
    expect(mergeI18nPatch(dbBase, patch)).toEqual(mergeI18nPatch({}, localDesired));
    expect(diffI18nPatch(dbBase, dbBase)).toEqual({});
  });

  it('configTextEn 读 i18n.config[en-US][key]，兼容字符串 blob 与缺失', () => {
    const row = { i18n: JSON.stringify({ config: { 'en-US': { title: 'EN Title' } } }) };
    expect(configTextEn(row, 'title')).toBe('EN Title');
    expect(configTextEn(row, 'description')).toBe('');
    expect(configTextEn({}, 'title')).toBe('');
  });
});
