---
trigger: always_on
description: 运维脚本与运行代码分域：backend/scripts 只留启动链消费的文件（services.conf/frontend_port.sh/start-service.sh）；人工运维入口放仓库根 ops/（**已 gitignore、本地不入库**，零 import 反哺）；一次性脚本只落 temp/（跑完即删）。运行时代码不得 import ops、交付物不得依赖 ops；删除/移动脚本前必须 grep 引用并同批修注释/测试。
---

# 运维脚本卫生（目录边界 + 临时脚本生命周期）— 强制规范

> 判据只有一句：**项目运行不需要的东西，不许住进 `backend/`**。`backend/` 是运行时包
> （`backend.app.serve` 单进程承载全部契约端口，Docker 镜像 `COPY backend/` 直接进容器），
> 混进只有人手工跑一次的维护脚本，会让"看得见就以为要被调用/不敢删/注释与测试持续指向不存在实现"的僵尸代码长期滞留在运行包里。

## 1. 目录职责：三个落点，互不越界

| 落点 | 只允许放什么 | 判定 | 示例 |
|---|---|---|---|
| **`backend/scripts/`** | **① 启动链必需**：被 `start-all.sh` / `stop-all.sh` / `kill-ports.sh` / `setup-local.sh` / 模块 `start.sh` 直接 `source`/`exec` 的文件 | 删了服务起不来 | `services.conf`（端口唯一权威登记）、`frontend_port.sh`、`start-service.sh` |
| **`ops/`**（仓库根，**已 gitignore、本地不入库的工作区**） | **② 人工运维入口**：人工按需执行、每次跑都可能有新产出 | 不在启动链、不被运行时代码 import、**不进版本库** | `build_*_ontology.py`、`seed_eval_*.py`、`refresh_system_ontology.py`、`register_es_datasource.py`、`deploy_contract_bindings.py`、`check_alias_projection.py`、`sync_ontology_to_mirror.py`、`probe_sls_*`（被代码注释当取证源引用） |
| **`temp/`**（仓库根，**已 gitignore、不进版本库**） | **③ 临时/一次性脚本**：探针、验证、调试、一次性迁移/回填/修复、临时推送 | 只为这一次任务存在 | `_probe_*`、`_tmp_verify_*`、`_dbg_*`、`migrate_*`、`backfill_*`、`repair_*` |

**硬约束**：

1. `backend/scripts/` **不得新增任何** py/运维脚本（`build_*`/`seed_*`/`probe_*`/`check_*`/`migrate_*`/`_tmp_*` …）；
   现存只有上表三个启动链文件，新增一类文件前先问：**启动链 `source` 它吗？** 不 source 就去 `ops/`。
2. `ops/` 只放**可重复**的运维入口：一次性脚本执行完必须落回 `temp/` 并在核验后删除，不进 `ops/` 存档。
3. **`/ops/` 不入库（用户口径：这些是临时脚本）**：不进 `git add`、不进提交、不被 `git mv` 进索引；
   项目交付物**不得依赖**它——`tests/` 里要锁这些脚本的口径时，一律 `pytest.importorskip("ops.<模>")`
   （别的机器上没有 `ops/`，硬 import 会让测试集在别人的克隆上直接红），文案/注释里的 `ops/...` 只作口径溯源。
4. 临时脚本唯一落点是 `temp/`；`.gitignore` 必须用**带路径**的规则（`/temp/`、`/ops/`、`/scripts/`），
   **禁止裸目录名**（裸 `scripts` 曾把 `backend/scripts/**` 整个吞掉，见 `common_pitfalls`）——同理不得裸写 `ops`。
5. 依赖方向严格单向：`ops` → `backend`（服务层/语义层）。`backend/app`、`backend/modules`、`backend/core`、
   `backend/semantics` 一律**不得** `from ops import ...`；`backend/` 内出现 `import ops` 即违规（运维工具变运行依赖，打包/部署连带失败）。
6. 脚本之间互相 import 允许（如 `build_app_usage_ontology` 复用 `claim_ontology_tables_as_products`），一律 `from ops import ...`。

**② 类脚本的边界**：允许存在不等于允许刷数——只做编排与调用（循环调接口、批量重放、巡检对账），不得自己拼 `INSERT/UPDATE/DELETE` 直写业务表/派生表把结果「造」出来（见 `product-capability-first.md`）。

## 2. 迁移真源是 SQL，不是 py 脚本

- **schema / 枚举 / 列语义等结构性变更**：真源 = `docker/mysql/*_migration.sql`（幂等、可重复执行），
  这是新环境唯一的建库路径；**禁止**只写一个 `migrate_xxx.py` 就算完成迁移。
- 数据搬运型回填（跨表推导、批量改写业务数据）无法用纯 SQL 表达时，才允许写一次性 py 脚本，
  落到 **`temp/`**；其**判定口径必须附在迁移 SQL 注释里**（值域/判据/边界），脚本执行完即删。
- py 迁移脚本**不写库名**（不得 `USE adh;`），库由连接配置决定；"已生效"只能按目标库现状核验，
  不以脚本退出码/打印为凭。

## 3. 脚本编写规范（`ops/` 内的才需要长期维护）

- **dry-run 默认、`--apply` 才写库**；幂等（二次执行报 0 处变更）。
- 文件头 docstring 三段固定：**为什么需要它**（不是"脚本说明"而是缺陷/口径由来）、**用法**、**幂等/边界**（哪些行会被跳过、为什么宁缺勿错）。
- 执行方式统一 `venv/bin/python -m ops.<模块>`（仓库根目录，`ops/__init__.py` 使其成为包）；
  脚本内推仓库根用 `os.path.dirname(__file__)/..`（**在 `ops/` 下只退一层**，勿照抄旧的 `..`/`..`）。
- **凭据不进代码/不进 git**：需要口令/API Key 的登记一律走环境变量 + 脚本内 `get_datasource_conn` 解析
  （`register_es_datasource.py` 是正例：正因为凭据不能进迁移 SQL 才用脚本）。

## 4. 删除/移动与退役纪律（防悬空引用）

删除或搬动任何脚本前，必须逐条完成：

1. `grep -rn "<脚本名>"` 全仓核对引用面：`tests/`、`docker/mysql/*.sql` 注释、运行时代码注释/docstring、
   `.qoder/rules|skills`、`docs/`、`SKILL.md`、`frontend/src`（提示文案与断言）；
2. **同批**修改所有引用（路径改成 `ops/...`，或改为"已一次性落实（脚本已下线）"的现状描述，不得留悬空路径）；
3. 若有测试**直接 import 该脚本**（如锁迁移幂等/口径同源的用例），改为 `pytest.importorskip("ops.<模>")`
   再取私有函数——`ops/` 不入库，硬 import 会让别人的克隆 collect 阶段直接炸；
   脚本本身退役则该用例前提已不存在，**同批删除**，不得保留对已删文件的 import。
4. 删除/移动后跑 `python -m py_compile ops/*.py` + `venv/bin/python -m ops.<模> --help` 冒烟 + 受影响用例。

保留判据（宁可保留）：被**运行期用户可见报错**指引的（如 `ops/migrate_report_content_to_oss.py`
被 `report_service` 的报错文案指名，文案同时注明“本地运维脚本、不随仓库分发”）、被**测试 import 私有函数锁口径**的（如 `ops/backfill_dict_target_table.py`）、
被**代码注释/规则当取证源**引用的（如 `ops/probe_sls_mask_functions.py` 对应 mask 表达式分方言族）、
**跨环境仍需重放**的（如 `ops/migrate_workspace_user_paths.py` 的数据目录迁移）。

## 5. 命名约定（按用途区分，让人一眼看出寿命）

- 一次性/临时（**写 `temp/`，用完即删**）：`migrate_*` / `backfill_*` / `repair_*` / `retire_*` /
  `_tmp_*` / `_probe_*` / `_dbg_*` / `_verify_*`；
- 人工运维入口（**写 `ops/`，本地不入库**）：`build_*`（建本体/资产）、`seed_*`（播种评测/内容）、
  `check_*` / `audit_*`（只报告不自动改）、`refresh_*`、`deploy_*`、`register_*`、`provision_*`、`rotate_*`、`sync_*`（跨环境资产同步）。
  这些**不提交**：需要在这台机器上再跑就留着，不需要就删（git 历史里已提交过的版本仍可考古）。
  实机探针若需要长期留档复用，按 `check_*`/`audit_*` 命名并写清口径；只跑一次取证的探针仍按临时脚本落 `temp/`。
- 临时草稿**唯一落点**是仓库根目录 `temp/`（已在 `.gitignore` 里以 `/temp/` 钉住）；`ops/` 同样以 `/ops/` 钉住。
  也不得往 `logs/`（日志目录）塞脚本。

## 6. 自查清单（提交前逐条回答）

- 我新增的脚本属于 ① ② 还是 ③？① 才能进 `backend/scripts/`；② 落 `ops/`（不提交）；③ 落 `temp/` 且执行完**删除**？
- `ops/` 有没有混进一次性迁移/回填/探针？有就移走或删除；有没有 `git add` 了 `ops/`？（有就 `git reset -- ops`）
- `backend/` 内是否出现 `from ops import ...`（含运行时代码与模块 `start.sh` 之外的引用）？
- `tests/` / `docs/` / 运行时代码是否**硬依赖** `ops/`（能跑不代表别人能跑：`ops/` 不入库，依赖处必须 `importorskip` 或改为不依赖）？
- 结构性变更是否同时有 `docker/mysql/*_migration.sql`（新环境能起来）？
- 删/移脚本后全仓 grep 是否零悬空引用？测试集是否仍可收集（无 import 已删模块）？
- 脚本是否 `--apply` 才写库、二次执行 0 变更？docstring 是否写了"为什么"而不只是"做什么"？
- 有没有把凭据/连接串写进脚本或迁移 SQL？

## 7. 反模式速查

- ❌ 把 `build_*` / `seed_*` / `probe_*` / 一次性迁移写进 `backend/scripts/`（运行包里混入人工脚本，镜像与注释长期误导）；
- ❌ 让运行时代码 `from ops import ...`（把运维工具变成运行依赖，打包/部署连带失败）；
- ❌ 把一次性迁移脚本常驻 `ops/` 并配一个"锁幂等"的测试（脚本早已跑完，测试只是在养僵尸）；
- ❌ 把 `ops/` 提交进仓库（用户口径：那是临时脚本，`/ops/` 已 gitignore）；
- ❌ 让 `tests/` 硬 `from ops import ...`（本人机器绿、别人克隆 collect 就炸，必须 `importorskip`）；
- ❌ 在 `temp/` 之外（根目录散落、`logs/`、`backend/scripts/`）放临时脚本；
- ❌ 只写 py 迁移脚本、不留 SQL（新环境建不起来，且无法审计口径）；
- ❌ 删/移脚本不修注释/测试/文案引用（报错文案指向不存在的路径，测试 import 直接炸）；
- ❌ 用裸 `scripts` / 裸 `ops` 规则"隐藏"目录（会静默吞掉别处同名目录，别人拉下来启动即报找不到文件）；
- ❌ 一次性脚本里写死库名 `USE adh;`（环境库是 `adh2` 时必须静默打错 schema）。
