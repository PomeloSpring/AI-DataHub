-- 画布类产物的主题接线：给所有 theme_pack 补 `diagrams` 段 + 内置 diagram_style 字模
-- ─────────────────────────────────────────────────────────────
-- 为什么需要它（缺陷由来）：
-- 用户反馈「Qoder 画布生成的流程图/状态机比我们系统好看」。根因不是模型能力，而是渲染面
-- 不吃主题令牌：mermaid 侧长期 `theme:'default'` 硬编码，画布类产物根本没有样式命名空间。
-- 本次把「排版语汇」（节点几何、字号阶梯、连线、编号圆徽、泳道底）收进 UI 字模库：
--   · 主题包新增第三段 `diagrams`（与 charts / widgets 并列、各走各的旋钮白名单）；
--   · 新增 `diagram_style` 分类承载"某套图想单独定风格"的覆盖字模。
-- 前端解析唯一入口：`lib/dashboardDesign.ts: resolveDiagramStyle()`（库优先、快照兜底）。
--
-- 口径（与 .qoder/rules/ui-vis-library-style.md §1/§2 对齐）：
-- 1. 结构类旋钮（节点底/描边/文字/连线/泳道）**从各主题包自身令牌派生**，于是改字模即改画布；
-- 2. 语义档位（start/terminal/error 的描边与文字）引用 CSS 语义变量（--primary / --chart-2 /
--    --destructive）而非色板下标：色板顺序按主题而异，拿 palette[5] 当"异常红"迟早串味；
--    渲染层（lib/diagramTheme.ts: resolveDiagramColors）负责把 var() 解析成实色后再写进 SVG。
-- 3. 幂等：只在 `$.diagrams` 不存在时写入（人工在管理页改过的主题包不被覆盖）；
--    字模用 code 唯一键 upsert。本文件不写 `USE <db>;`（库名由连接配置决定）。

-- ── 1. 主题包补 diagrams 段（缺才写，不覆盖人工已配的）──────────────────────
UPDATE adh_vis_components
SET style_config = JSON_SET(
      style_config,
      '$.diagrams',
      JSON_OBJECT(
        'default', JSON_OBJECT(
          -- 节点：底色/描边/文字取卡片令牌，圆角沿用卡片圆角（与看板卡同一几何语言）
          'nodeFill', COALESCE(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.card.cardBg')), ''), '#ffffff'),
          'nodeStroke', COALESCE(NULLIF(SUBSTRING_INDEX(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.card.cardBorder')), ''), ' ', -1), ''),
                               NULLIF(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.gridColor')), ''), '#E9ECF0'),
          'nodeTextColor', COALESCE(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.card.valueColor')), ''),
                                   NULLIF(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.textColor')), ''),
                                   'hsl(var(--foreground))'),
          -- 必须 CAST 成整数：JSON_EXTRACT 直接塞进 JSON_OBJECT 会落成字符串 "12"，
          -- 前端 num() 判不出数字就退回默认值（字模配了圆角却不生效，实测踩过）
          'nodeRadius', CAST(COALESCE(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.card.cardRadius')), ''),
                                    NULLIF(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.card.borderRadius')), ''), '10') AS UNSIGNED),
          'nodeStrokeWidth', 1,
          'nodePadding', 14,
          'nodeMinWidth', 136,
          'nodeMinHeight', 52,
          'nodeShadow', '0 1px 2px hsl(var(--foreground)/0.10)',
          -- 字号阶梯：图题 > 节点 > 副标题/图例 > 连线标签（统一阶梯是"看着像一个人画的"的主力）
          'titleFontSize', 14,
          'nodeFontSize', 13,
          'labelFontSize', 12,
          'legendFontSize', 12,
          -- 连线与标签：线色用图表色板里的“次要/其它”灰（chart-8），不用文字色
          -- （muted-foreground 当线色偏深，整张图会脏）；标签底取卡片底，与节点同层
          'edgeColor', COALESCE(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.charts.default.axisStyle.lineColor')), ''),
                               'hsl(var(--chart-8))'),
          'edgeWidth', 1.4,
          'edgeCurvature', 0.5,
          'arrowSize', 7,
          'edgeLabelBg', COALESCE(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.card.cardBg')), ''), 'hsl(var(--card))'),
          'edgeLabelColor', COALESCE(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.card.labelColor')), ''),
                                     NULLIF(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.subTextColor')), ''),
                                     'hsl(var(--muted-foreground))'),
          'edgeLabelFontSize', 11,
          -- 转移编号圆徽（状态机/流程图的 ①②③）：主色 soft 底，与系统 soft badge 同一画法
          -- （灰底黑字会和节点同色，分不清谁是编号）
          'badgeBg', 'hsl(var(--primary)/0.10)',
          'badgeColor', 'hsl(var(--primary))',
          'badgeSize', 16,
          -- 泳道 / 分组容器
          'laneBg', COALESCE(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.gridColor')), ''),
                             NULLIF(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.charts.default.axisStyle.gridColor')), ''),
                             'hsl(var(--muted)/0.35)'),
          'laneStroke', COALESCE(NULLIF(SUBSTRING_INDEX(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.card.cardBorder')), ''), ' ', -1), ''), '#E9ECF0'),
          'laneRadius', CAST(COALESCE(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.card.cardRadius')), ''), NULLIF(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.card.borderRadius')), ''), '10') AS UNSIGNED),
          'laneTitleColor', COALESCE(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.card.labelColor')), ''), 'hsl(var(--muted-foreground))'),
          'laneTitleFontSize', 12,
          'lanePadding', 22,
          'groupBg', COALESCE(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.gridColor')), ''), 'hsl(var(--muted)/0.25)'),
          'groupStroke', COALESCE(NULLIF(SUBSTRING_INDEX(COALESCE(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.card.cardBorder')), ''), ' ', -1), ''), '#E9ECF0'),
          'groupTextColor', COALESCE(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.card.labelColor')), ''), 'hsl(var(--muted-foreground))'),
          'legendColumns', 2,
          -- 沿流向（列与列）必须容得下“一条连线 + 一个动作标签”；旧值 56/28 是“字叠字、
          -- 节点贴边”的直接成因（前端 band 布局另有 64/36 下限兜底，两边同口径）
          'ranksep', 92,
          'nodesep', 40,
          -- 语义档位 = 系统图表色板的既有分工（不是外部抄来的配色）：
          -- primary 入口、chart-3 进行中、chart-5 判定、chart-2 完成、destructive 异常；
          -- 只改描边/文字/形状，底色给 8% 淡色，与看板卡片“白底 + 语义色强调”同一语言
          'stateKinds', JSON_OBJECT(
            'start', JSON_OBJECT('fill', 'hsl(var(--primary)/0.08)', 'stroke', 'hsl(var(--primary))', 'text', 'hsl(var(--primary))', 'shape', 'pill'),
            'normal', JSON_OBJECT('shape', 'rect'),
            'decision', JSON_OBJECT('stroke', 'hsl(var(--chart-5))', 'text', 'hsl(var(--chart-5))', 'shape', 'diamond'),
            'pending', JSON_OBJECT('fill', 'hsl(var(--chart-3)/0.08)', 'stroke', 'hsl(var(--chart-3))', 'text', 'hsl(var(--chart-3))', 'shape', 'rect'),
            'terminal', JSON_OBJECT('fill', 'hsl(var(--chart-2)/0.08)', 'stroke', 'hsl(var(--chart-2))', 'text', 'hsl(var(--chart-2))', 'shape', 'pill'),
            'error', JSON_OBJECT('fill', 'hsl(var(--destructive)/0.08)', 'stroke', 'hsl(var(--destructive))', 'text', 'hsl(var(--destructive))', 'shape', 'rect')
          )
        ),
        -- 图型级差异（解析顺序 diagrams.default → diagrams.<kind> → diagram_style 字模 → 显式覆盖）
        'state_machine', JSON_OBJECT('nodeMinWidth', 140, 'nodePadding', 14, 'ranksep', 92, 'nodesep', 40),
        'sequence', JSON_OBJECT('nodeFontSize', 12, 'nodeMinWidth', 128, 'nodeMinHeight', 48, 'nodesep', 56, 'edgeLabelFontSize', 12),
        'architecture', JSON_OBJECT('nodeMinWidth', 150, 'lanePadding', 22, 'ranksep', 80),
        'mindmap', JSON_OBJECT('nodeMinWidth', 132, 'nodeMinHeight', 44, 'ranksep', 88, 'nodesep', 18, 'nodeStrokeWidth', 1),
        'flowchart', JSON_OBJECT('nodeMinWidth', 146, 'ranksep', 92)
      )
    )
WHERE category = 'theme_pack'
  -- 缺段才写；同时**自愈**三类历史坏形状（都是本批自己引入的，不存在覆盖人工配置的风险）：
  -- ① 早期把 nodeRadius 落成字符串 "12"（前端 num() 判不出数字就退默认值）；
  -- ② 几何太紧（ranksep 56 / nodesep 28）导致连线标签叠字；
  -- ③ 语义档位还是“外部参考图”那套（无 pending 档、badgeBg 是白色/灰色而不是主色 soft）。
  -- 已达新口径的包不再重写（人工配过且形状对的不会被抹掉）。
  AND (JSON_EXTRACT(style_config, '$.diagrams') IS NULL
       OR JSON_EXTRACT(style_config, '$.diagrams.default.nodeRadius') IS NULL
       OR JSON_EXTRACT(style_config, '$.diagrams.default.laneRadius') IS NULL
       OR JSON_EXTRACT(style_config, '$.diagrams.default.stateKinds.pending') IS NULL
       OR JSON_TYPE(JSON_EXTRACT(style_config, '$.diagrams.default.nodeRadius')) = 'STRING'
       OR CAST(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.diagrams.default.ranksep')) AS UNSIGNED) < 92
       OR CAST(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.diagrams.default.nodesep')) AS UNSIGNED) < 40
       -- ③ 本批把节点盒收紧（150/16/58 → 136/14/52）：旧值配上一维排开的列，整张图白宽 20%
       OR CAST(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.diagrams.default.nodeMinWidth')) AS UNSIGNED) > 140
       OR CAST(JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.diagrams.default.nodePadding')) AS UNSIGNED) > 14
       OR JSON_UNQUOTE(JSON_EXTRACT(style_config, '$.diagrams.default.badgeBg')) <> 'hsl(var(--primary)/0.10)');

-- ── 2. 内置 diagram_style 字模（可选的**版式**变体，不是第二套配色）────────────
-- 为什么只留一份、且一个色值都不写：主题包已经保证"切主题画布跟着变"，字模要解决的是
-- 「同一主题下这张图想更密/更疏」。早先这里 seed 过 ds_paper / ds_neon_flow，它们把
-- 一套外部参考图的色值（#0037CB/#38AD2A/#D81B60）写死进库 —— 挂上它画布就不再随主题
-- 换装，等于在系统里塞了第二套主题（违反 ui-vis-library-style §1/§3），故同批清掉。
INSERT INTO adh_vis_components
  (code, name, category, chart_type, style_config, description, source, workspace_id, is_active, is_enabled, is_builtin, sort_order)
VALUES
  ('ds_compact', '图形·紧凑排版', 'diagram_style', NULL,
   '{"diagramStyle":{"nodeRadius":8,"nodeStrokeWidth":1,"nodePadding":12,"nodeMinWidth":126,"nodeMinHeight":48,"nodeFontSize":12,"labelFontSize":11,"edgeLabelFontSize":10,"edgeWidth":1.2,"badgeSize":14,"lanePadding":16,"ranksep":72,"nodesep":32,"legendColumns":3}}',
   '更小的节点与更紧的间距、图例三栏：适合塞进报告正文或小卡片里当插图。只改版式几何，配色一律随主题包。',
   'system', 0, 1, 1, 1, 10)
ON DUPLICATE KEY UPDATE
  name = VALUES(name),
  category = VALUES(category),
  style_config = VALUES(style_config),
  description = VALUES(description),
  is_builtin = 1,
  is_enabled = 1;

-- 清掉本批早先种下的"抄外部色板"字模（无存量资产引用：画布文档只存 style_ref 字符串，
-- 解析不到时 resolveDiagramStyle 会回 missing 并落回主题包，不会花屏）。
DELETE FROM adh_vis_components WHERE category = 'diagram_style' AND code IN ('ds_paper', 'ds_neon_flow');

-- ── 3. 核验（应用后手工执行）────────────────────────────────────────────
-- SELECT code, JSON_LENGTH(JSON_EXTRACT(style_config,'$.diagrams')) segs
--   FROM adh_vis_components WHERE category='theme_pack' ORDER BY code;      -- 期望每行 segs >= 6
-- SELECT code, name, is_active, is_enabled FROM adh_vis_components
--   WHERE category='diagram_style' ORDER BY sort_order;                     -- 期望 1 行内置（ds_compact）
