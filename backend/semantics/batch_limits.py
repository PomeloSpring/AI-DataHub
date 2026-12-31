"""语义批量查询单批预算唯一常量真源（纯常量、无依赖）。

约束同时落在：
- 工程规则 `.qoder/rules/security-guardrails.md` §5 与 `ontology-modeling.md` §7；
- Chat 运行时工具 schema/description、模式边界提示与 Skill ref；
- 执行层 SQL 下发源库前的硬校验（fail-loud，禁止静默截断冒充完整结果）。
"""

SEMANTIC_PREVIEW_MAX_ROWS = 200
SEMANTIC_BATCH_MAX_ROWS = 2000
SEMANTIC_BATCH_DEFAULT_ROWS = 1000
SEMANTIC_IN_FILTER_MAX_KEYS = 500
SEMANTIC_INTENTS_MAX_ITEMS = 8
SEMANTIC_BATCH_CONCURRENCY = 4
