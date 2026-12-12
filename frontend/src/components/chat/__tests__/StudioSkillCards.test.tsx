// Studio 主区空态「技能卡片」的契约（用户 2026-12-12 口径）：
// 主区不再铺「系统能力全景」（最左侧菜单已承担同一入口），换成技能卡片，
// 点一张卡 = 把该技能的预制对话模板填进输入框。
//
// 锁五件事：
// 1. 卡面只放**业务名 + 一句短描述**（`intent`）：长 `description` 与预制模板都收进 hover（`title`），
//    不在卡上铺一堆文案（用户口径）；技术名不做主展示内容（ui-resource-display §1）；
// 2. 点一张有模板的卡 → onPick 拿到该技能（由页面填进输入框，组件自己不改输入框）；
// 3. 没配模板的技能**照样列出并写明原因**、不可点（藏起来等于把「没配模板」演成「没这技能」）；
// 4. 候选拉失败显式报错（role=alert），不静默成「没有技能」；
// 5. 加载中 / 空清单各有自己的文案，不互相顶替。
import { fireEvent, render, screen } from '@testing-library/react';
import type { ComponentProps } from 'react';
import { describe, expect, it, vi } from 'vitest';
import StudioSkillCards from '../StudioSkillCards';
import type { SlashSkillOption } from '../SlashCommandMenu';

const SKILLS: SlashSkillOption[] = [
  {
    name: 'system-capability', display_name: '系统能力',
    description: '平台自身能力面的总纲：系统能力本体、元数据管理与本体构建两个子域的归属与分诊……',
    intent: '系统能力',
    starter: '平台有哪些系统能力？「发布一个看板」这件事要分几步走？',
  },
  {
    name: 'ontology-builder', display_name: '本体构建',
    description: '协助用户构建和管理本体模型，包括对象定义、关系建模、属性设计、YAML 导入等',
    intent: '本体建模',
    starter: '帮我把「订单」相关的表建成本体。',
  },
  {
    // 没配 starter 的技能：照样列出、置灰、写原因
    name: 'no-template-skill', display_name: '没模板的技能',
    description: '这个技能还没写预制模板',
    intent: '还没配模板',
    starter: '',
  },
];

const renderCards = (props: Partial<ComponentProps<typeof StudioSkillCards>> = {}) => {
  const onPick = vi.fn();
  render(<StudioSkillCards skills={SKILLS} loading={false} error="" onPick={onPick} {...props} />);
  return { onPick };
};

describe('StudioSkillCards — 空态技能卡片', () => {
  it('卡面只放业务名 + 一句短描述；长说明与模板收进 hover（title）', () => {
    renderCards();

    const card = screen.getByRole('button', { name: /本体构建/ });
    expect(card).toBeInTheDocument();
    expect(screen.getByText('本体建模')).toBeInTheDocument();
    // 长说明与预制模板不占版面（用户口径：别在卡上铺一堆文案），hover 才看得到
    expect(screen.queryByText('协助用户构建和管理本体模型，包括对象定义、关系建模、属性设计、YAML 导入等')).toBeNull();
    expect(screen.queryByText('帮我把「订单」相关的表建成本体。')).toBeNull();
    expect(card).toHaveAttribute('title', '协助用户构建和管理本体模型，包括对象定义、关系建模、属性设计、YAML 导入等');
  });

  it('点一张有模板的卡 → onPick 拿到该技能', () => {
    const { onPick } = renderCards();

    fireEvent.click(screen.getByRole('button', { name: /本体构建/ }));
    expect(onPick).toHaveBeenCalledTimes(1);
    expect(onPick.mock.calls[0][0]).toMatchObject({ name: 'ontology-builder' });
  });

  it('没配模板的技能照样列出、不可点并写明原因（不静默少返）', () => {
    const { onPick } = renderCards();

    const card = screen.getByRole('button', { name: /没模板的技能/ });
    expect(card).toBeDisabled();
    expect(card).toHaveAttribute('title', '该技能暂未配置预制对话模板');
    expect(screen.getByText('该技能暂未配置预制对话模板')).toBeInTheDocument();

    fireEvent.click(card);
    expect(onPick).not.toHaveBeenCalled();
  });

  it('候选拉失败：显式报原因，且不渲染「没有技能」空态', () => {
    renderCards({ skills: [], error: '技能候选加载失败，请重试' });

    expect(screen.getByRole('alert').textContent).toContain('技能候选加载失败，请重试');
    expect(screen.queryByText('当前助手还没有绑定技能')).toBeNull();
  });

  it('加载中 / 空清单各有自己的文案', () => {
    const { unmount } = render(
      <StudioSkillCards skills={[]} loading error="" onPick={vi.fn()} />,
    );
    expect(screen.getByText('正在加载技能…')).toBeInTheDocument();
    expect(screen.queryByText('当前助手还没有绑定技能')).toBeNull();
    unmount();

    render(<StudioSkillCards skills={[]} loading={false} error="" onPick={vi.fn()} />);
    expect(screen.getByText('当前助手还没有绑定技能')).toBeInTheDocument();
  });
});
