import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import CanonicalDocPanel from '../CanonicalDocPanel';
import client from '@/api/client';
import { ontologyApi } from '@/api/ontology';
import { toast } from '@/lib/toast';

vi.mock('@/api/client', () => ({ default: { get: vi.fn(), post: vi.fn() } }));
vi.mock('@/api/ontology', () => ({ ontologyApi: { docView: vi.fn(), objectFragment: vi.fn() } }));
// toast 走 sonner（无 Toaster 时不渲染 DOM），断言提示文案必须自己接住
vi.mock('@/lib/toast', () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

/**
 * 本体 canonical 文档面板回归。
 *
 * 用户原话：「不要弹窗，用图中的方式」——面板必须是右侧整屏分栏（左侧留上下文），不是居中 Dialog；
 * 文档投影是服务端拼的（慢），服务端已做失效缓存，面板要如实显示「缓存」；
 * 第 4 档 SPARQL 打的是同一份事实源的 RDF 投影，本面板只读（写语句必须显式拦下，不能静默发出去）。
 */
const docView = ontologyApi.docView as unknown as ReturnType<typeof vi.fn>;
const objectFragment = ontologyApi.objectFragment as unknown as ReturnType<typeof vi.fn>;
const post = (client as unknown as { post: ReturnType<typeof vi.fn> }).post;
const toastError = toast.error as unknown as ReturnType<typeof vi.fn>;

const BASE = {
  open: true,
  onOpenChange: vi.fn(),
  modelId: 1789467214865307,
  modelName: '联耀业务本体',
  modelKind: 'business',
  liveVersion: '18',
  draftCount: 3,
  objectOptions: [{ key: 'case', name: '案例' }],
};

beforeEach(() => {
  docView.mockReset();
  objectFragment.mockReset();
  post.mockReset();
  toastError.mockReset();
  docView.mockResolvedValue({ data: { text: '{\n  "objects": []\n}', cached: false } });
  objectFragment.mockResolvedValue({
    data: {
      object_key: 'case', source: 'active', has_draft: false,
      object: { key: 'case', display_name: '案例', properties: [{ name: '案件号' }] },
      fingerprint: '9fe1f3f54f617e5fcaba2fb996b29327', counts: { properties: 1 },
      // 正文由服务端按 as 投影（前端不再自己 JSON.stringify，否则 yaml/md 档拿不到正文）
      text: '{\n  "display_name": "案例"\n}',
      hydrated: false,
      class_iri_full: 'http://ai-datahub.org/ontology/obj:case',
    },
  });
});
afterEach(cleanup);

describe('CanonicalDocPanel（右侧分栏，不弹窗）', () => {
  it('渲染右侧面板：无 dialog 角色，头部事实源/版本/草案分段齐全', async () => {
    render(<CanonicalDocPanel {...BASE} />);
    // 不得是居中弹窗
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByText('canonical 文档')).toBeInTheDocument();
    expect(screen.getByText('只读')).toBeInTheDocument();
    expect(screen.getByText('生效版 v18')).toBeInTheDocument();
    expect(screen.getByText('草案 · 3 项')).toBeInTheDocument();
    await waitFor(() => expect(docView).toHaveBeenCalledWith(1789467214865307, 'json', 'internal'));
  });

  it('切档只拉对应格式，命中服务端缓存时如实显示「缓存」', async () => {
    docView.mockImplementation(async (_id: number, as: string) => ({
      data: { text: 'a: 1', cached: as === 'yaml' },
    }));
    render(<CanonicalDocPanel {...BASE} />);
    await waitFor(() => expect(docView).toHaveBeenCalledWith(1789467214865307, 'json', 'internal'));
    await userEvent.click(screen.getByRole('button', { name: 'YAML' }));
    await waitFor(() => expect(docView).toHaveBeenCalledWith(1789467214865307, 'yaml', 'internal'));
    expect(await screen.findByText('缓存')).toBeInTheDocument();
  });

  it('文档取不到时显式报错并给重试（不显示空白正文假装空文档）', async () => {
    docView.mockRejectedValue({ response: { data: { detail: '模型不存在' } } });
    render(<CanonicalDocPanel {...BASE} />);
    expect(await screen.findByText(/模型不存在/)).toBeInTheDocument();
  });

  /**
   * 历史缺陷：面板就地渲染在调用方的 `space-y-4` 容器里，Tailwind 的
   * `> :not([hidden]) ~ :not([hidden]) { margin-top: 1rem }` 对 position:fixed 依然生效，
   * 面板被整体下移 16px、顶部露出底层（用户反馈「没覆盖全页面，顶上有空隙」）。
   * 修法是 portal 到 body；这里锁住「面板不再是调用方容器的后代」。
   */
  it('面板 portal 到 body：父容器 space-y-4 的 margin 落不到 fixed 面板上', () => {
    const { container } = render(
      <div className="space-y-4">
        <div>画布</div>
        <CanonicalDocPanel {...BASE} />
      </div>
    );
    const panel = screen.getByTestId('canonical-doc-panel');
    expect(panel.parentElement).toBe(document.body);
    expect(container.contains(panel)).toBe(false);
  });
});

describe('CanonicalDocPanel · SPARQL 档（同一事实源的图投影）', () => {
  it('只读校验拦住写语句：不发请求，显式说明去哪儿执行', async () => {
    render(<CanonicalDocPanel {...BASE} />);
    await userEvent.click(screen.getByRole('button', { name: 'SPARQL 查询' }));
    fireEvent.change(screen.getByPlaceholderText('输入SPARQL查询语句...'), {
      target: { value: 'DELETE WHERE { ?s ?p ?o }' },
    });
    await userEvent.click(screen.getByRole('button', { name: /执行查询/ }));
    expect(post).not.toHaveBeenCalled();
    expect(screen.getByText(/本面板只读/)).toBeInTheDocument();
  });

  it('示例查询打到模型所在命名图（business→ds:0）并渲染结果表', async () => {
    post.mockResolvedValue({ data: { records: [{ obj: 'obj:case', name: '案例' }], count: 1 } });
    render(<CanonicalDocPanel {...BASE} />);
    await userEvent.click(screen.getByRole('button', { name: 'SPARQL 查询' }));
    await userEvent.click(screen.getByRole('button', { name: '列出业务对象' }));
    await userEvent.click(screen.getByRole('button', { name: /执行查询/ }));
    await waitFor(() => expect(post).toHaveBeenCalledWith('/graph/query', {
      query: expect.stringContaining('GRAPH <http://ai-datahub.org/ontology/ds:0>'),
    }));
    expect(await screen.findByText('obj:case')).toBeInTheDocument();
    expect(screen.getByText('结果条数：1')).toBeInTheDocument();
  });

  it('查询失败显式回错（含服务端原因），不显示空结果表', async () => {
    post.mockRejectedValue({ response: { data: { detail: 'Oxigraph 不可达' } } });
    render(<CanonicalDocPanel {...BASE} />);
    await userEvent.click(screen.getByRole('button', { name: 'SPARQL 查询' }));
    fireEvent.change(screen.getByPlaceholderText('输入SPARQL查询语句...'), {
      target: { value: 'SELECT * WHERE { ?s ?p ?o } LIMIT 1' },
    });
    await userEvent.click(screen.getByRole('button', { name: /执行查询/ }));
    expect(await screen.findByText(/Oxigraph 不可达/)).toBeInTheDocument();
    expect(screen.queryByText(/结果条数/)).toBeNull();
  });
});

/**
 * 单对象档 + 口径 + 导出（本轮新增）。
 *
 * 关键口径：单对象档读的是 `GET /models/{id}/objects/{key}`，与整份投影**不同源** ——
 * ① 有草案时读的是草案（source=draft），整份档只读生效版；
 * ② 片段是对象定义原文，未 hydrate 字典口径。两者必须在界面上标出来，不得静默。
 * 导出是纯前端落盘（Blob + a[download]），不新增端点/权限码；失败必须显式提示。
 */
describe('CanonicalDocPanel · 单对象档 / 口径 / 导出', () => {
  it('单对象档：未选对象显式空态；选中后读片段并标来源/指纹/口径；三档 + SPARQL 都可用', async () => {
    render(<CanonicalDocPanel {...BASE} />);
    await userEvent.click(screen.getByRole('button', { name: '单个对象' }));
    // 未选对象：不自动选第一个（那会让用户以为看到的就是他要的那个）
    expect(screen.getAllByText('选择对象').length).toBeGreaterThan(0);
    expect(objectFragment).not.toHaveBeenCalled();

    await userEvent.selectOptions(screen.getByRole('combobox'), 'case');
    // 档位也是投影维度：请求必须带 as（json/yaml = 原文、md = hydrate 后）
    await waitFor(() => expect(objectFragment).toHaveBeenCalledWith(1789467214865307, 'case', 'json'));
    expect(await screen.findByText(/"display_name": "案例"/)).toBeInTheDocument();
    expect(screen.getByText('来源：生效版')).toBeInTheDocument();
    expect(screen.getByText('对象定义原文 · 未 hydrate 字典口径')).toBeInTheDocument();
    expect(screen.getByText('指纹 9fe1f3f54f61')).toBeInTheDocument();
    // 三档都可用：单对象的 YAML/MD 由服务端投影，不是只有 JSON
    expect(screen.getByRole('button', { name: 'YAML' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'MD 预览' })).toBeEnabled();
    // SPARQL 档可用，但只跑按 class_iri 生成的固定查询（锁范围），不给自由文本框
    expect(screen.getByRole('button', { name: 'SPARQL 查询' })).toBeInTheDocument();
  });

  it('单对象档按档位分别投影：YAML/MD 各发一次；md 档口径标注换成「已 hydrate」', async () => {
    objectFragment.mockImplementation(async (_id: number, _key: string, as: string) => ({
      data: {
        object_key: 'case', source: 'active', has_draft: false,
        object: { key: 'case' }, fingerprint: 'abc123def456', counts: {},
        text: `body-${as}`, hydrated: as === 'md',
        class_iri_full: 'http://ai-datahub.org/ontology/obj:case',
      },
    }));
    render(<CanonicalDocPanel {...BASE} />);
    await userEvent.click(screen.getByRole('button', { name: '单个对象' }));
    await userEvent.selectOptions(screen.getByRole('combobox'), 'case');
    expect(await screen.findByText('body-json')).toBeInTheDocument();
    expect(screen.getByText('对象定义原文 · 未 hydrate 字典口径')).toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: 'YAML' }));
    expect(await screen.findByText('body-yaml')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'MD 预览' }));
    expect(await screen.findByText('body-md')).toBeInTheDocument();
    // md 档服务端先 hydrate 再渲染：标注必须换掉，不能继续说「未 hydrate」（那是错的口径）
    expect(screen.getByText('已 hydrate 字典口径（与整份 MD 同源）')).toBeInTheDocument();

    // 切回 JSON：档位维度独立缓存，不重发也不拿 md 正文充数
    await userEvent.click(screen.getByRole('button', { name: 'JSON' }));
    expect(await screen.findByText('body-json')).toBeInTheDocument();
    expect(objectFragment).toHaveBeenCalledTimes(3);
  });

  it('单对象档 SPARQL 锁范围：只跑按 class_iri 生成的固定查询，不给自由文本框', async () => {
    post.mockResolvedValue({ data: { records: [{ dir: 'out', p: 'hasMetric' }], count: 1 } });
    render(<CanonicalDocPanel {...BASE} />);
    await userEvent.click(screen.getByRole('button', { name: '单个对象' }));
    await userEvent.selectOptions(screen.getByRole('combobox'), 'case');
    await screen.findByText(/"display_name": "案例"/);
    await userEvent.click(screen.getByRole('button', { name: 'SPARQL 查询' }));
    // 不给自由文本框：改写就可能越出对象边界
    expect(screen.queryByPlaceholderText('输入SPARQL查询语句...')).toBeNull();
    // 固定查询用后端给的绝对 IRI 包 <>，不自己声明 PREFIX（前缀串是第二份真值源）
    expect(screen.getByText(/<http:\/\/ai-datahub\.org\/ontology\/obj:case>/)).toBeInTheDocument();

    await userEvent.click(screen.getByRole('button', { name: /执行查询/ }));
    await waitFor(() => expect(post).toHaveBeenCalled());
    const sent = (post.mock.calls[0] as any[])[1].query as string;
    expect(sent).toContain('<http://ai-datahub.org/ontology/obj:case>');
    expect(sent).toContain('UNION');   // 出边 + 入边两路
  });

  it('单对象片段读的是草案时如实标「来源：草案」（不拿生效版冒充）', async () => {
    objectFragment.mockResolvedValue({
      data: { object_key: 'case', source: 'draft', has_draft: true,
        object: { key: 'case' }, fingerprint: 'abc123def456', counts: {} },
    });
    render(<CanonicalDocPanel {...BASE} />);
    await userEvent.click(screen.getByRole('button', { name: '单个对象' }));
    await userEvent.selectOptions(screen.getByRole('combobox'), 'case');
    expect(await screen.findByText('来源：草案')).toBeInTheDocument();
  });

  it('单对象片段取不到时显式报错并可重试（不显示空白对象）', async () => {
    objectFragment.mockRejectedValue({ response: { data: { detail: '对象不存在' } } });
    render(<CanonicalDocPanel {...BASE} />);
    await userEvent.click(screen.getByRole('button', { name: '单个对象' }));
    await userEvent.selectOptions(screen.getByRole('combobox'), 'case');
    expect(await screen.findByText(/对象不存在/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '重试' })).toBeInTheDocument();
  });

  it('口径切 Palantir：docView 传 format=palantir，且与 internal 分开缓存（不拿上一口径正文充数）', async () => {
    docView.mockImplementation(async (_id: number, _as: string, format: string) => ({
      data: { text: format === 'palantir' ? 'palantir-body' : 'internal-body', cached: false },
    }));
    render(<CanonicalDocPanel {...BASE} />);
    expect(await screen.findByText('internal-body')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Palantir 视图' }));
    await waitFor(() => expect(docView).toHaveBeenCalledWith(1789467214865307, 'json', 'palantir'));
    expect(await screen.findByText('palantir-body')).toBeInTheDocument();
    // 切回内部口径：命中前端缓存，不再发请求（口径维度独立缓存）
    await userEvent.click(screen.getByRole('button', { name: '内部口径' }));
    expect(await screen.findByText('internal-body')).toBeInTheDocument();
    expect(docView).toHaveBeenCalledTimes(2);
  });

  it('下载：把当前档位全文落成文件，文件名带模型名/范围/口径/时间', async () => {
    const createUrl = vi.fn((_blob: Blob) => 'blob:mock');
    (URL as any).createObjectURL = createUrl;
    (URL as any).revokeObjectURL = vi.fn();
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    render(<CanonicalDocPanel {...BASE} />);
    await screen.findByText(/"objects"/);
    await userEvent.click(screen.getByRole('button', { name: '下载' }));
    expect(createUrl).toHaveBeenCalledTimes(1);
    const blob = createUrl.mock.calls[0][0];
    // jsdom 的 Blob 没有 text()（环境缺口，不是产品问题），用 FileReader 读回
    const body = await new Promise<string>((resolve, reject) => {
      const r = new FileReader();
      r.onload = () => resolve(String(r.result));
      r.onerror = () => reject(r.error);
      r.readAsText(blob);
    });
    expect(body).toContain('"objects"');
    expect(clickSpy).toHaveBeenCalledTimes(1);
    const a = clickSpy.mock.instances[0] as HTMLAnchorElement;
    expect(a.download).toMatch(/^联耀业务本体_all_internal_\d{8}-\d{6}\.json$/);
    clickSpy.mockRestore();
  });

  it('导出失败显式提示（不静默——否则用户以为文件已存下来）', async () => {
    (URL as any).createObjectURL = vi.fn(() => { throw new Error('blob 不可用'); });
    render(<CanonicalDocPanel {...BASE} />);
    await screen.findByText(/"objects"/);
    await userEvent.click(screen.getByRole('button', { name: '下载' }));
    expect(toastError).toHaveBeenCalledWith(expect.stringContaining('blob 不可用'));
  });

  it('定位不到对象时报「未找到该对象」，不再复用占位符文案', async () => {
    render(<CanonicalDocPanel {...BASE} objectOptions={[{ key: 'ghost', name: '幽灵对象' }]} />);
    await screen.findByText(/"objects"/);
    await userEvent.selectOptions(screen.getByRole('combobox'), 'ghost');
    expect(toastError).toHaveBeenCalledWith('未找到该对象：ghost');
  });
});
