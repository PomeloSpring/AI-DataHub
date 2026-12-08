-- ============================================================================
-- 多跳业务网络能力开通（traverse_business_network）— 幂等，可重复执行
--
-- 为什么需要：`traverse_business_network`（面板标签「业务网络」）归在 `semantic`
--   工具组，与 `knowledge_search`（知识检索）/ `run_semantic_query`（语义查询）
--   同一张卡。代码侧注册（sdk_tools/__init__.py 的 TOOL_SERVER_TOOLS +
--   platform/api/as_bots.py 的 _TOOL_LABELS）只是「可以被勾」，**不代表已授权**：
--   AS-BOT 的工具授权来自 adh_as_bots.tools.mcp 逐工具清单，未写进配置的工具
--   永远不注册给模型（fail-closed）。存量 AS-BOT 都建于本工具上线**之前**，
--   因此必须同批把它补进配置——否则新能力只有管理员手工去编辑器里勾一遍才生效，
--   等于「配了没用」的空承诺（menu-permission-sync 同类缺陷）。
--
-- 判据（只做加法，不覆盖已有配置）：
--   1. 只处理「已有逐工具配置」的行（$.mcp.semantic 存在且是数组）。
--      没有 mcp 键的老行运行时按 groups 整组展开（tool_policy.normalize_tools），
--      semantic 组展开后**天然包含**本工具，无需也不应由 SQL 改写——这类行不动，
--      交由核验清单人工确认（见第 3 节）。
--   2. 只给「已在做数据问答」的 bot 追加：$.mcp.semantic 里已含 knowledge_search
--      或 run_semantic_query。理由是本工具的定位是结构理解（跨对象/多跳），
--      服务的是「这两个对象怎么串起来」这类问题；只勾了目录查询三件
--      （get_metrics/get_glossary/query_by_tags，已归 platform 类）的 bot
--      不做取数问答，给它加结构遍历能力属于超预期扩权。
--   3. 已含本工具的行一律跳过（幂等）；管理员若主动从数组里删掉它，
--      本迁移**不会**把它加回去——不把人的决定改回去。
--
-- 不写 `USE <db>;`：库名只由连接配置决定（本环境 METADATA_DB_DATABASE 可能不是
--   adh），写死库名会让迁移静默打到同实例的另一套 schema，比报错更危险。
-- ============================================================================

-- ----------------------------------------------------------------------------
-- 1. 追加到 semantic 逐工具清单
-- ----------------------------------------------------------------------------
UPDATE adh_as_bots
   SET tools = JSON_ARRAY_APPEND(tools, '$.mcp.semantic', 'traverse_business_network')
 WHERE JSON_TYPE(JSON_EXTRACT(tools, '$.mcp.semantic')) = 'ARRAY'
   AND JSON_CONTAINS(JSON_EXTRACT(tools, '$.mcp.semantic'),
                     '"traverse_business_network"') = 0
   AND (JSON_CONTAINS(JSON_EXTRACT(tools, '$.mcp.semantic'), '"knowledge_search"') = 1
        OR JSON_CONTAINS(JSON_EXTRACT(tools, '$.mcp.semantic'), '"run_semantic_query"') = 1);

-- ----------------------------------------------------------------------------
-- 2. 核验（人工看输出，不自动改数据）
-- ----------------------------------------------------------------------------
-- 2.1 已授权的 bot（期望：所有做数据问答的 bot 都出现，且数组里恰好一个本工具）：
--   SELECT id, name, JSON_EXTRACT(tools, '$.mcp.semantic') AS semantic
--     FROM adh_as_bots
--    WHERE JSON_CONTAINS(JSON_EXTRACT(tools, '$.mcp.semantic'),
--                        '"traverse_business_network"') = 1;
--
-- 2.2 需要人工确认的老行（没有逐工具配置、按 groups 整组展开；运行时已自动包含
--     本工具，但请确认这符合该 bot 的授权意图，不符合就在编辑器里显式保存一次配置）：
--   SELECT id, name, JSON_EXTRACT(tools, '$.groups') AS groups
--     FROM adh_as_bots
--    WHERE JSON_CONTAINS_PATH(tools, 'one', '$.mcp') = 0
--      AND JSON_CONTAINS(COALESCE(JSON_EXTRACT(tools, '$.groups'), JSON_ARRAY()),
--                        '"semantic"') = 1;
--
-- 2.3 幂等性：二次执行应为 0 变更（UPDATE 的 WHERE 守卫保证）。
--   SELECT ROW_COUNT();
