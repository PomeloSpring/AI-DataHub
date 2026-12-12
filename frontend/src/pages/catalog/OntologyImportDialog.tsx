/**
 * 本体 YAML 导入对话框 —— 三入口（上传文件 / 粘贴内容 / 服务器目录）+ 预览两段式。
 *
 * 口径：
 * - **先预览后导入**：预览是只读端点（不写库、不动草案、不激活），把解析结果、
 *   六类丢弃项、冲突、与目标模型的差异、必须显式声明的删除、覆盖风险全摆出来；
 *   输入一变就作废预览，避免「预览的是 A、导入的是 B」。
 * - **默认只落草案**（mode=draft）：不激活、不级联，需在建模页审阅后发布。
 *   立即生效（mode=new）是显式选项，且必须勾选知晓它绕过保存校验。
 * - 目标模型用选择框选 name（ui-resource-display §2），不手输 id。
 */
import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import client from '@/api/client';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Textarea } from '@/components/ui/textarea';
import { Badge } from '@/components/ui/badge';
import { Switch } from '@/components/ui/switch';
import { ScrollArea } from '@/components/ui/scroll-area';
import {
  Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/ui/dialog';
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from '@/components/ui/select';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import {
  Table, TableBody, TableCell, TableHead, TableHeader, TableRow,
} from '@/components/ui/table';
import { toast } from '@/lib/toast';
import { AlertTriangle, Loader2, Upload } from 'lucide-react';
import type { OntologyModelSummary } from '@/api/ontology';

type SourceKind = 'files' | 'paste' | 'dir';
type ImportMode = 'draft' | 'new';

interface PreviewObject {
  key: string;
  display_name: string;
  primary_table: string;
  property_count: number;
  link_count: number;
  metric_count: number;
  bind_kind: string;
}

export interface ImportPreview {
  datasource_id: number;
  domain: string;
  object_count: number;
  link_count: number;
  objects: PreviewObject[];
  report: Record<string, unknown[]>;
  diff: { added: string[]; removed: string[]; changed: { key: string; fields: string[] }[] } | null;
  required_declarations: {
    object_removals: string[];
    property_removals: Record<string, string[]>;
    link_removals: Record<string, string[]>;
  } | null;
  overwrite_risk: { blocking: string[]; advisory: string[] } | null;
}

interface Props {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  datasourceId: number;
  models: OntologyModelSummary[];
  onImported: (modelId: number) => void | Promise<void>;
}

/** 丢弃项桶 → i18n 键（顺序即展示顺序）。 */
const REPORT_BUCKETS: [string, string][] = [
  ['conflicts', 'k_af6164023a'],
  ['dropped_objects', 'k_1e81ac030c'],
  ['merged_objects', 'k_ce160c32f3'],
  ['unresolved_targets', 'k_9903292c9a'],
  ['dropped_links', 'k_eed5420398'],
  ['dropped_metrics', 'k_15b7d71812'],
  ['deduped_links', 'k_d0247bc21f'],
];

/** 明细条目取可读的一行（各桶字段不同，取第一个非空的可读字段）。 */
function describeEntry(entry: unknown): string {
  if (!entry || typeof entry !== 'object') return String(entry ?? '');
  const e = entry as Record<string, unknown>;
  const parts: string[] = [];
  for (const k of ['name', 'api_name', 'key', 'object', 'target', 'from', 'to', 'file']) {
    const v = e[k];
    if (typeof v === 'string' && v.trim()) parts.push(v.trim());
  }
  if (e.reason && typeof e.reason === 'string') parts.push(`— ${e.reason}`);
  return parts.join(' ') || JSON.stringify(e);
}

function detailMessage(err: unknown, fallback: string): string {
  const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (typeof detail === 'string' && detail) return detail;
  if (detail && typeof detail === 'object') {
    const msg = (detail as { message?: string }).message;
    if (msg) return msg;
  }
  return fallback;
}

export default function OntologyImportDialog({
  open, onOpenChange, datasourceId, models, onImported,
}: Props) {
  const { t } = useTranslation('ui');
  const [source, setSource] = useState<SourceKind>('files');
  const [files, setFiles] = useState<{ name: string; content: string }[]>([]);
  const [paste, setPaste] = useState('');
  const [dir, setDir] = useState('ontology');
  const [target, setTarget] = useState<string>('new');
  const [mode, setMode] = useState<ImportMode>('draft');
  const [ack, setAck] = useState(false);
  const [preview, setPreview] = useState<ImportPreview | null>(null);
  const [previewing, setPreviewing] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  // 输入一变就作废预览：预览与提交必须是同一份内容，否则「确认过的」与「导入的」会错位。
  useEffect(() => { setPreview(null); }, [source, files, paste, dir, target, mode]);

  // 立即生效只能新建：覆盖已有模型草案是 draft 的语义，不给 new 留第二条路。
  useEffect(() => { if (mode === 'new') setTarget('new'); }, [mode]);

  useEffect(() => {
    if (!open) {
      setPreview(null);
      setFiles([]);
      setPaste('');
      setAck(false);
      setMode('draft');
      setTarget('new');
    }
  }, [open]);

  const payload = useMemo(() => {
    if (source === 'files') return files.length ? { files } : {};
    if (source === 'paste') return paste.trim() ? { content: paste } : {};
    return dir.trim() ? { dir: dir.trim() } : {};
  }, [source, files, paste, dir]);

  const hasInput = Object.keys(payload).length > 0;
  const modelId = mode === 'new' || target === 'new' ? 0 : Number(target);
  const canSubmit = hasInput && !!preview && !submitting
    && (mode === 'draft' || ack);

  const onPickFiles = async (list: FileList | null) => {
    if (!list || !list.length) { setFiles([]); return; }
    const loaded = await Promise.all(
      Array.from(list).map(async (f) => ({ name: f.name, content: await f.text() })),
    );
    setFiles(loaded);
  };

  const runPreview = async () => {
    if (!hasInput) return;
    setPreviewing(true);
    try {
      const { data } = await client.post('/catalog/ontology/import-yaml/preview', {
        datasource_id: datasourceId, ...payload, model_id: modelId,
      });
      setPreview(data as ImportPreview);
    } catch (e) {
      setPreview(null);
      toast.error(detailMessage(e, t('k_6a3a5ef00d')));
    } finally {
      setPreviewing(false);
    }
  };

  const runImport = async () => {
    if (!canSubmit) return;
    setSubmitting(true);
    try {
      const { data } = await client.post('/catalog/ontology/import-yaml', {
        datasource_id: datasourceId, ...payload, mode,
        model_id: modelId, rebuild_graph: mode === 'new',
      });
      toast.success(mode === 'new'
        ? t('k_873565dbf6', { p0: data.object_count ?? '?', p1: data.link_count ?? '?' })
        : t('k_fa08f4bd78', { p0: data.object_count ?? '?' }));
      onOpenChange(false);
      if (data.model_id) await onImported(data.model_id);
    } catch (e) {
      toast.error(detailMessage(e, t('k_fddcd7c6e4')));
    } finally {
      setSubmitting(false);
    }
  };

  const report = preview?.report || {};
  const nonEmptyBuckets = REPORT_BUCKETS.filter(([k]) => (report[k] || []).length > 0);

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-3xl max-h-[85vh] flex flex-col">
        <DialogHeader>
          <DialogTitle>{t('k_30c443af4b')}</DialogTitle>
        </DialogHeader>

        <ScrollArea className="flex-1 pr-2">
          <div className="space-y-4 text-sm">
            <Tabs value={source} onValueChange={(v) => setSource(v as SourceKind)}>
              <TabsList>
                <TabsTrigger value="files">{t('k_a6fc9e3ae6')}</TabsTrigger>
                <TabsTrigger value="paste">{t('k_f295781377')}</TabsTrigger>
                <TabsTrigger value="dir">{t('k_baab5cc139')}</TabsTrigger>
              </TabsList>

              <TabsContent value="files" className="space-y-2 pt-2">
                <Input type="file" multiple accept=".yaml,.yml"
                  onChange={(e) => onPickFiles(e.target.files)} />
                <p className="text-xs text-muted-foreground">
                  {files.length
                    ? t('k_7080b1d4d2', { p0: files.length })
                    : t('k_d6d07b709f')}
                </p>
              </TabsContent>

              <TabsContent value="paste" className="pt-2">
                <Textarea rows={8} value={paste} onChange={(e) => setPaste(e.target.value)}
                  placeholder={t('k_f5f308e19a')} />
              </TabsContent>

              <TabsContent value="dir" className="space-y-2 pt-2">
                <label className="text-sm font-medium block">{t('k_d3ba8eca71')}</label>
                <Input value={dir} onChange={(e) => setDir(e.target.value)}
                  placeholder={t('k_7eedd66ca4')} />
                <p className="text-xs text-muted-foreground">{t('k_37cd5b695d')}</p>
              </TabsContent>
            </Tabs>

            <div className="grid grid-cols-2 gap-3">
              <div>
                <label className="text-sm font-medium block mb-1">{t('k_56aa8e39ca')}</label>
                <Select value={target} onValueChange={setTarget} disabled={mode === 'new'}>
                  <SelectTrigger><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="new">{t('k_05f98bc4d6')}</SelectItem>
                    {models.map((m) => (
                      <SelectItem key={m.id} value={String(m.id)}>{m.name}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div>
                <label className="text-sm font-medium block mb-1">{t('k_5828ae84cc')}</label>
                <div className="space-y-1">
                  <label className="flex items-start gap-2 text-xs cursor-pointer">
                    <input type="radio" name="import-mode" checked={mode === 'draft'}
                      onChange={() => setMode('draft')} className="mt-0.5" />
                    <span>{t('k_4fa390bdff')}</span>
                  </label>
                  <label className="flex items-start gap-2 text-xs cursor-pointer">
                    <input type="radio" name="import-mode" checked={mode === 'new'}
                      onChange={() => setMode('new')} className="mt-0.5" />
                    <span>{t('k_8cb0a8a192')}</span>
                  </label>
                </div>
              </div>
            </div>

            {mode === 'new' && (
              <label className="flex items-center gap-2 text-xs text-amber-600">
                <Switch checked={ack} onCheckedChange={setAck} />
                <span>{t('k_1bbd68da99')}</span>
              </label>
            )}

            {!preview && (
              <p className="text-xs text-muted-foreground">{t('k_2160e71ec4')}</p>
            )}

            {preview && (
              <div className="space-y-3 border-t pt-3">
                <div className="flex items-center gap-2">
                  <Badge variant="outline">
                    {t('k_69e7409873', {
                      p0: preview.object_count, p1: preview.link_count,
                    })}
                  </Badge>
                </div>

                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>{t('k_539cb3b0a6')}</TableHead>
                      <TableHead>{t('k_17dbbad889')}</TableHead>
                      <TableHead className="text-right">{t('k_24d67862f8')}</TableHead>
                      <TableHead className="text-right">{t('k_eefd831645')}</TableHead>
                      <TableHead className="text-right">{t('k_1dfc810a7b')}</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {preview.objects.map((o) => (
                      <TableRow key={o.key}>
                        <TableCell>
                          {o.display_name}
                          <span className="text-xs text-muted-foreground ml-1">{o.key}</span>
                        </TableCell>
                        <TableCell className="text-xs">{o.primary_table || '—'}</TableCell>
                        <TableCell className="text-right">{o.property_count}</TableCell>
                        <TableCell className="text-right">{o.link_count}</TableCell>
                        <TableCell className="text-right">{o.metric_count}</TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>

                {nonEmptyBuckets.length > 0 && (
                  <div className="space-y-1">
                    <p className="text-sm font-medium text-amber-600">
                      {t('k_6dd66e194d')}
                    </p>
                    {nonEmptyBuckets.map(([bucket, labelKey]) => (
                      <div key={bucket} className="text-xs">
                        <span className="font-medium">{t(labelKey)}</span>
                        <span className="text-muted-foreground">（{(report[bucket] || []).length}）</span>
                        <ul className="list-disc pl-5 text-muted-foreground">
                          {(report[bucket] || []).slice(0, 8).map((entry, i) => (
                            <li key={i}>{describeEntry(entry)}</li>
                          ))}
                        </ul>
                      </div>
                    ))}
                  </div>
                )}

                {preview.diff && (
                  <div className="space-y-1">
                    <p className="text-sm font-medium">{t('k_1cfb047976')}</p>
                    <ul className="text-xs text-muted-foreground space-y-0.5">
                      <li>{t('k_4d50925b00')}：{preview.diff.added.join('、') || t('k_72077749f7')}</li>
                      <li>{t('k_65012d7e9d')}：{preview.diff.removed.join('、') || t('k_72077749f7')}</li>
                      <li>
                        {t('k_54b05404e6')}：
                        {preview.diff.changed.map((c) => `${c.key}(${c.fields.join('/')})`).join('、')
                          || t('k_72077749f7')}
                      </li>
                    </ul>
                  </div>
                )}

                {preview.required_declarations && (
                  <div className="space-y-1">
                    <p className="text-sm font-medium text-amber-600">{t('k_aea7f2bea6')}</p>
                    <ul className="text-xs text-muted-foreground space-y-0.5">
                      <li>
                        {t('k_ea25cfdc59')}：
                        {preview.required_declarations.object_removals.join('、') || t('k_72077749f7')}
                      </li>
                      <li>
                        {t('k_98e65f1c3a')}：
                        {Object.entries(preview.required_declarations.property_removals)
                          .map(([k, v]) => `${k}: ${v.join('/')}`).join('；') || t('k_72077749f7')}
                      </li>
                      <li>
                        {t('k_5b5d5a5e66')}：
                        {Object.entries(preview.required_declarations.link_removals)
                          .map(([k, v]) => `${k}: ${v.join('/')}`).join('；') || t('k_72077749f7')}
                      </li>
                    </ul>
                  </div>
                )}

                {preview.overwrite_risk?.blocking?.length ? (
                  <div className="text-xs">
                    <p className="text-sm font-medium text-red-600 flex items-center gap-1">
                      <AlertTriangle className="h-3.5 w-3.5" />{t('k_f69caaba20')}
                    </p>
                    <ul className="list-disc pl-5 text-red-600">
                      {preview.overwrite_risk.blocking.map((b, i) => <li key={i}>{b}</li>)}
                    </ul>
                  </div>
                ) : null}

                {preview.overwrite_risk?.advisory?.length ? (
                  <div className="text-xs">
                    <p className="text-sm font-medium text-amber-600">{t('k_cc4b02ae85')}</p>
                    <ul className="list-disc pl-5 text-muted-foreground">
                      {preview.overwrite_risk.advisory.map((b, i) => <li key={i}>{b}</li>)}
                    </ul>
                  </div>
                ) : null}
              </div>
            )}
          </div>
        </ScrollArea>

        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>{t('k_4d0b4688c7')}</Button>
          <Button variant="outline" onClick={runPreview} disabled={!hasInput || previewing}>
            {previewing
              ? <Loader2 className="h-4 w-4 mr-1 animate-spin" />
              : null}
            {t('k_de61aa8e1c')}
          </Button>
          <Button onClick={runImport} disabled={!canSubmit}
            variant={mode === 'new' ? 'destructive' : 'default'}>
            {submitting
              ? <Loader2 className="h-4 w-4 mr-1 animate-spin" />
              : <Upload className="h-4 w-4 mr-1" />}
            {submitting
              ? t('k_9b1a865cd8')
              : (mode === 'new' ? t('k_95e2b5bbfc') : t('k_ea7a76caef'))}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
