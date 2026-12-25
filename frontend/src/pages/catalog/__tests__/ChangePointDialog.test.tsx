import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from 'vitest';
import ChangePointDialog from '../ChangePointDialog';
import { ontologyApi } from '@/api/ontology';
import { invalidateExternalObjects } from '@/hooks/useExternalObjects';
import { toast } from '@/lib/toast';

/**
 * 变更点提交对话框（对象级 / 文档级局部合并，只落草案）。
 *
 * 这里锁住的是「局部合并通道不能悄悄变成整份覆盖，也不能悄悄骗人」：
 *   1. 读片段拿到的 `fingerprint` **原样回传**（对象级乐观锁的唯一凭据）；
 *   2. 未改动的已有属性/关系**不进 patch**（否则服务端会给存量属性凭空补 name，
 *      在草案差异里造出假 delta）；
 *   3. 已有属性/关系的身份字段只读（改名 = 新增一条并留下旧的，不是修改）；
 *   4. 删除必须显式标记 → `remove_properties` / `remove_links`（发布护栏靠它区分点名删除）；
 *   5. 别名只追加，页面必须照实说（服务端取并集，删不掉的输入框 = 假成功）；
 *   6. 409 冲突只拒该对象：给「载入最新内容」重试，且**不得**同时报「已写入草案」；
 *   7. `warnings` / `destructive` 与 `mode=unchanged` 必须上屏（no-silent-degradation）；
 *   8. 物理列有候选用选择框、无候选显式给原因（ui-resource-display §2 例外②）；
 *   9. 系统本体 / 无 ontology:save 不给可点的提交入口。
 */

vi.mock('@/api/ontology', () => ({
  ontologyApi: {
    objectFragment: vi.fn(),
    objectColumns: vi.fn(),
    patchObject: vi.fn(),
    patchScalars: vi.fn(),
    getDraftContent: vi.fn(),
    // 跨系统关系的目标候选（其他生效模型对象）：与建模体检同源
    externalObjects: vi.fn(),
  },
}));
vi.mock('@/lib/toast', () => ({
  toast: Object.assign(vi.fn(), {
    success: vi.fn(), info: vi.fn(), warning: vi.fn(), error: vi.fn(), dismiss: vi.fn(),
  }),
}));

const fragment = ontologyApi.objectFragment as unknown as Mock;
const objectColumns = ontologyApi.objectColumns as unknown as Mock;
const patchObject = ontologyApi.patchObject as unknown as Mock;
const patchScalars = ontologyApi.patchScalars as unknown as Mock;
const getDraftContent = ontologyApi.getDraftContent as unknown as Mock;
const externalObjects = ontologyApi.externalObjects as unknown as Mock;
const toastError = toast.error as unknown as Mock;
const onSubmitted = vi.fn();

const OBJECTS = [
  { key: 'order', display_name: '订单' },
  { key: 'customer', display_name: '客户' },
];

const FRAGMENT = {
  model_id: 7,
  object_key: 'order',
  source: 'active',
  has_draft: false,
  object: {
    key: 'order',
    display_name: '订单',
    description: '订单主对象',
    primary_table: 't_order',
    aliases: ['单据'],
    properties: [{ name: '订单号', column: 'order_no', type: 'string' }],
    links: [{ type: 'belongs', target: 'customer', join: 't_order.cust_id = t_cust.id' }],
  },
  fingerprint: 'fp-123',
  counts: { properties: 1, links: 1, metrics: 0 },
};

const COLUMNS = {
  object_key: 'order',
  table: 't_order',
  bind_kind: 'table',
  dataset_ref: '',
  columns: [
    { name: 'order_no', type: 'varchar', comment: '订单号' },
    { name: 'cust_id', type: 'bigint', comment: '客户ID' },
  ],
  note: '',
};

const DOC = {
  id: 7, name: '联耀业务本体', status: 'active', has_draft: false,
  draft_json_content: '',
  effective_json_content: JSON.stringify({
    domain: '零售', description: '文档说明', sources: ['ERP'], objects: [],
  }),
};

const UPDATED = {
  mode: 'updated', key: 'order', model_id: 7,
  changed_fields: ['display_name'],
  properties_added: [], properties_column_resolved: [], properties_modified: [],
  properties_removed: [], links_added: [], links_updated: [], links_removed: [],
  links_join_derived: [], kept_properties: 1, kept_links: 1,
  draft_pending: true, warnings: [], destructive: false,
  note: '对象已局部合并进草案（未生效）',
};

function renderDialog(overrides: Partial<React.ComponentProps<typeof ChangePointDialog>> = {}) {
  return render(
    <ChangePointDialog
      open
      onOpenChange={vi.fn()}
      modelId={7}
      modelKind="business"
      canEdit
      objects={OBJECTS}
      onSubmitted={onSubmitted}
      {...overrides}
    />,
  );
}

const submitBtn = () => screen.getByRole('button', { name: /提交到草案|提交中…/ });
const propNameInputs = () => screen.getAllByLabelText('属性名');

beforeEach(() => {
  vi.clearAllMocks();
  // 模块级 TTL 缓存会跨用例复用（同 modelId=7），逐例作废并默认给空清单
  invalidateExternalObjects(7);
  externalObjects.mockResolvedValue({ data: { items: [], note: '' } });
  fragment.mockResolvedValue({ data: FRAGMENT });
  objectColumns.mockResolvedValue({ data: COLUMNS });
  getDraftContent.mockResolvedValue({ data: DOC });
  patchObject.mockResolvedValue({ data: UPDATED });
  patchScalars.mockResolvedValue({
    data: {
      mode: 'updated', model_id: 7, changed_fields: ['domain'],
      draft_pending: true, warnings: [], destructive: false, note: '',
    },
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  cleanup();
});

describe('变更点提交对话框', () => {
  it('载入片段后展示对象标量/属性/关系，目标对象按业务名显示', async () => {
    renderDialog();
    expect(await screen.findByDisplayValue('订单')).toBeInTheDocument();
    expect(screen.getByDisplayValue('t_order')).toBeInTheDocument();
    expect(screen.getByDisplayValue('订单号')).toBeInTheDocument();
    // 关系的目标对象必须显示业务名，不是裸 key（ui-resource-display §1）
    const linkRow = screen.getByLabelText('关系类型').closest('div');
    expect(linkRow).toHaveTextContent('客户');
    expect(linkRow).not.toHaveTextContent('customer');
    // 不得出现任何要求手输内部 id 的输入位
    expect(screen.queryByPlaceholderText(/输入.*ID/)).toBeNull();
  });

  it('已有属性/关系的身份字段只读（改名等于新增一条并留下旧的）', async () => {
    renderDialog();
    await screen.findByDisplayValue('订单号');
    expect(propNameInputs()[0]).toHaveAttribute('readonly');
    expect(screen.getByLabelText('关系类型')).toHaveAttribute('readonly');
  });

  it('提交时原样回传读到的指纹，且未改动的属性不进 patch', async () => {
    renderDialog();
    await screen.findByDisplayValue('订单');
    const nameInput = screen.getByLabelText('显示名');
    await userEvent.clear(nameInput);
    await userEvent.type(nameInput, '订单V2');
    await userEvent.click(submitBtn());

    await waitFor(() => expect(patchObject).toHaveBeenCalled());
    const body = patchObject.mock.calls[0][2];
    expect(body.base_object_fingerprint).toBe('fp-123');
    expect(body.patch).toMatchObject({ display_name: '订单V2' });
    expect(body.patch.properties).toBeUndefined();
    expect(body.patch.links).toBeUndefined();
    await waitFor(() => expect(onSubmitted).toHaveBeenCalled());
  });

  it('点名删除属性 → remove_properties（服务端据此写 _declared_removals）', async () => {
    renderDialog();
    await screen.findByDisplayValue('订单号');
    // 属性行在前、关系行在后：只点属性那一行的「删除」
    await userEvent.click(screen.getAllByRole('button', { name: '删除' })[0]);
    await userEvent.click(submitBtn());

    await waitFor(() => expect(patchObject).toHaveBeenCalled());
    expect(patchObject.mock.calls[0][2].remove_properties).toEqual(['订单号']);
    expect(patchObject.mock.calls[0][2].remove_links).toBeUndefined();
  });

  it('新增属性：物理列用列元数据候选选择框', async () => {
    renderDialog();
    await screen.findByDisplayValue('订单号');
    await userEvent.click(screen.getByRole('button', { name: '新增属性' }));

    const names = propNameInputs();
    await userEvent.type(names[names.length - 1], '客户ID');
    const colTriggers = screen.getAllByLabelText('物理列');
    await userEvent.click(colTriggers[colTriggers.length - 1]);
    await userEvent.click(await screen.findByText('客户ID（cust_id）'));
    await userEvent.click(submitBtn());

    await waitFor(() => expect(patchObject).toHaveBeenCalled());
    expect(patchObject.mock.calls[0][2].patch.properties).toEqual([
      { name: '客户ID', column: 'cust_id' },
    ]);
  });

  it('列元数据拿不到候选时显式给原因，并退回自由输入', async () => {
    objectColumns.mockResolvedValue({
      data: { ...COLUMNS, columns: [], note: '该表列元数据未同步，无法枚举候选列' },
    });
    renderDialog();
    expect(await screen.findByText('该表列元数据未同步，无法枚举候选列')).toBeInTheDocument();
    // 退回自由输入而不是空白选择框（例外②：无清单可枚举，且原因已上屏）
    expect(screen.getByLabelText('物理列')).toBeInTheDocument();
  });

  it('别名只追加：页面照实说明，提交只在有输入时带 aliases', async () => {
    renderDialog();
    await screen.findByDisplayValue('订单');
    expect(screen.getByText('本通道只追加别名；删除别名请到对象编辑面板整份提交')).toBeInTheDocument();
    // 已有别名以业务名可见
    expect(screen.getByText('单据')).toBeInTheDocument();

    await userEvent.type(screen.getByLabelText('追加别名（逗号分隔）'), '新别名, 另一别名');
    await userEvent.click(submitBtn());
    await waitFor(() => expect(patchObject).toHaveBeenCalled());
    expect(patchObject.mock.calls[0][2].patch.aliases).toEqual(['新别名', '另一别名']);
  });

  it('409 冲突：只拒该对象，给「载入最新内容」重试，且不得谎报已写入', async () => {
    patchObject.mockRejectedValue({
      response: {
        status: 409,
        data: {
          detail: {
            message: '对象「order」在提交期间已被他人改动',
            object_key: 'order',
            current_fingerprint: 'fp-999',
            latest: { key: 'order', display_name: '订单（他人改过）' },
          },
        },
      },
    });
    renderDialog();
    await screen.findByDisplayValue('订单');
    const nameInput = screen.getByLabelText('显示名');
    await userEvent.clear(nameInput);
    await userEvent.type(nameInput, '订单V2');
    await userEvent.click(submitBtn());

    expect(await screen.findByText('该对象已被他人改动')).toBeInTheDocument();
    expect(toastError).toHaveBeenCalled();
    expect(screen.queryByText('已写入草案')).toBeNull();
    expect(onSubmitted).not.toHaveBeenCalled();

    // 重试入口：重新读片段（拿最新内容与新指纹），而不是让用户卡死在冲突上
    const before = fragment.mock.calls.length;
    await userEvent.click(screen.getByRole('button', { name: '载入最新内容' }));
    await waitFor(() => expect(fragment.mock.calls.length).toBeGreaterThan(before));
  });

  it('提交回执的 destructive / warnings 必须上屏', async () => {
    patchObject.mockResolvedValue({
      data: {
        ...UPDATED,
        destructive: true,
        warnings: ['关系「belongs→customer」未生成单跳 join（无从推导关联键）'],
      },
    });
    renderDialog();
    await screen.findByDisplayValue('订单');
    const nameInput = screen.getByLabelText('显示名');
    await userEvent.clear(nameInput);
    await userEvent.type(nameInput, '订单V2');
    await userEvent.click(submitBtn());

    expect(await screen.findByText('发布前请注意')).toBeInTheDocument();
    expect(screen.getByText('本次提交会造成已有定义丢失，发布会被阻断')).toBeInTheDocument();
    expect(screen.getByText(/未生成单跳 join/)).toBeInTheDocument();
  });

  it('mode=unchanged 必须说清「未写入草案」，不能显示成功假象', async () => {
    patchObject.mockResolvedValue({
      data: { ...UPDATED, mode: 'unchanged', changed_fields: [], note: '' },
    });
    renderDialog();
    await screen.findByDisplayValue('订单');
    const nameInput = screen.getByLabelText('显示名');
    await userEvent.clear(nameInput);
    await userEvent.type(nameInput, '订单V2');
    await userEvent.click(submitBtn());

    expect(await screen.findByText('提交的内容与当前一致，未写入草案')).toBeInTheDocument();
    expect(screen.queryByText('已写入草案')).toBeNull();
  });

  it('系统能力本体不给提交入口，并说明原因', async () => {
    renderDialog({ modelKind: 'system' });
    expect(await screen.findByText('系统能力本体由平台版本发布维护，不可在此提交变更点')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /提交到草案/ })).toBeNull();
    expect(patchObject).not.toHaveBeenCalled();
  });

  it('无 ontology:save 时不渲染任何可点入口（不造点了必 403 的死按钮）', () => {
    const { container } = renderDialog({ canEdit: false });
    expect(container).toBeEmptyDOMElement();
  });

  it('文档信息页签：只提交改过的顶层标量', async () => {
    renderDialog();
    await userEvent.click(await screen.findByRole('tab', { name: '文档信息' }));
    const domain = await screen.findByLabelText('业务领域');
    expect(domain).toHaveValue('零售');
    await userEvent.clear(domain);
    await userEvent.type(domain, '新领域');
    await userEvent.click(submitBtn());

    await waitFor(() => expect(patchScalars).toHaveBeenCalledWith(7, { domain: '新领域' }));
  });

  /** 模型改名入口：name 进同一变更点提交（未改字段不提交），名称取自服务端回的名称 */
  it('文档信息页签：改名随变更点提交，未改字段不进 patch', async () => {
    renderDialog();
    await userEvent.click(await screen.findByRole('tab', { name: '文档信息' }));
    const nameInput = await screen.findByLabelText('模型名称');
    await waitFor(() => expect(nameInput).toHaveValue('联耀业务本体'));
    await userEvent.clear(nameInput);
    await userEvent.type(nameInput, '联耀业务本体V2');
    await userEvent.click(submitBtn());

    await waitFor(() => expect(patchScalars).toHaveBeenCalledWith(7, { name: '联耀业务本体V2' }));
  });

  /**
   * 跨系统关系（两个系统各建一个业务模型、不合并）：target 属其他生效模型时
   * 必须显示「业务名（模型名）」而不退回裸 key（ui-resource-display §1），
   * 并且**不推导 join_on**（服务端推不出对侧表的列，提交了也只会落一条“未生成 join”告警 = 假成功）。
   */
  it('跨系统关系目标显示业务名与模型名，提交不带 join_on', async () => {
    externalObjects.mockResolvedValue({ data: { items: [
      { key: 'case_order', display_name: '案例订单', model_id: 9, model_name: '订单系统本体', model_count: 1 },
    ], note: '' } });
    fragment.mockResolvedValue({ data: {
      ...FRAGMENT,
      object: {
        ...FRAGMENT.object,
        links: [{ type: 'references', target: 'case_order', join_on: '订单编号', description: '旧说明' }],
      },
    } });
    renderDialog();

    const desc = await screen.findByLabelText('关系说明');
    const linkRow = within(desc.closest('div') as HTMLElement);
    expect(linkRow.getByText('案例订单（订单系统本体）')).toBeTruthy();
    expect(linkRow.queryByText('case_order')).toBeNull();

    await userEvent.clear(desc);
    await userEvent.type(desc, '衔接键＝订单编号，先取清单再到对侧系统按编号过滤');
    await userEvent.click(submitBtn());
    await waitFor(() => expect(patchObject).toHaveBeenCalled());
    expect(patchObject.mock.calls[0][2].patch.links).toEqual([{
      type: 'references', target: 'case_order',
      description: '衔接键＝订单编号，先取清单再到对侧系统按编号过滤',
    }]);
  });

  it('未改动的已有关系不进 patch（不给存量关系造说明字段的假 delta）', async () => {
    externalObjects.mockResolvedValue({ data: { items: [
      { key: 'customer', display_name: '客户', model_id: 9, model_name: 'CRM 本体', model_count: 1 },
    ], note: '' } });
    renderDialog();
    await screen.findByLabelText('关系说明');
    const nameInput = screen.getByLabelText('显示名');
    await userEvent.clear(nameInput);
    await userEvent.type(nameInput, '订单V2');
    await userEvent.click(submitBtn());

    await waitFor(() => expect(patchObject).toHaveBeenCalled());
    expect(patchObject.mock.calls[0][2].patch.links).toBeUndefined();
  });

  /** 清单读不到时必须上屏：否则用户会以为“系统没给跨系统选项”而去手输 key */
  it('跨系统清单读不到时显式提示并可重试', async () => {
    externalObjects.mockRejectedValue(new Error('boom'));
    renderDialog();
    expect(await screen.findByText(/跨系统对象清单读取失败/)).toBeTruthy();
    const before = externalObjects.mock.calls.length;
    await userEvent.click(screen.getByRole('button', { name: '重试' }));
    await waitFor(() => expect(externalObjects.mock.calls.length).toBeGreaterThan(before));
  });
});
