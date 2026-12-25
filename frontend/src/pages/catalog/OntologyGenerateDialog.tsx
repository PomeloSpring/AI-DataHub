/**
 * 「智能生成本体」操作窗口 —— 选数据源（可选）+ 上传业务物料 + 参考知识库 + 补充说明，发送给 Agent 后台归纳。
 *
 * 口径：
 * - 目标数据源**可选**（并非所有本体都对应数据源：如桌面端软件业务本体只需描述模块/操作接口/日志线索）；
 *   未选时生成「纯业务描述本体」（不绑定物理表与数据集），此时至少需提供物料/补充说明/参考知识库之一。
 *   数据源用选择框选 name（ui-resource-display §2）；参考知识库沿用父级选择（只列启用中）。
 * - 物料不是「上传即生效」的直写数据：服务端抽取文本摘要附到第 1 批归纳素材，原文件同时作为
 *   会话附件透传给 Agent（可按绝对路径读取/查看）。前端只做类型/大小/数量预校验，且错误逐条
 *   显式提示（不静默丢弃）；上限与服务端同源（单文件 ≤ 20MB、最多 5 个）。
 * - 提交后由父级派发后台任务并打开 AS-BOT 侧边栏；窗口关闭即清空本次物料与说明
 *   （数据源/参考知识库沿用工具栏选择，两侧同步）。
 */
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Textarea } from '@/components/ui/textarea';
import { ScrollArea } from '@/components/ui/scroll-area';
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/ui/dialog';
import {
  Select, SelectContent, SelectItem, SelectTrigger, SelectValue,
} from '@/components/ui/select';
import { toast } from '@/lib/toast';
import {
  FileText, Image as ImageIcon, Loader2, Paperclip, Sparkles, Table2, Upload, X,
} from 'lucide-react';

const MAX_FILES = 5;
const MAX_FILE_SIZE = 20 * 1024 * 1024;
const MAX_INSTRUCTIONS = 2000;

/** 支持的业务物料扩展名（与服务端 send_payload/ontology /generate 校验同源）。 */
const MATERIAL_EXTS = ['pdf', 'docx', 'md', 'txt', 'csv', 'xlsx', 'png', 'jpg', 'jpeg', 'gif', 'webp'];
const MATERIAL_ACCEPT = MATERIAL_EXTS.map((e) => `.${e}`).join(',');

function extOf(name: string): string {
  return name.includes('.') ? (name.split('.').pop() || '').toLowerCase() : '';
}

function formatSize(bytes: number): string {
  if (bytes >= 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

function fileMeta(name: string): { labelKey: string; Icon: typeof FileText } {
  const ext = extOf(name);
  if (['png', 'jpg', 'jpeg', 'gif', 'webp'].includes(ext)) {
    return { labelKey: 'k_45c88a7e55', Icon: ImageIcon };
  }
  if (['csv', 'xlsx', 'xls'].includes(ext)) {
    return { labelKey: 'k_96b953ecb2', Icon: Table2 };
  }
  if (['pdf', 'docx', 'md', 'txt'].includes(ext)) {
    return { labelKey: 'k_d5abec6202', Icon: FileText };
  }
  return { labelKey: 'k_a1d15e5e1c', Icon: Paperclip };
}

export interface OntologyGenerateDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  datasources: { id: number; name: string; db_type?: string }[];
  datasourceId: number;
  onDatasourceChange: (id: number) => void;
  knowledgeBases: { id: number; name: string }[];
  kbIds: number[];
  onKbIdsChange: (ids: number[]) => void;
  /** 已有生成任务在执行中：展示横幅并禁用提交（可查看进度/取消后再发起） */
  running: boolean;
  onViewTask: () => void;
  onCancelTask: () => void;
  /** 派发任务：返回 true 表示已成功派发（关闭窗口并清空本次物料/说明） */
  onSubmit: (input: { files: File[]; instructions: string }) => Promise<boolean>;
}

export default function OntologyGenerateDialog({
  open, onOpenChange, datasources, datasourceId, onDatasourceChange,
  knowledgeBases, kbIds, onKbIdsChange, running, onViewTask, onCancelTask, onSubmit,
}: OntologyGenerateDialogProps) {
  const { t } = useTranslation('ui');
  const [files, setFiles] = useState<File[]>([]);
  const [instructions, setInstructions] = useState('');
  const [dragOver, setDragOver] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);

  // 关闭即清空本次物料与补充说明（数据源/知识库是工具栏共享选择，不清）
  useEffect(() => {
    if (!open) {
      setFiles([]);
      setInstructions('');
      setDragOver(false);
    }
  }, [open]);

  // 不再自动选中唯一数据源：不选数据源是合法选项（纯业务描述本体）
  const addFiles = (incoming: File[]) => {
    if (!incoming.length) return;
    const accepted: File[] = [];
    const unsupported: string[] = [];
    const oversize: string[] = [];
    incoming.forEach((f) => {
      if (!MATERIAL_EXTS.includes(extOf(f.name))) { unsupported.push(f.name); return; }
      if (f.size > MAX_FILE_SIZE) { oversize.push(f.name); return; }
      accepted.push(f);
    });
    const room = Math.max(0, MAX_FILES - files.length);
    const overflow = Math.max(0, accepted.length - room);
    if (accepted.length) setFiles([...files, ...accepted.slice(0, room)]);
    // 逐条显式提示，不静默丢弃（no-silent-degradation）
    if (unsupported.length) {
      toast.error(t('k_6e9ad1fe80', { p0: unsupported.join('、') }));
    }
    if (oversize.length) {
      toast.error(t('k_d5af787f59', { p0: oversize.join('、') }));
    }
    if (overflow > 0) {
      toast.warning(t('k_b74e031af7', { p0: overflow }));
    }
  };

  const onPickFiles = (list: FileList | null) => {
    addFiles(Array.from(list || []));
  };

  const removeFile = (idx: number) => {
    setFiles((prev) => prev.filter((_, i) => i !== idx));
  };

  const toggleKb = (id: number) => {
    onKbIdsChange(kbIds.includes(id) ? kbIds.filter((x) => x !== id) : [...kbIds, id]);
  };

  const handleSubmit = async () => {
    if (submitting || running) return;
    // 未选数据源时没有表元数据可采集：至少需一项业务依据（与服务端 400 校验同源，不静默派发空任务）
    if (!datasourceId && !files.length && !instructions.trim() && !kbIds.length) {
      toast.warning(t('k_c2a7d19f3e'));
      return;
    }
    setSubmitting(true);
    try {
      const ok = await onSubmit({ files, instructions });
      if (ok) {
        setFiles([]);
        setInstructions('');
        onOpenChange(false);
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={(v) => { if (!submitting) onOpenChange(v); }}>
      <DialogContent className="max-w-2xl max-h-[85vh] flex flex-col">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <Sparkles className="h-4 w-4 text-primary" />{t('k_0b62231f68')}
          </DialogTitle>
          <DialogDescription className="text-xs leading-relaxed">
            {t('k_f8e01d17cd')}
          </DialogDescription>
        </DialogHeader>

        <ScrollArea className="flex-1 pr-2">
          <div className="space-y-4 pb-1 text-sm">
            {running && (
              <div className="flex flex-wrap items-center gap-2 rounded-lg border border-amber-500/40 bg-amber-500/5 px-3 py-2 text-xs text-amber-700">
                <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" />
                <span className="min-w-0 flex-1">{t('k_c951a23b7f')}</span>
                <Button size="sm" variant="outline" className="h-7 text-xs" onClick={onViewTask}>
                  {t('k_9600c91810')}
                </Button>
                <Button size="sm" variant="ghost"
                  className="h-7 text-xs text-red-500 hover:text-red-600" onClick={onCancelTask}>
                  {t('k_d926e2f58e')}
                </Button>
              </div>
            )}

            {/* 1. 目标数据源（可选：未选时生成纯业务描述本体，不绑定物理表） */}
            <div className="space-y-1.5">
              <label className="flex items-center gap-1 text-sm font-medium">
                {t('k_7a7f3dd7d4')}
                <span className="ml-0.5 text-xs font-normal text-muted-foreground">
                  （{t('k_bcfa783e0d')}）
                </span>
              </label>
              <Select value={datasourceId ? String(datasourceId) : '__none__'}
                onValueChange={(v) => onDatasourceChange(v === '__none__' ? 0 : Number(v))}>
                <SelectTrigger className="h-9 text-sm">
                  {/* 未选数据源时闭合态直接显示「不绑定数据源」标签，不留空触发器 */}
                  <SelectValue placeholder={t('k_422b9e314a')}>
                    {datasourceId ? undefined : t('k_5d0ae7b4c1')}
                  </SelectValue>
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="__none__">{t('k_5d0ae7b4c1')}</SelectItem>
                  {datasources.map((ds) => (
                    <SelectItem key={ds.id} value={String(ds.id)}>
                      {ds.name}（{ds.db_type || '-'}）
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              {!datasources.length && (
                <p className="text-xs text-muted-foreground">{t('k_337bc97d0c')}</p>
              )}
              {!datasourceId && (
                <p className="text-xs text-muted-foreground">{t('k_8cf5604cb6')}</p>
              )}
            </div>

            {/* 2. 业务资料（可选，拖拽/多选，最多 5 个、单文件 ≤ 20MB） */}
            <div className="space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <label className="flex items-center gap-1 text-sm font-medium">
                  <Paperclip className="h-3.5 w-3.5 text-muted-foreground" />
                  {t('k_b0de30c701')}
                  <span className="ml-0.5 text-xs font-normal text-muted-foreground">
                    （{t('k_bcfa783e0d')}）
                  </span>
                </label>
                <span className="text-xs tabular-nums text-muted-foreground">
                  {files.length}/{MAX_FILES}
                </span>
              </div>
              <div
                role="button"
                tabIndex={0}
                onClick={() => fileInputRef.current?.click()}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    fileInputRef.current?.click();
                  }
                }}
                onDragOver={(e) => { e.preventDefault(); setDragOver(true); }}
                onDragLeave={(e) => { e.preventDefault(); setDragOver(false); }}
                onDrop={(e) => {
                  e.preventDefault();
                  setDragOver(false);
                  addFiles(Array.from(e.dataTransfer?.files || []));
                }}
                className={`flex cursor-pointer flex-col items-center justify-center gap-1 rounded-xl border border-dashed px-4 py-5 text-center transition-colors focus:outline-none focus:ring-2 focus:ring-ring ${
                  dragOver ? 'border-primary bg-primary/5' : 'border-border hover:border-primary/50 hover:bg-muted/30'
                }`}
              >
                <Upload className="h-5 w-5 text-muted-foreground" />
                <span className="text-xs">{t('k_ab0c61d6b8')}</span>
                <span className="text-[11px] text-muted-foreground">{t('k_85a5c38d11')}</span>
              </div>
              <input
                ref={fileInputRef}
                type="file"
                multiple
                accept={MATERIAL_ACCEPT}
                className="hidden"
                onChange={(e) => {
                  onPickFiles(e.target.files);
                  e.target.value = '';   // 允许再次选择同一文件（如移除后重选）
                }}
              />
              {files.length > 0 && (
                <ul className="space-y-1.5">
                  {files.map((f, idx) => {
                    const { labelKey, Icon } = fileMeta(f.name);
                    return (
                      <li key={`${f.name}-${f.size}-${idx}`}
                        className="flex items-center gap-2 rounded-lg border border-border px-2.5 py-1.5">
                        <Icon className="h-4 w-4 shrink-0 text-muted-foreground" />
                        <span className="min-w-0 flex-1 truncate text-xs" title={f.name}>{f.name}</span>
                        <Badge variant="secondary" className="shrink-0 px-1.5 text-[10px]">
                          {t(labelKey)}
                        </Badge>
                        <span className="shrink-0 text-[11px] tabular-nums text-muted-foreground">
                          {formatSize(f.size)}
                        </span>
                        <button
                          type="button"
                          aria-label={t('k_0ebfa71fc9')}
                          title={t('k_0ebfa71fc9')}
                          className="shrink-0 rounded p-0.5 text-muted-foreground hover:bg-muted hover:text-foreground"
                          onClick={() => removeFile(idx)}
                        >
                          <X className="h-3.5 w-3.5" />
                        </button>
                      </li>
                    );
                  })}
                </ul>
              )}
              <p className="text-[11px] leading-relaxed text-muted-foreground">{t('k_ad2af2e37c')}</p>
            </div>

            {/* 3. 参考知识库（可选，沿用工具栏共享选择） */}
            <div className="space-y-1.5">
              <div className="flex items-center gap-2">
                <label className="text-sm font-medium">{t('k_66928ed465')}</label>
                <Badge variant="secondary" className="px-1.5 text-[10px]">
                  {kbIds.length ? t('k_481be38f76', { p0: kbIds.length }) : t('k_55dc6ec014')}
                </Badge>
              </div>
              <div className="max-h-36 space-y-0.5 overflow-y-auto rounded-lg border border-border p-1.5">
                {knowledgeBases.map((kb) => (
                  <label key={kb.id}
                    className="flex cursor-pointer items-center gap-2 rounded px-1.5 py-1 text-sm hover:bg-muted">
                    <input type="checkbox" checked={kbIds.includes(kb.id)}
                      onChange={() => toggleKb(kb.id)} />
                    <span className="truncate">{kb.name}</span>
                  </label>
                ))}
                {!knowledgeBases.length && (
                  <div className="px-1.5 py-1 text-xs text-muted-foreground">{t('k_309f7b3872')}</div>
                )}
              </div>
              <p className="text-xs text-muted-foreground">{t('k_c4c7395856')}</p>
            </div>

            {/* 4. 补充说明（可选） */}
            <div className="space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <label className="text-sm font-medium">
                  {t('k_d66d612555')}
                  <span className="ml-0.5 text-xs font-normal text-muted-foreground">
                    （{t('k_bcfa783e0d')}）
                  </span>
                </label>
                <span className="text-[11px] tabular-nums text-muted-foreground">
                  {instructions.length}/{MAX_INSTRUCTIONS}
                </span>
              </div>
              <Textarea
                rows={3}
                maxLength={MAX_INSTRUCTIONS}
                value={instructions}
                onChange={(e) => setInstructions(e.target.value)}
                placeholder={t('k_719f964725')}
                disabled={submitting}
              />
            </div>
          </div>
        </ScrollArea>

        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)} disabled={submitting}>
            {t('k_4d0b4688c7')}
          </Button>
          <Button onClick={handleSubmit} disabled={submitting || running}>
            {submitting
              ? <Loader2 className="mr-1 h-4 w-4 animate-spin" />
              : <Sparkles className="mr-1 h-4 w-4" />}
            {submitting ? t('k_06ba017640') : t('k_09bce40621')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
