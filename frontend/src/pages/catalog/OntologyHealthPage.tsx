/**
 * 建模体检（/ontology/health）— 本体平台侧栏独立页面。
 *
 * 以前它只是「本体建模」页里的一个页签（共用 OntologyModeling）；现在独立成页：
 * 自带页头与模型选择器，按当前模型聚合对象级缺口（未绑表 / 列漂移 / 孤儿关系 / 缺 key）。
 * 每条「定位」跳回本体建模页的对象画布并带上 ?model=&focus=&insp= 深链，
 * 建模页按同一组查询参数恢复选中对象与检查器页签（不另造第二套定位协议）。
 */
import { useMemo } from 'react';
import { useNavigate } from 'react-router-dom';
import { Activity } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import ModelHealthTab from './ModelHealthTab';
import type { HubObject, InspTab } from './ObjectHubTab';
import {
  OntologyPageHeader,
  OntologyPageState,
  parseModelDocObjects,
  useOntologyPageModel,
} from './OntologyModelScoped';

export default function OntologyHealthPage() {
  const { t } = useTranslation('ui');
  const navigate = useNavigate();
  const { models, modelId, model, loading, modelLoading, error, selectModel, reload } = useOntologyPageModel();

  const { objects, issues } = useMemo(
    () => (model ? parseModelDocObjects(model.json_content || '') : { objects: [], issues: [] }),
    [model],
  );

  const locate = (key: string, tab?: InspTab) => {
    if (!model) return;
    const q = new URLSearchParams({ model: String(model.id), tab: 'hub', focus: key });
    if (tab) q.set('insp', tab);
    navigate(`/ontology/modeling?${q.toString()}`);
  };

  return (
    <div className="flex h-[calc(100vh-6rem)] min-h-[480px] flex-col gap-2">
      <OntologyPageHeader
        icon={Activity}
        title={t('k_6dca588fdc')}
        models={models}
        modelId={modelId}
        modelLoading={modelLoading}
        onSelect={(id) => { void selectModel(id); }}
      />
      <OntologyPageState
        loading={loading}
        error={error}
        models={models}
        hasModel={!!model}
        onRetry={() => { void reload(); }}
      />
      {!loading && !error && model && (
        <div className="relative min-h-0 flex-1 overflow-auto rounded-lg border border-border bg-card p-2">
          <ModelHealthTab
            modelId={model.id}
            objects={objects as HubObject[]}
            issues={issues}
            modelKind={model.kind}
            viewMode="live"
            onLocate={locate}
          />
        </div>
      )}
    </div>
  );
}
