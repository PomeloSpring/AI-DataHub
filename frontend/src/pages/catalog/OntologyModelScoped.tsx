/**
 * 本体平台「按当前模型渲染」的独立子页共用壳：模型选择 + 页头。
 *
 * 为什么需要它：
 *   关系图谱 / 建模体检等入口是本体平台侧栏里的**独立页面**（各自一条路由，
 *   不再共用「本体建模」页的页内页签），但它们的画布都需要「当前选中的本体模型」。
 *   这里统一提供模型清单加载与选择（?model= 深链优先，其次记住上次选择，
 *   最后由清单首项兜底），避免各页各写一套加载/回落逻辑。
 *
 * 口径：
 *   - 显示用 name（ui-resource-display），value 才用 id；
 *   - 无模型可访问时显式提示，不渲染空白画布；加载失败给错误 + 重试（不静默吞错）；
 *   - 选择结果写入 localStorage，供本体建模页与其它子页复用同一「当前模型」。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { Loader2, RefreshCw, type LucideIcon } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { ontologyApi, type OntologyModel, type OntologyModelSummary } from '@/api/ontology';
import { normalizeDocObjects, type NormalizeDocObjectsResult } from '@/lib/ontologyObjects';

export const ONTOLOGY_MODEL_STORAGE_KEY = 'adh.ontology.selectedModelId';

/** 记住「当前模型」：本体建模页与独立子页共用，切换页面不用重选模型 */
export function rememberOntologyModelId(id: number) {
  try { localStorage.setItem(ONTOLOGY_MODEL_STORAGE_KEY, String(id)); } catch { /* 隐私模式等场景忽略 */ }
}

function readStoredModelId(): number | null {
  try {
    const raw = localStorage.getItem(ONTOLOGY_MODEL_STORAGE_KEY);
    const n = raw ? Number(raw) : 0;
    return n > 0 ? n : null;
  } catch {
    return null;
  }
}

function readQueryModelId(): number | null {
  try {
    const raw = new URLSearchParams(window.location.search).get('model');
    const n = raw ? Number(raw) : 0;
    return n > 0 ? n : null;
  } catch {
    return null;
  }
}

/** 取模型生效版正文里的对象清单（与建模页同源解析，容错交给 normalizeDocObjects 显式报 issue） */
export function parseModelDocObjects(jsonContent: string): NormalizeDocObjectsResult {
  let raw: unknown = [];
  try {
    const doc = JSON.parse(jsonContent || '{}');
    raw = Array.isArray(doc?.objects) ? doc.objects : [];
  } catch {
    raw = [];
  }
  return normalizeDocObjects(raw);
}

export function useOntologyPageModel() {
  const [models, setModels] = useState<OntologyModelSummary[]>([]);
  const [modelId, setModelId] = useState<number | null>(null);
  const [model, setModel] = useState<OntologyModel | null>(null);
  const [loading, setLoading] = useState(true);
  const [modelLoading, setModelLoading] = useState(false);
  const [error, setError] = useState('');
  const reqRef = useRef(0);

  const selectModel = useCallback(async (id: number) => {
    setModelId(id);
    rememberOntologyModelId(id);
    const seq = ++reqRef.current;
    setModelLoading(true);
    setError('');
    try {
      const { data } = await ontologyApi.get(id);
      if (seq === reqRef.current) setModel(data);
    } catch (e: any) {
      if (seq === reqRef.current) {
        setModel(null);
        setError(e?.response?.data?.detail || e?.message || '');
      }
    } finally {
      if (seq === reqRef.current) setModelLoading(false);
    }
  }, []);

  const loadModels = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const { data } = await ontologyApi.list(undefined, false);
      const items = data?.items || [];
      setModels(items);
      if (!items.length) {
        setModelId(null);
        setModel(null);
        return;
      }
      // 优先级：?model= 深链（须在清单内）→ 上次选择（须在清单内）→ 清单首项
      const candidates = [readQueryModelId(), readStoredModelId()];
      const pick = candidates.find((x): x is number => !!x && items.some((m) => m.id === x))
        ?? items[0].id;
      await selectModel(pick);
    } catch (e: any) {
      setError(e?.response?.data?.detail || e?.message || '');
    } finally {
      setLoading(false);
    }
  }, [selectModel]);

  useEffect(() => { void loadModels(); }, [loadModels]);

  return { models, modelId, model, loading, modelLoading, error, selectModel, reload: loadModels };
}

/** 独立子页的统一页头：页面标题 + 模型选择器 + 右侧动作插槽 */
export function OntologyPageHeader({
  icon, title, models, modelId, modelLoading, onSelect, right,
}: {
  icon?: LucideIcon;
  title: string;
  models: OntologyModelSummary[];
  modelId: number | null;
  modelLoading?: boolean;
  onSelect: (id: number) => void;
  right?: React.ReactNode;
}) {
  const { t } = useTranslation('ui');
  const Icon = icon;
  return (
    <header className="flex flex-wrap items-center gap-2">
      <div className="flex items-center gap-2">
        {Icon && <Icon className="h-5 w-5 text-primary" />}
        <h1 className="text-base font-semibold">{title}</h1>
      </div>
      {models.length > 0 && (
        <Select value={modelId ? String(modelId) : ''} onValueChange={(v) => onSelect(Number(v))}>
          <SelectTrigger className="h-8 w-64 text-xs" aria-label={t('ontologyPageModelSelect')}>
            <SelectValue placeholder={t('ontologyPageModelPlaceholder')} />
          </SelectTrigger>
          <SelectContent>
            {models.map((m) => (
              <SelectItem key={m.id} value={String(m.id)}>{m.name}</SelectItem>
            ))}
          </SelectContent>
        </Select>
      )}
      {modelLoading && <Loader2 className="h-3.5 w-3.5 animate-spin text-muted-foreground" />}
      <div className="flex-1" />
      {right}
    </header>
  );
}

/** 独立子页的统一状态占位：加载中 / 加载失败（可重试）/ 无可用模型（全部显式，不静默空白） */
export function OntologyPageState({
  loading, error, models, hasModel, onRetry,
}: {
  loading: boolean;
  error: string;
  models: OntologyModelSummary[];
  hasModel: boolean;
  onRetry: () => void;
}) {
  const { t } = useTranslation('ui');
  if (loading) {
    return (
      <div className="flex flex-1 items-center justify-center gap-2 text-sm text-muted-foreground">
        <Loader2 className="h-4 w-4 animate-spin" />{t('ontologyPageLoading')}
      </div>
    );
  }
  if (error) {
    return (
      <div className="flex flex-1 flex-col items-center justify-center gap-2 rounded-lg border border-destructive/40 bg-destructive/5 p-6 text-sm text-destructive" role="alert">
        <span>{t('ontologyPageLoadFailed', { p0: error })}</span>
        <Button size="sm" variant="outline" onClick={onRetry}>
          <RefreshCw className="h-3.5 w-3.5 mr-1" />{t('ontologyPageRetry')}
        </Button>
      </div>
    );
  }
  if (!models.length) {
    return (
      <div className="flex flex-1 items-center justify-center rounded-lg border border-dashed p-6 text-sm text-muted-foreground">
        {t('ontologyPageNoModels')}
      </div>
    );
  }
  if (!hasModel) {
    return (
      <div className="flex flex-1 items-center justify-center rounded-lg border border-dashed p-6 text-sm text-muted-foreground">
        {t('ontologyPageNoModel')}
      </div>
    );
  }
  return null;
}
