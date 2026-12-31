import { useCallback, useEffect, useState } from 'react';
import PaginationBar, { DEFAULT_PAGE_SIZE } from '@/components/PaginationBar';
import { RefreshCw, Search } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { SearchSelect } from '@/components/ui/search-select';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { Spinner } from '@/components/ui/spinner';
import client from '../../api/client';
import { ALL_FILTER, apiErrorDetail, formatDateTime, type EmbedApplication } from './embedTypes';

interface EmbedLog {
  id: number;
  app_id: number;
  app_name: string | null;
  user_name: string | null;
  action: string;
  detail: string | null;
  status: string;
  error_message: string | null;
  created_at: string;
}

const ACTION_LABELS: Record<string, string> = {
  auth_verify: '令牌认证',
  auth_refresh: '令牌刷新',
  auth_grant: '后端签名签发令牌',
  dashboard_view: '查看看板',
  list_dashboards: '获取看板列表',
  refresh_chart: '刷新图表',
  list_datasets: '获取数据集列表',
  query_dataset: '查询数据集数据',
  dashboard_access: '看板访问校验',
  create_application: '创建应用',
  update_application: '修改应用',
  delete_application: '删除应用',
  rotate_key: '轮换密钥',
  preview_token: '签发预览令牌',
};

export default function IntegrationLogs() {
  const [logs, setLogs] = useState<EmbedLog[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [filterAppId, setFilterAppId] = useState(ALL_FILTER);
  const [filterStatus, setFilterStatus] = useState(ALL_FILTER);
  const [applied, setApplied] = useState({ appId: ALL_FILTER, status: ALL_FILTER });
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [appsError, setAppsError] = useState<string | null>(null);
  const [apps, setApps] = useState<EmbedApplication[]>([]);

  const loadApps = useCallback(async () => {
    try {
      setAppsError(null);
      const { data } = await client.get('/embed/applications', { params: { page: 1, size: 200 } });
      setApps(Array.isArray(data?.items) ? data.items : []);
    } catch (err) {
      setAppsError(apiErrorDetail(err, '加载应用清单失败'));
    }
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setLoadError(null);
      const params: Record<string, string | number> = { page, page_size: pageSize };
      if (applied.appId !== ALL_FILTER) params.app_id = Number(applied.appId);
      if (applied.status !== ALL_FILTER) params.status = applied.status;
      const { data } = await client.get('/embed/logs', { params });
      setLogs(Array.isArray(data?.items) ? data.items : []);
      setTotal(Number(data?.total || 0));
    } catch (err) {
      setLoadError(apiErrorDetail(err, '查询嵌入访问日志失败，请稍后重试'));
    } finally {
      setLoading(false);
    }
  }, [page, pageSize, applied]);

  useEffect(() => { void loadApps(); }, [loadApps]);
  useEffect(() => { void load(); }, [load]);

  return (
    <div className="space-y-4" data-testid="integration-logs">
      <div className="flex flex-wrap items-center gap-2">
        <div className="w-56">
          <SearchSelect
            value={filterAppId}
            onValueChange={setFilterAppId}
            options={[
              { value: ALL_FILTER, label: '全部应用' },
              ...apps.map(a => ({ value: String(a.id), label: a.name })),
            ]}
            ariaLabel="按应用筛选日志"
            error={appsError}
            onRetry={() => void loadApps()}
          />
        </div>
        <Select value={filterStatus} onValueChange={setFilterStatus}>
          <SelectTrigger className="w-36" aria-label="按结果筛选日志">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL_FILTER}>全部结果</SelectItem>
            <SelectItem value="success">成功</SelectItem>
            <SelectItem value="failed">失败</SelectItem>
          </SelectContent>
        </Select>
        <Button variant="outline" size="sm" onClick={() => { setPage(1); setApplied({ appId: filterAppId, status: filterStatus }); }}>
          <Search className="mr-1 h-4 w-4" />查询
        </Button>
        <Button variant="outline" size="sm" onClick={() => { void load(); void loadApps(); }} title="刷新">
          <RefreshCw className="h-4 w-4" />
        </Button>
      </div>

      {loadError && (
        <div role="alert" className="flex items-center justify-between rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive">
          <span>{loadError}</span>
          <Button size="sm" variant="outline" onClick={() => void load()}>重试</Button>
        </div>
      )}

      {loading ? (
        <div className="flex justify-center py-12"><Spinner /></div>
      ) : (
        <div className="overflow-x-auto rounded-lg border">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b bg-muted/50">
                <th className="p-3 text-left">时间</th>
                <th className="p-3 text-left">应用名称</th>
                <th className="p-3 text-left">操作用户</th>
                <th className="p-3 text-left">事件</th>
                <th className="p-3 text-left">详情（含看板/图表/数据集名）</th>
                <th className="p-3 text-left">结果与原因</th>
              </tr>
            </thead>
            <tbody>
              {logs.map((log) => (
                <tr key={log.id} className="border-b align-top hover:bg-muted/30">
                  <td className="whitespace-nowrap p-3 text-xs text-muted-foreground">
                    {formatDateTime(log.created_at)}
                  </td>
                  <td className="p-3 text-xs font-medium">
                    {log.app_name || '无效密钥或应用已删除'}
                  </td>
                  <td className="p-3 text-xs">{log.user_name || '—'}</td>
                  <td className="p-3">
                    <Badge variant="outline">{ACTION_LABELS[log.action] || log.action}</Badge>
                  </td>
                  <td className="max-w-[380px] whitespace-pre-wrap break-words p-3 text-xs" title={log.detail || ''}>
                    {log.detail || '—'}
                  </td>
                  <td className="p-3">
                    <Badge variant={log.status === 'success' ? 'default' : 'destructive'}>
                      {log.status === 'success' ? '成功' : '失败'}
                    </Badge>
                    {log.error_message && (
                      <div className="mt-1 max-w-[240px] break-words text-xs text-destructive">{log.error_message}</div>
                    )}
                  </td>
                </tr>
              ))}
              {logs.length === 0 && (
                <tr><td colSpan={6} className="p-8 text-center text-muted-foreground">暂无嵌入访问日志</td></tr>
              )}
            </tbody>
          </table>
        </div>
      )}

      <PaginationBar
        page={page}
        pageSize={pageSize}
        total={total}
        busy={loading}
        onChange={(p) => setPage(p)}
        onPageSizeChange={(n) => { setPageSize(n); setPage(1); }}
        hideWhenSingle
      />
    </div>
  );
}
