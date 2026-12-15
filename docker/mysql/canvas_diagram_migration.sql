-- 画布图示能力接线：把 render_diagram 工具与 canvas-diagram 技能绑到产出型 AS-BOT
-- ─────────────────────────────────────────────────────────────
-- 为什么需要它：画布渲染面（前端 DiagramCanvas + 后端 render_diagram）已经落地，
-- 但 AS-BOT 的工具授权是**逐工具白名单**（tools.mcp.render 数组），技能清单也存在 adh_as_bots.skills。
-- 只写代码不改这两处 = 功能存在但模型永远拿不到工具（空承诺），技能正文也永远不会被附带。
--
-- 口径：
-- 1. 只给"会产出交付物"的角色开：admin / analyst / Operations Manager / studio。
--    viewer（只读浏览）与 sales2（业务问答）不开画布产出，避免"能问出图但没人要"的噪音；
--    需要时管理员可在 AS-BOT 配置页自行勾选（本迁移不替他们决定）。
-- 2. 幂等：已含该工具/该技能的行不再改动（NOT JSON_CONTAINS 守卫），可重复执行。
-- 3. 工具与技能必须同批：技能 frontmatter 写了 `requires_any: [render_diagram]`，
--    只加技能不加工具 → 能力门控先把技能踢出 capable，点名也救不回（历史踩坑）；
--    只加工具不加技能 → 模型不知道 spec 不能带色值，画出来的图风格各走各的。
-- 4. 不新增权限码/菜单：画布走既有 render 工具组与 `/api/render-documents*` 读口，
--    图形样式字模属既有「字模库」页（vis:read / vis:manage，menu_key=system:vis-library）。

-- ── 1. 工具授权：render 组追加 render_diagram ────────────────────────────
UPDATE adh_as_bots
SET tools = JSON_SET(
      tools,
      '$.mcp.render',
      JSON_ARRAY_APPEND(JSON_EXTRACT(tools, '$.mcp.render'), '$', 'render_diagram')
    )
WHERE as_bot_key IN ('admin', 'analyst', 'Operations Manager', 'studio')
  AND JSON_EXTRACT(tools, '$.mcp.render') IS NOT NULL
  AND JSON_CONTAINS(JSON_EXTRACT(tools, '$.mcp.render'), '"render_diagram"') = 0;

-- ── 2. 技能绑定：追加 canvas-diagram ────────────────────────────────────
UPDATE adh_as_bots
SET skills = JSON_ARRAY_APPEND(skills, '$', 'canvas-diagram')
WHERE as_bot_key IN ('admin', 'analyst', 'Operations Manager', 'studio')
  AND JSON_VALID(skills)
  AND JSON_CONTAINS(skills, '"canvas-diagram"') = 0;

-- ── 3. 核验（应用后手工执行）────────────────────────────────────────────
-- SELECT as_bot_key,
--        JSON_CONTAINS(skills, '"canvas-diagram"') has_skill,
--        JSON_CONTAINS(JSON_EXTRACT(tools,'$.mcp.render'), '"render_diagram"') has_tool
--   FROM adh_as_bots ORDER BY as_bot_key;
-- 期望：admin / analyst / Operations Manager / studio 两列均为 1；viewer / sales2 均为 0。
