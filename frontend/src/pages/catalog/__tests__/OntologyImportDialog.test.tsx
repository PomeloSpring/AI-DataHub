import { cleanup, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from 'vitest';
import OntologyImportDialog from '../OntologyImportDialog';
import client from '@/api/client';
import { toast } from '@/lib/toast';
import type { OntologyModelSummary } from '@/api/ontology';

/**
 * 本体 YAML 导入对话框（三入口 + 预览两段式）。
 *
 * 历史缺陷：旧入口只有一个「服务端目录」文本框 + 一步导入，解析期被丢弃的对象/关系/指标
 * 全部静默消失，人在导入后才发现模型少东西；且目录框没有任何约束，等于把服务端目录读取
 * 权交给了浏览器。
 *
 * 这里锁住：
 *   1. **先预览后导入**：没预览过不允许提交（避免「预览的是 A、导入的是 B」）；
 *   2. **输入一变就作废预览**：改内容/换入口/换目标/换方式后必须重新预览；
 *   3. 六类丢弃项 + 冲突**逐条可见**（不静默丢，no-silent-degradation）；
 *   4. 差异 / 必须显式声明的删除 / 覆盖风险阻断项与提醒项都摆出来；
 *   5. `mode=new`（立即生效）必须显式勾选确认，且不能选已有模型（只允许新建）；
 *   6. 目标模型用选择框按 **name** 选，不手输 id（ui-resource-display §2）；
 *   7. 预览失败必须显式报错，且提交保持禁用（失败不得退化成「直接导入」）。
 */

vi.mock('@/api/client', () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
}));
vi.mock('@/api/ontology', () => ({ ontologyApi: {} }));
vi.mock('@/lib/toast', () => ({
  toast: Object.assign(vi.fn(), {
    success: vi.fn(), info: vi.fn(), warning: vi.fn(), error: vi.fn(), dismiss: vi.fn(),
  }),
}));

const post = client.post as unknown as Mock;
const toastError = toast.error as unknown as Mock;
const onImported = vi.fn();

const MODELS = [
  {
    id: 7, datasource_id: 1, name: '联耀业务本体', kind: 'business', status: 'active',
    object_count: 12, created_by: 'alice', created_at: '', updated_at: '',
  },
] as unknown as OntologyModelSummary[];

const PREVIEW = {
  datasource_id: 1,
  domain: 'test',
  object_count: 2,
  link_count: 1,
  objects: [
    {
      key: 'order', display_name: '订单', primary_table: 't_order',
      property_count: 3, link_count: 1, metric_count: 1, bind_kind: 'table',
    },
    {
      key: 'customer', display_name: '客户', primary_table: 't_cust',
      property_count: 2, link_count: 0, metric_count: 0, bind_kind: 'table',
    },
  ],
  report: {
    conflicts: [],
    dropped_objects: [],
    merged_objects: [],
    unresolved_targets: [{ name: 'belongs', target: '不存在的对象', file: 'a.yaml' }],
    dropped_links: [{ name: 'x', from: '幽灵', to: '订单' }],
    dropped_metrics: [{ name: '幽灵指标', object_type: '幽灵' }],
    deduped_links: [],
  },
  diff: { added: ['customer'], removed: ['gone'], changed: [{ key: 'order', fields: ['properties'] }] },
  required_declarations: {
    object_removals: ['gone'],
    property_removals: { order: ['legacy_col'] },
    link_removals: { order: ['customer / belongs'] },
  },
  overwrite_risk: {
    blocking: ['对象 gone 将被删除'],
    advisory: ['属性 legacy_col 将消失'],
  },
};

const PASTE = 'domain: test\nobject_types:\n  - {name: 订单, api_name: order}\n';

function renderDialog() {
  return render(
    <OntologyImportDialog
      open
      onOpenChange={vi.fn()}
      datasourceId={1}
      models={MODELS}
      onImported={onImported}
    />,
  );
}

/** 切到「粘贴内容」并填入 YAML。 */
async function fillPaste(text = PASTE) {
  await userEvent.click(screen.getByRole('tab', { name: '粘贴内容' }));
  await userEvent.click(screen.getByPlaceholderText(/在此粘贴 Palantir YAML/));
  await userEvent.paste(text);
}

async function runPreview() {
  await userEvent.click(screen.getByRole('button', { name: '预览' }));
  await waitFor(() => expect(post).toHaveBeenCalled());
}

const submitBtn = () => screen.getByRole('button', { name: /导入为草案|立即导入并激活/ });

beforeEach(() => {
  vi.clearAllMocks();
  post.mockImplementation(async (url: string) => {
    if (url.endsWith('/preview')) return { data: PREVIEW };
    return { data: { model_id: 99, object_count: 2, link_count: 1, draft_pending: true } };
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  cleanup();
});

describe('本体 YAML 导入对话框', () => {
  it('三个入口都在：上传文件 / 粘贴内容 / 服务器目录', () => {
    renderDialog();
    expect(screen.getByRole('tab', { name: '上传文件' })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: '粘贴内容' })).toBeInTheDocument();
    expect(screen.getByRole('tab', { name: '服务器目录' })).toBeInTheDocument();
  });

  it('目录入口明确告知白名单口径（不得读宿主机任意目录）', async () => {
    renderDialog();
    await userEvent.click(screen.getByRole('tab', { name: '服务器目录' }));
    expect(screen.getByText('目录只允许仓库 ontology/ 下的子目录')).toBeInTheDocument();
  });

  it('没有输入时预览与提交都不可用', () => {
    renderDialog();
    expect(screen.getByRole('button', { name: '预览' })).toBeDisabled();
    expect(submitBtn()).toBeDisabled();
  });

  it('未预览前禁止导入（预览两段式），并提示先预览', async () => {
    renderDialog();
    await fillPaste();
    expect(screen.getByText('请先预览，确认无误后再导入')).toBeInTheDocument();
    expect(submitBtn()).toBeDisabled();
    expect(post).not.toHaveBeenCalled();
  });

  it('预览后提交可用，请求体带 mode=draft + rebuild_graph=false', async () => {
    renderDialog();
    await fillPaste();
    await runPreview();
    await waitFor(() => expect(submitBtn()).not.toBeDisabled());

    expect(post).toHaveBeenCalledWith(
      '/catalog/ontology/import-yaml/preview',
      expect.objectContaining({ datasource_id: 1, model_id: 0, content: PASTE }),
    );

    await userEvent.click(submitBtn());
    await waitFor(() => expect(onImported).toHaveBeenCalledWith(99));
    expect(post).toHaveBeenCalledWith(
      '/catalog/ontology/import-yaml',
      expect.objectContaining({ mode: 'draft', model_id: 0, rebuild_graph: false }),
    );
  });

  it('输入一变就作废预览：改内容后必须重新预览', async () => {
    renderDialog();
    await fillPaste();
    await runPreview();
    await waitFor(() => expect(submitBtn()).not.toBeDisabled());

    await userEvent.click(screen.getByPlaceholderText(/在此粘贴 Palantir YAML/));
    await userEvent.type(screen.getByPlaceholderText(/在此粘贴 Palantir YAML/), '# 追加');
    await waitFor(() => expect(submitBtn()).toBeDisabled());
  });

  it('六类丢弃项逐条可见（不静默丢）', async () => {
    renderDialog();
    await fillPaste();
    await runPreview();

    expect(await screen.findByText('被丢弃或合并的条目（导入不会静默丢，请逐条确认）')).toBeInTheDocument();
    expect(screen.getByText('未解析的关系目标')).toBeInTheDocument();
    expect(screen.getByText('被丢弃的关系')).toBeInTheDocument();
    expect(screen.getByText('被丢弃的指标')).toBeInTheDocument();
    // 明细里的业务名必须渲染出来，不能只给个计数
    expect(screen.getByText(/不存在的对象/)).toBeInTheDocument();
    expect(screen.getByText(/幽灵指标/)).toBeInTheDocument();
  });

  it('解析结果、差异、必须声明的删除与覆盖风险都摆出来', async () => {
    renderDialog();
    await fillPaste();
    await runPreview();

    expect(await screen.findByText('解析结果：2 个对象 / 1 条关系')).toBeInTheDocument();
    expect(screen.getByText('订单')).toBeInTheDocument();
    expect(screen.getByText('与目标模型的差异')).toBeInTheDocument();
    expect(screen.getByText(/新增对象：customer/)).toBeInTheDocument();
    expect(screen.getByText(/将消失的对象：gone/)).toBeInTheDocument();
    expect(screen.getByText('必须显式声明的删除（否则发布会被阻断）')).toBeInTheDocument();
    expect(screen.getByText(/属性删除：order: legacy_col/)).toBeInTheDocument();
    expect(screen.getByText('覆盖风险：阻断项')).toBeInTheDocument();
    expect(screen.getByText('对象 gone 将被删除')).toBeInTheDocument();
    expect(screen.getByText('覆盖风险：提醒项')).toBeInTheDocument();
  });

  it('目标模型按 name 选择，不手输 id', async () => {
    renderDialog();
    await userEvent.click(screen.getByRole('combobox'));
    expect(await screen.findByText('联耀业务本体')).toBeInTheDocument();
    expect(screen.queryByPlaceholderText(/输入.*ID/)).toBeNull();
  });

  it('选中已有模型后预览带 model_id，提交覆盖该模型草案', async () => {
    renderDialog();
    await userEvent.click(screen.getByRole('combobox'));
    await userEvent.click(await screen.findByText('联耀业务本体'));
    await fillPaste();
    await runPreview();

    expect(post).toHaveBeenCalledWith(
      '/catalog/ontology/import-yaml/preview',
      expect.objectContaining({ model_id: 7 }),
    );
    await userEvent.click(submitBtn());
    await waitFor(() => expect(onImported).toHaveBeenCalled());
    expect(post).toHaveBeenCalledWith(
      '/catalog/ontology/import-yaml',
      expect.objectContaining({ mode: 'draft', model_id: 7 }),
    );
  });

  it('mode=new 必须重新预览 + 勾选确认才可提交，且不能选已有模型', async () => {
    renderDialog();
    await fillPaste();
    await runPreview();
    await waitFor(() => expect(submitBtn()).not.toBeDisabled());

    await userEvent.click(screen.getByRole('radio', { name: /新建并立即生效/ }));
    // 切到立即生效：目标模型被强制回「新建草案模型」并禁用，预览同时作废（model_id 变了）
    expect(screen.getByRole('combobox')).toBeDisabled();
    await waitFor(() => expect(submitBtn()).toBeDisabled());

    await runPreview();
    // 预览过了但未勾选知晓 → 仍不可提交
    await waitFor(() => expect(screen.getByRole('switch')).toBeInTheDocument());
    expect(submitBtn()).toBeDisabled();

    await userEvent.click(screen.getByRole('switch'));
    await waitFor(() => expect(submitBtn()).not.toBeDisabled());
    await userEvent.click(submitBtn());
    await waitFor(() => expect(onImported).toHaveBeenCalled());
    expect(post).toHaveBeenCalledWith(
      '/catalog/ontology/import-yaml',
      expect.objectContaining({ mode: 'new', model_id: 0, rebuild_graph: true }),
    );
  });

  it('预览失败必须显式报错，且不得退化成「直接导入」', async () => {
    post.mockImplementation(async (url: string) => {
      if (url.endsWith('/preview')) {
        throw {
          response: {
            data: { detail: { message: 'dir 只允许仓库 ontology/ 下的子目录', report: {} } },
          },
        };
      }
      return { data: { model_id: 99 } };
    });
    renderDialog();
    await fillPaste();
    await runPreview();

    await waitFor(() => expect(toastError).toHaveBeenCalledWith('dir 只允许仓库 ontology/ 下的子目录'));
    expect(submitBtn()).toBeDisabled();
  });
});
