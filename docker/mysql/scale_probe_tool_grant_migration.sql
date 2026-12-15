-- ============================================================================
-- 数据量级实时探量工具开通（probe_object_scale）— 幂等，可重复执行
--
-- 为什么需要：线上会话 1783069459386（「AS100 的设备性能分析」）的根因是**取数策略
--   建在被高估的元数据水位上**——`adh_table_info` 里那张 9,031,245 行的明细表登记为
--   `size_class='small'` / `est_rows=2274`（同步于两个月前），护栏预检空转，模型据此
--   发了一个没有任何时间谓词的跨对象 JOIN，两次各烧满 30s 读超时，对外还被脱敏成
--   「数据源不可用，建议稍后重试」，于是同一姿势重发第三次。
--   代码侧新增了 `run_semantic_query` 的 `needs_probe` 回抛与 `probe_object_scale`
--   （只走统一治理执行口的 COUNT 探量），但 AS-BOT 的工具授权是 fail-closed 的
--   逐工具清单：`sdk_tools/__init__.py` + `_TOOL_LABELS` 只让它「可以被勾」，
--   不写进 `adh_as_bots.tools.mcp.semantic` 就永远不注册给模型 —— 回抛给模型的
--   「先 probe_object_scale 探量」会变成调不到工具的空承诺（menu-permission-sync 同类缺陷）。
--
-- 判据（只做加法，不覆盖已有配置）：
--   1. 只处理「已有逐工具配置」的行（$.mcp.semantic 存在且是 ARRAY）。
--      没有 mcp 键的老行运行时按 groups 整组展开（tool_policy.normalize_tools），
--      semantic 组展开后天然包含本工具，不需要也不应由 SQL 改写。
--   2. 只给**已经在做语义取数**的 bot 追加：$.mcp.semantic 里已含 run_semantic_query。
--      理由：本工具唯一的服务对象是 `needs_probe` 回抛（该回抛只可能来自
--      run_semantic_query）；只勾目录/检索类工具的 bot 拿不到 needs_probe，
--      给它加一个下发 COUNT 到数据源的能力属于超预期扩权。
--   3. 已含本工具的行一律跳过（幂等）；管理员若主动从数组里删掉它，本迁移**不会**
--      加回去——不把人的决定改回去。删掉后 needs_probe 仍然回抛，但模型会按
--      SKILL.md 的约定改为「不猜量级，直接收窄区间或如实说明量级未知」。
--
-- 安全边界（不改代码就已经收紧，这里只是登记说明）：
--   探量 SQL 只有 `COUNT(*)` 与按时间维的 `SUM(CASE ...)`，不返回数据行；执行仍经
--   `core/governed_query.governed_execute` → 敏感基线 / RBAC / RLS 列级与行级改写，
--   身份由服务端 ExecutionContext 注入；超时预算 `_PROBE_TIMEOUT_SEC = 12` **低于**
--   取数缺省 30s（收紧而非后门）。
--
-- 不写 `USE <db>;`：库名只由连接配置决定（本环境 METADATA_DB_DATABASE 可能不是
--   adh），写死库名会让迁移静默打到同实例的另一套 schema，比报错更危险。
-- ============================================================================

-- ----------------------------------------------------------------------------
-- 1. 追加到 semantic 逐工具清单
-- ----------------------------------------------------------------------------
UPDATE adh_as_bots
   SET tools = JSON_ARRAY_APPEND(tools, '$.mcp.semantic', 'probe_object_scale')
 WHERE JSON_TYPE(JSON_EXTRACT(tools, '$.mcp.semantic')) = 'ARRAY'
   AND JSON_CONTAINS(JSON_EXTRACT(tools, '$.mcp.semantic'),
                     '"probe_object_scale"') = 0
   AND JSON_CONTAINS(JSON_EXTRACT(tools, '$.mcp.semantic'),
                     '"run_semantic_query"') = 1;

-- ----------------------------------------------------------------------------
-- 2. 核验（人工看输出，不自动改数据）
-- ----------------------------------------------------------------------------
-- 2.1 已授权的 bot（期望：所有能跑 run_semantic_query 的 bot 都出现，且数组里恰好一个）：
--   SELECT id, name, JSON_LENGTH(JSON_EXTRACT(tools, '$.mcp.semantic')) AS n
--     FROM adh_as_bots
--    WHERE JSON_CONTAINS(JSON_EXTRACT(tools, '$.mcp.semantic'),
--                        '"probe_object_scale"') = 1;
--
-- 2.2 应当出现却缺席的 bot（期望 0 行；有行说明该行没有逐工具配置，见 2.3）：
--   SELECT id, name
--     FROM adh_as_bots
--    WHERE JSON_CONTAINS(JSON_EXTRACT(tools, '$.mcp.semantic'),
--                        '"run_semantic_query"') = 1
--      AND JSON_CONTAINS(JSON_EXTRACT(tools, '$.mcp.semantic'),
--                        '"probe_object_scale"') = 0;
--
-- 2.3 老行（无逐工具配置，靠 groups 整组展开，运行时已含本工具）——确认这符合该 bot
--     的授权意图，不符合就在编辑器里显式保存一次配置：
--   SELECT id, name, JSON_EXTRACT(tools, '$.groups') AS groups
--     FROM adh_as_bots
--    WHERE JSON_CONTAINS_PATH(tools, 'one', '$.mcp') = 0
--      AND JSON_CONTAINS(COALESCE(JSON_EXTRACT(tools, '$.groups'), JSON_ARRAY()),
--                        '"semantic"') = 1;
--
-- 2.4 幂等性：二次执行应为 0 变更（UPDATE 的 WHERE 守卫保证）。
--   SELECT ROW_COUNT();
