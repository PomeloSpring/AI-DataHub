/**
 * Studio `@` 目标「发出去就没有了」回归（用户报障：关联了数据但发出去就没有了）。
 *
 * 这里锁的是**留痕**这一半：目标只进提示词、不进答案 —— 发送后输入框上方的 chip 立即
 * 清空，消息里若没痕迹，用户既看不到“这轮指定了谁”，也无从核对模型有没有照做
 * （目标段只写进系统提示词时模型仍自行 list_platform_functions 找对象，全程无报错）。
 *
 * 提示词那一半（目标必须落进**回合提示词**而不只是系统提示词）在
 * `tests/test_chat_studio_targets.py` 第 10 节。
 */
import { describe, it, expect } from 'vitest';
import fs from 'node:fs';
import path from 'node:path';
import { render } from '@testing-library/react';
import ChatMessageItem from '../chat/ChatMessageItem';
import { projectMessagesForPersist } from '@/lib/chatStream';

const STORE_SRC = path.resolve(__dirname, '..', '..', 'stores', 'chatStore.ts');

describe('Studio 目标随消息留痕', () => {
  it('chatStore 把本轮目标记进 userMsg（与 skills/scenes/command 同口径）', () => {
    const src = fs.readFileSync(STORE_SRC, 'utf8');
    expect(src).toContain('studioTargets?: { kind: string; id: string | number; name: string }[];');
    expect(src).toContain(
      '...(opts?.studioTargets?.length ? { studioTargets: opts.studioTargets } : {})');
  });

  it('已发出的用户气泡显示「类型展示名：业务名」，裸 id 不当主要展示内容', () => {
    const { container } = render(
      <ChatMessageItem
        idx={0}
        msg={{
          role: 'user',
          content: '这个数据集的默认图表类型是什么',
          studioTargets: [
            { kind: 'dataset', id: 1795601851214052, name: '联耀设备运营 - 报警硬件模块Top8' },
          ],
        }}
      />,
    );
    expect(container.textContent).toContain('数据集：联耀设备运营 - 报警硬件模块Top8');
    // ui-resource-display：id 只允许出现在 title 等次要位置，不得当名称渲染
    expect(container.textContent).not.toContain('1795601851214052');
  });

  it('Studio 的每个能力都要有中文类型名（不得裸显 kind key）', () => {
    const { container } = render(
      <ChatMessageItem
        idx={0}
        msg={{
          role: 'user',
          content: '看看这些',
          studioTargets: [
            { kind: 'ontology_model', id: 1, name: '官网业务本体' },
            { kind: 'ontology_object', id: 'order', name: '订单' },
            { kind: 'dashboard', id: 2, name: '销售看板' },
            { kind: 'dataset', id: 3, name: '数据集A' },
            { kind: 'knowledge_base', id: 4, name: '知识库B' },
            { kind: 'content_article', id: 5, name: '口内扫描精度' },
          ],
        }}
      />,
    );
    const text = container.textContent || '';
    for (const label of ['本体：官网业务本体', '本体对象：订单', '看板：销售看板',
      '数据集：数据集A', '知识库：知识库B', '内容条目：口内扫描精度']) {
      expect(text, `缺少类型展示名: ${label}`).toContain(label);
    }
  });

  it('写回会话的投影不得裁掉目标（刷新后消息里的 chip 还在）', () => {
    // 落库走 meta JSON（服务端 conversation_store.split_message 把 role/content 之外的字段全收进去），
    // 前端投影一旦改成白名单式裁剪，刷新后就看不到“这轮指定了谁”—— 这里把黑名单口径锁住。
    const out = projectMessagesForPersist([
      {
        role: 'user',
        content: '这个数据集的默认图表类型是什么',
        studioTargets: [{ kind: 'dataset', id: 42, name: '数据集A' }],
      },
    ] as any);
    expect(out[0].studioTargets).toEqual([{ kind: 'dataset', id: 42, name: '数据集A' }]);
  });

  it('没指定目标时不渲染空 chip 行', () => {
    const { container } = render(
      <ChatMessageItem idx={0} msg={{ role: 'user', content: '你好' }} />,
    );
    expect(container.textContent).toContain('你好');
    expect(container.textContent).not.toContain('undefined');
  });
});
