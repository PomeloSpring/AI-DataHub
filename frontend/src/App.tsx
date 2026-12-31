import { useEffect } from 'react';
import { BrowserRouter, Routes, Route, Navigate, useParams, useLocation } from 'react-router-dom';
import { useAuthStore } from './stores/authStore';
import { usePermissionStore } from './stores/permissionStore';
import { useThemeStore, applyTheme } from './stores/themeStore';
import WorkspaceLayout from './components/WorkspaceLayout';
import { useThemePackGuard } from './components/ThemeMenuItems';
import { useThemePackShell } from './hooks/useThemePackShell';
import { WorkspaceEntry, WorkspaceBoundary } from './components/WorkspaceRoute';
import SystemLayout from './components/SystemLayout';
import DataPlatformLayout from './components/DataPlatformLayout';
import OntologyLayout from './pages/catalog/OntologyLayout';
import ContentLayout from './components/ContentLayout';
import ContentPreview from './pages/content/ContentPreview';
import MyDrafts from './pages/content/MyDrafts';
import ContentManage from './pages/content/ContentManage';
import ContentTaxonomy from './pages/content/ContentTaxonomy';
import KnowledgeDocs from './pages/content/KnowledgeDocs';
import KnowledgeDocDetail from './pages/content/KnowledgeDocDetail';
import Login from './pages/Login';
import Chat from './pages/Chat';
import Home from './pages/Home';
import ReadArticle from './pages/home/ReadArticle';
import WorkspaceAssets from './pages/WorkspaceAssets';
import Dashboard from './pages/Dashboard';
import DashboardEditor from './pages/DashboardEditor';
import WorkspaceDashboards from './pages/WorkspaceDashboards';
import WorkspaceDashboardGroup from './pages/WorkspaceDashboardGroup';
import Admin from './pages/Admin';
import Playground from './pages/Playground';
import Screen from './pages/Screen';
import Analysis from './pages/Analysis';
import Profile from './pages/Profile';
import MemorySettings from './pages/MemorySettings';
import WorkspaceManagerV2 from './pages/WorkspaceManagerV2';
import ModelCenter from './pages/admin/ModelCenter';
import MCPConfig from './pages/admin/MCPConfig';
import AsBotManager from './pages/admin/AsBotManager';
import SkillsManager from './pages/admin/SkillsManager';
import ScheduledTasks from './pages/admin/ScheduledTasks';
import NotificationChannels from './pages/admin/NotificationChannels';
import EmbedIntegrationPage from './pages/admin/EmbedIntegrationPage';
import VisLibrary from './pages/admin/VisLibrary';
import I18nManagementPage from './pages/admin/I18nManagementPage';
import ReportTemplates from './pages/admin/ReportTemplates';
import ReportView from './pages/ReportView';
import KnowledgeBase from './pages/admin/KnowledgeBase';
import VersionedConfigEditor, { createPromptAdapter } from './pages/admin/VersionedConfigEditor';
import ReportsCenter from './pages/ReportsCenter';
// 决策建议：消费面在工作空间（/ws/:id/decisions），配置面在数据中台（/data/decisions）
import DecisionCenter from './pages/DecisionCenter';
import DecisionTreeConfig from './pages/data/DecisionTreeConfig';
import AsBotPanel from './components/asbot/AsBotPanel';
import OnboardingHost from './components/onboarding/OnboardingHost';

// 新增页面 - 数据中台
import QualityOverview from './pages/quality/QualityOverview';
import QualityRules from './pages/quality/QualityRules';
import LineageGraph from './pages/lineage/LineageGraph';
import OntologyModeling from './pages/catalog/OntologyModeling';
import OntologyGraphPage from './pages/catalog/OntologyGraphPage';
import OntologyHealthPage from './pages/catalog/OntologyHealthPage';
import Glossary from './pages/catalog/Glossary';
import TagsManager from './pages/catalog/TagsManager';
import EvolutionCenter from './pages/catalog/EvolutionCenter';
import MetricsCenter from './pages/catalog/MetricsCenter';
import Datasets from './pages/datasets/Datasets';
import DatasetDetail from './pages/datasets/DatasetDetail';
import SyncTasks from './pages/sync/SyncTasks';
import SyncLogs from './pages/sync/SyncLogs';
import DagEditor from './pages/sync/DagEditor';
import DagRunDetail from './pages/sync/DagRunDetail';
import AuditLog from './pages/admin/AuditLog';
import Standards from './pages/admin/Standards';
import SensitiveData from './pages/admin/SensitiveData';

// 新增页面 - Multi-Agent Enhancement
import RLSManagement from './pages/admin/RLSManagement';
import RoleManagement from './pages/admin/RoleManagement';
import SandboxManagement from './pages/admin/SandboxManagement';
import Observability from './pages/admin/Observability';
import EvalManagement from './pages/admin/EvalManagement';
import AnalysisScenarios from './pages/catalog/AnalysisScenarios';
import Monitoring from './pages/admin/Monitoring';
import TaskMonitor from './pages/admin/TaskMonitor';
import UdfManagement from './pages/admin/UdfManagement';
import ReleaseNotesManager from './pages/admin/ReleaseNotesManager';

function PrivateRoute({ children }: { children: React.ReactNode }) {
  const token = useAuthStore((s) => s.token);
  return token ? <>{children}</> : <Navigate to="/login" />;
}

/** Redirects /analysis/:id and /screen/:id to /page/:id */
function RedirectToPage() {
  const { id, dashboardId } = useParams();
  const targetId = id ?? dashboardId;
  return <Navigate to={`/page/${targetId}`} replace />;
}

/** 旧路由重定向：保留查询串（?tab=evolution 等深链参数原样透传，不能丢） */
function RedirectKeepQuery({ to }: { to: string }) {
  const location = useLocation();
  return <Navigate to={{ pathname: to, search: location.search }} replace />;
}

export default function App() {
  const token = useAuthStore((s) => s.token);
  const refreshUser = useAuthStore((s) => s.refreshUser);
  const { loadPermissions, loaded } = usePermissionStore();
  const theme = useThemeStore((s) => s.theme);

  // 主题在应用根统一生效:首页/登录/工作空间入口等无布局包裹的独立页同样消费主题,
  // 否则它们停留在 :root 默认(暗色)调色板,与系统默认主题脱节
  useEffect(() => {
    applyTheme(theme);
  }, [theme]);
  // 主题包在 UI 字模库被禁用/下架时显式收口(切到可用主题并说明原因),
  // 不允许停在"外壳仍是该主题、图表已回退默认样式"的半截状态
  useThemePackGuard();
  // 当前主题包带 shell 段时，系统外壳（侧栏/背景/主色/字体/圆角）跟随字模库即时联动
  useThemePackShell();

  useEffect(() => {
    if (token && !loaded) loadPermissions();
  }, [token, loaded, loadPermissions]);

  // 身份显示以服务端为准: 启动时按 token 校正 user(防多 tab/多账号 localStorage 串号)
  useEffect(() => {
    if (token) void refreshUser();
  }, [token, refreshUser]);

  return (
    <BrowserRouter>
      {/* 新手引导/版本公告宿主: 需在 router 上下文里导航与读路由, 故与 Routes 平级挂载 */}
      <OnboardingHost />
      <Routes>
        <Route path="/login" element={<Login />} />

        {/* Full-screen pages - outside layout */}
        <Route path="/dashboard/editor/:id" element={<PrivateRoute><DashboardEditor /></PrivateRoute>} />
        <Route path="/screen" element={<PrivateRoute><Screen /></PrivateRoute>} />
        <Route path="/screen/:dashboardId" element={<PrivateRoute><Screen /></PrivateRoute>} />

        {/* 数据看板已收进工作空间: 旧独立看板域(一级入口已移除)仅保留重定向以兼容书签/大屏回跳 */}
        <Route path="/dashboards" element={<PrivateRoute><WorkspaceEntry module="dashboards" /></PrivateRoute>} />
        <Route path="/dashboards/:groupId" element={<PrivateRoute><WorkspaceEntry module="dashboards" /></PrivateRoute>} />
        <Route path="/dashboards/:groupId/:dashboardId" element={<PrivateRoute><WorkspaceEntry module="dashboards" legacyId /></PrivateRoute>} />
        <Route path="/ask" element={<PrivateRoute><WorkspaceEntry module="ask" /></PrivateRoute>} />
        <Route path="/workspace" element={<PrivateRoute><WorkspaceEntry module="workspace" /></PrivateRoute>} />
        <Route path="/ask/:workspaceId" element={<PrivateRoute><WorkspaceBoundary><WorkspaceLayout module="ask" /></WorkspaceBoundary></PrivateRoute>}>
          <Route index element={<Chat />} />
          <Route path="profile" element={<Profile />} />
          {/* 记忆页与 profile 同框架挂载: 下拉菜单在 ask 模式下也必须有入口 */}
          <Route path="memory" element={<MemorySettings />} />
        </Route>

        {/* Workspace mode: /ws/:workspaceId/* */}
        <Route path="/ws/:workspaceId" element={<PrivateRoute><WorkspaceBoundary><WorkspaceLayout /></WorkspaceBoundary></PrivateRoute>}>
          {/* 工作空间默认页：不再写死跳 chat —— 无 workspace:chat 权限的角色会被带进空壳页。
              落点由 Layout 内的菜单守卫按「侧栏顺序里第一个可进项」决定（与 adh_menu_registry sort 同口径）。 */}
          <Route index element={null} />
          <Route path="chat" element={<Chat />} />
          {/* 资产清单: 账号级归档资产(会话产物归档收藏, OSS 托管, 跨工作空间随用户走) */}
          <Route path="assets" element={<WorkspaceAssets />} />
          {/* 任务调度: 定时报告与取数任务(工作空间维度) */}
          <Route path="scheduled" element={<ScheduledTasks />} />
          {/* 数据看板: 组合卡片清单 → 点组合卡直接进该组合的看板详情（…/dashboards/group/:id 为可分享的组合入口，同样跳详情） */}
          <Route path="dashboards" element={<WorkspaceDashboards />} />
          <Route path="dashboards/group/:groupId" element={<WorkspaceDashboardGroup />} />
          <Route path="dashboards/:dashboardId" element={<Analysis />} />
          {/* 报告中心: 报告跟随属主(跨工作空间), 任务产出按版本归集; 会话/手写报告可新建与编辑 */}
          <Route path="reports" element={<ReportsCenter />} />
          {/* 决策建议（消费面）: 看已发布的树、最近判定与命中历史，可手动重算；
              不提供编辑入口——编辑/发布在 /data/decisions（口径资产单一配置面） */}
          <Route path="decisions" element={<DecisionCenter />} />
          {/* 个人设置:在原本的框架(侧边栏/顶栏)下渲染, 非独立全屏页 */}
          <Route path="profile" element={<Profile />} />
          <Route path="memory" element={<MemorySettings />} />
          {/* 仪表盘/可视化大屏菜单: 默认内嵌展示（保留工作空间侧栏），需要播放/轮播时由页面内按钮跳转 /screen/:id */}
          <Route path="page/:dashboardId" element={<Analysis />} />
        </Route>

        {/* Data Platform mode: /data/* */}
        <Route path="/data" element={<PrivateRoute><DataPlatformLayout /></PrivateRoute>}>
          {/* 落地页不写死跳某个子页（可能该角色无此子页权限 → 点进去空壳）：
              由 Layout 内的菜单守卫按「侧栏顺序里第一个可进项」决定 */}
          <Route index element={null} />
          <Route path="datasources" element={<Admin embeddedTab="datasources" />} />
          <Route path="tables" element={<Admin embeddedTab="metadata" />} />
          {/* 本体建模/关系图谱/指标与维度/业务术语/标签管理已迁入独立一级模块「本体平台」
              （/ontology/*，见 docker/mysql/ontology_platform_menu_migration.sql）；旧地址重定向
              并透传查询串，兼容书签与深链 */}
          <Route path="ontology" element={<RedirectKeepQuery to="/ontology/modeling" />} />
          <Route path="evolution" element={<RedirectKeepQuery to="/ontology/evolution" />} />
          <Route path="metrics" element={<RedirectKeepQuery to="/ontology/metrics" />} />
          <Route path="datasets" element={<Datasets />} />
          <Route path="datasets/:id" element={<DatasetDetail />} />
          <Route path="tags" element={<RedirectKeepQuery to="/ontology/tags" />} />
          {/* SQL 示例对已下线（与数据集重合：问答 SQL 的沉淀单位就是数据集），
              菜单/权限点同步退出登记，见 docker/mysql/sql_pairs_retire_migration.sql */}
          <Route path="scenario" element={<AnalysisScenarios />} />
          <Route path="glossary" element={<RedirectKeepQuery to="/ontology/glossary" />} />
          <Route path="quality" element={<QualityOverview />} />
          <Route path="quality/rules" element={<QualityRules />} />
          <Route path="lineage" element={<LineageGraph />} />
          <Route path="standards" element={<Standards />} />
          <Route path="sensitive" element={<SensitiveData />} />
          {/* 数据安全配置: 敏感数据 + RLS 行级安全聚合在数据中台(自 /system/rls 迁入) */}
          <Route path="rls" element={<RLSManagement />} />
          <Route path="sync" element={<SyncTasks />} />
          <Route path="sync/logs" element={<SyncLogs />} />
          <Route path="sync/dag" element={<Navigate to="/data/sync" replace />} />
          <Route path="sync/dag/new" element={<DagEditor />} />
          <Route path="sync/dag/:workflowId" element={<DagEditor />} />
          <Route path="sync/dag-runs/:runId" element={<DagRunDetail />} />
          <Route path="udfs" element={<UdfManagement />} />
          {/* 本体图谱/进化中心已并入独立一级模块「本体平台」的菜单入口（/ontology/*）；
              旧地址重定向兼容书签 */}
          <Route path="knowledge-graph" element={<RedirectKeepQuery to="/ontology/graph" />} />
          {/* 决策建议（配置面）: 决策树是引用指标/维度字典的口径资产, 与本体建模同族, 故在数据中台 */}
          <Route path="decisions" element={<DecisionTreeConfig />} />
          <Route path="playground" element={<Playground />} />
          {/* 个人设置:在数据中台框架下渲染 */}
          <Route path="profile" element={<Profile />} />
          <Route path="memory" element={<MemorySettings />} />
        </Route>

        {/* Ontology Platform mode: /ontology/*（独立一级模块，见 docker/mysql/ontology_platform_menu_migration.sql） */}
        <Route path="/ontology" element={<PrivateRoute><OntologyLayout /></PrivateRoute>}>
          {/* 落地页不写死跳某个子页：由 Layout 内的菜单守卫按「侧栏顺序里第一个可进项」决定；
              模块零权限时 Layout 主区显式提示缺少哪些权限码 */}
          <Route index element={null} />
          {/* 侧栏每个入口都是独立页面（各有自己的页头与画布），不再共用「本体建模」
              页的内嵌页签；关系图谱 / 建模体检自带模型选择器（见 OntologyModelScoped） */}
          <Route path="modeling" element={<OntologyModeling key="ontology-modeling" />} />
          <Route path="graph" element={<OntologyGraphPage />} />
          <Route path="glossary" element={<Glossary />} />
          <Route path="tags" element={<TagsManager />} />
          <Route path="health" element={<OntologyHealthPage />} />
          <Route path="evolution" element={<EvolutionCenter />} />
          {/* 指标与维度：语义层计算逻辑的权威主页（唯一编辑源；自数据中台 /data/metrics 迁入） */}
          <Route path="metrics" element={<MetricsCenter />} />
          {/* 个人设置/记忆：与其它模块框架同口径 */}
          <Route path="profile" element={<Profile />} />
          <Route path="memory" element={<MemorySettings />} />
        </Route>

        {/* 内容中心: /content/*（一级模块, 只做 创作→审核→发布）
            资讯门户是独立模块且尚未开发, 因此这里没有面向读者的阅读页 ——
            /content/preview/:slug 是编排期的稿件预览（不计阅读数, 仅编辑权可见）。
            入口显隐由菜单权限码反查（content:*）, 路由存在不等于能进来。 */}
        <Route path="/content" element={<PrivateRoute><ContentLayout /></PrivateRoute>}>
          {/* 落地页不写死跳某个子页：由 Layout 内的菜单守卫按「侧栏顺序里第一个可进项」决定 */}
          <Route index element={null} />
          <Route path="drafts" element={<MyDrafts />} />
          <Route path="manage" element={<ContentManage />} />
          {/* 「审核发布」已并入「内容管理」（2026-11-13）：旧地址重定向到待审筛选，
              书签与外部链接不失效；菜单登记同步置为 is_active=0 */}
          <Route path="review" element={<Navigate to="/content/manage?status=in_review" replace />} />
          <Route path="taxonomy" element={<ContentTaxonomy />} />
          {/* 知识库文档: 云端 notebook 的目录树查看/编辑（kbdoc:read/write）。
              清单页是卡片，点进去才拉目录树（详情是同一菜单的子路由，不另登记菜单）。
              知识库**管理**（建库/绑 AS-BOT/配凭据）仍在 /system/knowledge-base, 不在这里。 */}
          <Route path="kb-docs" element={<KnowledgeDocs />} />
          <Route path="kb-docs/:kb" element={<KnowledgeDocDetail />} />
          <Route path="preview/:slug" element={<ContentPreview />} />
        </Route>

        {/* System config mode: /system/* */}
        <Route path="/system" element={<PrivateRoute><SystemLayout /></PrivateRoute>}>
          {/* 落地页不写死跳模型中心：由 Layout 内的菜单守卫按「侧栏顺序里第一个可进项」决定 */}
          <Route index element={null} />
          <Route path="users" element={<Admin embeddedTab="users" />} />
          <Route path="models" element={<ModelCenter />} />
          <Route path="mcp" element={<MCPConfig />} />
          {/* MCP 服务旧副本页已退役，保留重定向以兼容书签 */}
          <Route path="mcp-agent" element={<Navigate to="/system/mcp" replace />} />
          <Route path="as-bots" element={<AsBotManager />} />
          {/* 旧 Waker 路由重定向以兼容书签（Waker 已更名为 AS-BOT） */}
          <Route path="wakers" element={<Navigate to="/system/as-bots" replace />} />
          <Route path="skills" element={<SkillsManager />} />
          {/* 旧 Agents 配置页已合并入 AS-BOT 配置,保留重定向以兼容书签 */}
          <Route path="agents" element={<Navigate to="/system/as-bots" replace />} />
          {/* 执行层已合并入模型中心,旧路由重定向以兼容书签 */}
          <Route path="execution-layers" element={<Navigate to="/system/models" replace />} />
          {/* 版本化配置只管 Prompt; MCP 版本化已取消(服务本身由 MCP 配置页管理), skills 版本在 Skills 管理内做 */}
          <Route path="config-versions" element={<VersionedConfigEditor adapters={[createPromptAdapter()]} />} />
          <Route path="notification-channels" element={<NotificationChannels />} />
          <Route path="embeds" element={<EmbedIntegrationPage />} />
          <Route path="report-templates" element={<ReportTemplates />} />
          <Route path="knowledge-base" element={<KnowledgeBase />} />
          {/* 旧本体图路由重定向到本体平台关系图谱 */}
          <Route path="knowledge-graph" element={<RedirectKeepQuery to="/ontology/graph" />} />
          <Route path="settings" element={<Admin embeddedTab="brand" />} />
          {/* 版本公告(顶栏公告面板的数据源, 仅 admin) */}
          <Route path="release-notes" element={<ReleaseNotesManager />} />
          {/* 权限管理 */}
          <Route path="workspaces" element={<WorkspaceManagerV2 />} />
          <Route path="roles" element={<RoleManagement />} />
          <Route path="audit" element={<AuditLog />} />
          {/* 行级安全已迁入数据中台「数据安全配置」(/data/rls), 旧路由重定向兼容书签 */}
          <Route path="rls" element={<Navigate to="/data/rls" replace />} />
          <Route path="sandbox" element={<SandboxManagement />} />
          <Route path="observability" element={<Observability />} />
          <Route path="eval" element={<EvalManagement />} />
          {/* 进化中心已迁入本体平台（/ontology/evolution），旧地址重定向兼容书签 */}
          <Route path="evolution" element={<RedirectKeepQuery to="/ontology/evolution" />} />
          {/* 旧地址重定向: 书签与外部链接不能凭空 404 */}
          <Route path="knowledge-management" element={<Navigate to="/data/scenario" replace />} />
          <Route path="dashboards" element={<Dashboard />} />
          <Route path="dashboards/:dashboardId" element={<Analysis />} />
          <Route path="vis-library" element={<VisLibrary />} />
          <Route path="i18n" element={<I18nManagementPage />} />
          {/* 系统 */}
          <Route path="monitoring" element={<Monitoring />} />
          <Route path="task-monitor" element={<TaskMonitor />} />
          {/* 个人设置:在系统配置框架下渲染 */}
          <Route path="profile" element={<Profile />} />
          <Route path="memory" element={<MemorySettings />} />
        </Route>

        {/* Legacy route redirects */}
        <Route path="/ws/:workspaceId/settings" element={<Navigate to="/system/workspaces" replace />} />
        <Route path="/chat" element={<PrivateRoute><WorkspaceEntry module="ask" /></PrivateRoute>} />
        <Route path="/history" element={<PrivateRoute><Navigate to="/system/observability" replace /></PrivateRoute>} />
        <Route path="/page" element={<PrivateRoute><WorkspaceEntry legacyId /></PrivateRoute>} />
        <Route path="/page/:dashboardId" element={<PrivateRoute><WorkspaceEntry legacyId /></PrivateRoute>} />
        <Route path="/analysis/:id" element={<RedirectToPage />} />
        <Route path="/dashboard" element={<Navigate to="/page" replace />} />

        {/* 工作空间管理仅归属系统配置，旧入口/书签统一重定向 */}
        <Route path="/workspaces" element={<Navigate to="/system/workspaces" replace />} />

        {/* Report view (public/private, auth optional) */}
        <Route path="/report/:reportId" element={<ReportView />} />

        {/* AS-BOT 全屏独立标签页 */}
        <Route path="/as-bot/chat" element={<PrivateRoute><AsBotPanel fullscreen /></PrivateRoute>} />

        {/* Profile: 旧全屏独立路由 → 重定向到数据中台框架下的内嵌页(兼容书签) */}
        <Route path="/profile" element={<Navigate to="/data/profile" replace />} />

        {/* Legacy admin routes redirect to system */}
        <Route path="/admin" element={<Navigate to="/system/settings" replace />} />
        <Route path="/admin/data" element={<Navigate to="/system/datasources" replace />} />
        <Route path="/admin/model" element={<Navigate to="/system/models" replace />} />
        {/* MCP 服务旧副本页（/system/mcp-agent）已退役，书签统一落到现页 /system/mcp */}
        <Route path="/admin/mcp-agent" element={<Navigate to="/system/mcp" replace />} />
        <Route path="/admin/prompts" element={<Navigate to="/system/config-versions" replace />} />

        {/* Other legacy routes */}
        <Route path="/playground" element={<PrivateRoute><Playground /></PrivateRoute>} />

        {/* 首页: 独立地址 /home（模块切换选「首页」的落点与书签地址）。
            根路径 '/' 不再是首页 —— 它是进入「工作空间」的入口（与登录落地同一口径），
            无可访问工作空间时由 WorkspaceEntry 显式呈现状态并给「返回首页」出口。 */}
        <Route path="/home" element={<PrivateRoute><Home /></PrivateRoute>} />
        <Route path="/" element={<PrivateRoute><WorkspaceEntry module="workspace" /></PrivateRoute>} />
        {/* 首页资讯区的落点：面向全体读者（article:read），不进 ContentLayout（那个布局按
            content:* 菜单裁决，只勾读者码的人会直接被布局挡在门外）。 */}
        <Route path="/read/:slug" element={<PrivateRoute><ReadArticle /></PrivateRoute>} />
      </Routes>

    </BrowserRouter>
  );
}
