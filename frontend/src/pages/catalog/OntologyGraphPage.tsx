/**
 * 关系图谱（/ontology/graph）— 本体平台侧栏独立页面。
 *
 * 以前它只是「本体建模」页里的一个页签（共用 OntologyModeling，点菜单全落到同一个页面）；
 * 现在独立成页：自带页头与模型选择器（切换器显示业务名，不手输 id），画布铺满。
 * 图谱仍按当前模型取数（kind/domain/model_id 同源），不另造第二套路由裁决。
 */
import { useState } from 'react';
import { Network, RefreshCw } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { ModelGraphTab, SyncBadges } from './ModelAssetTabs';
import GraphRebuildButton from './GraphRebuildButton';
import {
  OntologyPageHeader,
  OntologyPageState,
  useOntologyPageModel,
} from './OntologyModelScoped';

export default function OntologyGraphPage() {
  const { t } = useTranslation('ui');
  const { models, modelId, model, loading, modelLoading, error, selectModel, reload } = useOntologyPageModel();
  const [graphTick, setGraphTick] = useState(0);

  return (
    <div className="flex h-[calc(100vh-6rem)] min-h-[480px] flex-col gap-2">
      <OntologyPageHeader
        icon={Network}
        title={t('k_2ea6798094')}
        models={models}
        modelId={modelId}
        modelLoading={modelLoading}
        onSelect={(id) => { void selectModel(id); }}
        right={(
          <>
            {model && (
              <SyncBadges modelId={model.id} kind={model.kind} refreshKey={graphTick} />
            )}
            {model && (
              <GraphRebuildButton
                kind={model.kind}
                datasourceId={model.datasource_id ?? undefined}
                className="h-8"
                onRebuilt={() => setGraphTick((v) => v + 1)}
              />
            )}
            <Button size="sm" variant="outline" className="h-8" aria-label={t('k_38108eaa1d')}
              onClick={() => { void reload(); }}>
              <RefreshCw className="h-3.5 w-3.5" />
            </Button>
          </>
        )}
      />
      <OntologyPageState
        loading={loading}
        error={error}
        models={models}
        hasModel={!!model}
        onRetry={() => { void reload(); }}
      />
      {!loading && !error && model && (
        <div className="relative min-h-0 flex-1 overflow-hidden rounded-lg border border-border bg-card">
          <ModelGraphTab
            key={`graph-${model.id}-${graphTick}`}
            datasourceId={model.datasource_id ?? 0}
            kind={model.kind}
            domain={model.domain}
            modelId={model.id}
            fill
          />
        </div>
      )}
    </div>
  );
}
