"""Dataset Service — BI 治理建模层（语义对象 × SQL 双定义）。

语义对象 × SQL 是**双定义**(非二选一): 执行 SQL 是查询的实际执行通道; 本体对象绑定供语义层
检索/业务口径(字段随本体自动演进)。两者可互相转换:
- compile_from_semantic: 语义意图 → 编译 SQL(固化为执行定义)
- extract_from_sql:      执行 SQL 输出列 → 语义字段映射建议(未命中回抛待映射)

ES 不再是独立的定义类型（内置通道已随阶段三退役）：ES 数据集就是 `source_type='sql'`
+ 挂在 `db_type='es'` 的数据源上，**与 SQL 源同一个治理口**（列级屏蔽/脱敏编译进正文、
行级策略 AND 进顶层 WHERE、审计同样落）。差别只在正文形状与翻页手法：ES SQL 无派生表/
无 OFFSET，所以不套 `_ds_base` 壳、翻页走 `search_after` 游标（见 `_query_es_on_source`）。
执行通道判定只有一个口径：`execution_is_es`（与取数分派同源，不得在消费侧另推一套）。

数据集同时是平台内**唯一的"可信任预制 SQL"载体**：语义层编译不出的形状（漏斗/路径
的两级聚合、窗口函数、自关联）由数据集正文承担，参数与输出列由声明约束；
具体编译在 `semantics/dataset_compiler.py`（与语义层 planner 共用同一实现）。

取数契约(数据护城河):
- 有执行 SQL: 保存即只读校验 → 参数渲染/输出列聚合编译 → 行级 scope 子查询包裹
  → governed_execute(敏感基线+RLS+审计)
- 仅语义对象: intent → resolve_binding → plan → execute_semantic(七闸门链, 与 Chat 同源)
  与 `governance` 标注 + 落审计 —— 这是"行为可区分"的强制底线，UI 不标注不等于不记。
- 身份只信服务端 JWT 解析后传入; 无可信身份 fail-closed(NoIdentityError 向上传播)。
- 数据集级行范围"只收紧不放宽": 与用户查询条件 AND 合并, 叠加在 RLS/敏感屏蔽之上。
  ES 型数据集**不得配行级 scope**（靠子查询包裹注入，ES 不成立），保存时直接拒。
- 可见性由角色授权裁决(adh_role_dataset_access): admin 全可见, 其余 fail-closed。
"""
from __future__ import annotations
from backend.common.role_names import is_admin_role

import copy
import json
import logging
import re
import threading
from typing import Callable

from backend.common.db import execute_query, execute_write
from backend.core.governed_query import NoIdentityError

logger = logging.getLogger(__name__)

# 字段名白名单(scope 拼接 SQL 用, 防注入): \w 含中文/字母/数字/下划线(语义层维度名常为中文),
# 不匹配反引号/引号/分号/空白等注入字符
_FIELD_RE = re.compile(r"^\w{1,64}$")
# scope/查询 op 白名单(与语义层 intent filters 对齐)
_OPS = {"eq", "ne", "gt", "gte", "lt", "lte", "in", "like"}
_DEFAULT_LIMIT = 200
# 单次取数的行数硬上限：不分页（统计展示型数据集）时一次最多回这么多行。
# 2026-11-11 拍板由 2000 收到 1000：表值图真分页上线后，这个值只管“不分页的整结果集”
# 该不该继续往浏览器里堆，不再承担“假装分页时多拉点”的角色。
_MAX_LIMIT = 1000
# SQL 源内层保底 LIMIT(外层 scope 过滤前不移析过多行)
_INNER_LIMIT = 5000
# 执行阶段失败对外统一文案(原始报错仅进服务端日志, 护栏 §7)
_EXEC_FAIL_HINT = ("取数在执行阶段失败(通常是数据源连接/凭据不可用)。"
                   "请在数据集基本信息中选择可用的执行数据源或稍后重试, 勿向用户展示连接细节。")

# 确定性失败的面向人文案（数据集页/看板/报表看到的是这里，不是 LLM 工具提示）。
# 判类口径复用 `semantics.contract.classify_exec_failure`（单一真源，不对错因文本
# 再写一套正则）；旧写法把**每一个**执行失败都说成“连接/凭据不可用，稍后重试”，
# 而方言不符/表列不存在是重试永远复现的缺陷，看板会一直转圈到有人去看 SQL 为止
# （历史缺陷：会话 1783069459277）。
_EXEC_FAIL_HINT_BY_CATEGORY = {
    "sql_dialect": ("SQL 与所选执行数据源的方言不匹配，被服务端拒绝。重试不会好："
                    "请核对该数据集的执行数据源是否就是数据实际所在的那个源，"
                    "并按该源方言重写标识符引号/时间函数。"),
    "missing_object": ("所选执行数据源里找不到本次查询引用的表或列。重试不会好："
                       "请在数据集基本信息里改选正确的执行数据源，或先做一次元数据同步再核对表名。"),
    "sql_shape": ("查询的聚合形状被数据源拒绝：SELECT 里的非聚合列既没进 GROUP BY，也没套聚合函数。"
                  "重试不会好：请在数据集字段定义里核对度量的聚合方式（正文已预聚合的列"
                  "不要再按维度二次聚合），或取消本次维度+度量的组合。"),
    # 2026-12-30 补齐：上游 `classify_exec_failure` 已判出 query_timeout/ambiguous_column，
    # 但这里漏配映射时兜底成了“连接/凭据不可用”，把超时说成凭据问题误导用户排查。
    "query_timeout": ("查询已下发到数据源执行，但在读超时预算内未返回结果（这不是数据源连接或凭据问题）。"
                      "请缩小时间范围或减少筛选区域后重试；若收窄后仍超时，请联系管理员优化该数据集的汇总口径。"),
    "ambiguous_column": ("查询结果中存在无法唯一确定的同名列（确定性查询配置问题，重试不会恢复）。"
                         "请检查数据集正文的关联字段并给列加上表别名限定后重试。"),
}


# 抛错方自带“已脱敏且面向人”文案的错因类别（与 `semantics.execute.execute_sql` 的透传口径同源）：
# 这些类别不进 `_EXEC_FAIL_HINT_BY_CATEGORY` 分类，原样下发抛错方的文案。
_EXEC_PASSTHROUGH_CATEGORIES = ("es_business", "capacity_queue", "mysql_partner")


def _exec_category_of(exc) -> str:
    """从异常上取错因类别（抛错方在原始引擎异常还在手上时已分好）。

    两个载体同一含义：`governed_query` 的 `RuntimeError.exec_category`（raw SQL 路）与
    `SemanticError.detail['failure_category']`（语义路）。拿不到时回 ''，由调用方再按原文判。
    实现单一真源在 `semantics.contract.failure_category_of`（探量工具等同源消费），
    本处只保留旧调用名，避免两处各写一份 getattr 链而漂移。
    """
    from backend.semantics.contract import failure_category_of

    return failure_category_of(exc)


def _exec_fail_text(reason: str, db_type: str = "", category: str = "") -> str:
    """执行失败 → 面向人的可操作文案（按错因分类；抖动类保留原有默认源提示）。

    `category` 非空时直接用它：分类只在原始异常那里做一次。旧写法是下游拿
    `str(e)` 再猜一遍，而 raw SQL 路的 `str(e)` 已是 `governed_query` 翻译好的中文，
    判据（1054 / does not exist 等英文标记）必失配 → 确定性缺表失败被说成
    “连接/凭据不可用，稍后重试”（2026-11-10 现网：两个遗留看板 9 张图就这么被误判）。
    """
    cat = str(category or "").strip()
    if cat in _EXEC_PASSTHROUGH_CATEGORIES:
        # 抛错方已声明“文案脱敏且面向人”（`es_client.EsError` / `EsPagingUnsupported` /
        # `query_gate.QueryQueueTimeout`）：这类文案给的就是可操作下一步（开放范围清单 /
        # 收窄时间窗 / 关闭数据集分页 / 排队中请稍后重试），再分类套一句通用提示会把
        # 排查方向指错（no-silent-degradation：可诊断）。
        # 尤其容量退让不能退成“连接/凭据不可用”：用户看到的应该是“在排队”，
        # 管理员看到的应该是“可以收紧这个源的并发上限”，而不是去查网络。
        return str(reason or "").strip() or _EXEC_FAIL_HINT
    if not cat:
        from backend.semantics.contract import classify_exec_failure

        cat, _llm_hint = classify_exec_failure(str(reason or ""), db_type)
    return _EXEC_FAIL_HINT_BY_CATEGORY.get(cat) or _EXEC_FAIL_HINT

# 口径来源(DDL 见 docker/mysql/dataset_origin_column_migration.sql)：只由服务端写入，
# 人工在数据集页编辑不得改它——"这份口径是人写的还是 AI 会话产物收编来的"必须可查、
# 可筛、可审计，所以是独立列而不是 description 自由文本(自由文本会被改写导致来源消失)。
DATASET_ORIGINS = {"manual", "chart_backfill", "ai_session"}
ORIGIN_LABELS = {"manual": "人工定义", "chart_backfill": "看板收编", "ai_session": "AI 会话产物"}


def normalize_origin(value) -> str:
    """来源取值归一：未识别/为空一律按 manual（存量默认），不猜第三种来源。"""
    origin = str(value or "").strip().lower()
    return origin if origin in DATASET_ORIGINS else "manual"


def canonical_origin_filter(origin: Any) -> str:
    """把「来源」筛选值归一：`''` = 不限，否则必须是 DATASET_ORIGINS 之一。

    来源只由服务端写入（人工定义 / 看板收编 / AI 会话产物），筛选值必须白名单化；
    未知值显式拒并给候选，不得静默当“不限”——否则“筛过了但空清单”会被误读成
    “没有数据集”（no-silent-degradation）。
    """
    raw = str(origin or "").strip().lower()
    if raw in ("", "all"):
        return ""
    if raw in DATASET_ORIGINS:
        return raw
    raise ValueError(
        f"不支持的来源筛选：{origin or '(空)'}；可选 "
        + " / ".join(f"{k}（{v}）" for k, v in ORIGIN_LABELS.items())
        + "，或留空表示不限")


# 取数方式（`source_type`）就是清单「来源」列展示的那一位：sql=执行 SQL、semantic=语义对象、
# both=两种定义并存（运行时优先走 SQL）。筛选按**行上显示的值精确匹配**——不把 both 并进
# semantic/sql：否则“筛语义、行上却写语义 + SQL”，用户没法用结果核验筛选。
DATASET_SOURCE_TYPES = {"sql", "semantic", "both"}
SOURCE_TYPE_LABELS = {"sql": "SQL", "semantic": "语义对象", "both": "语义 + SQL"}


def normalize_source_type(value) -> str:
    """存量值归一到当前三档：历史 `es`（内置通道标记，已退役）与空值一律当 sql。"""
    st = str(value or "").strip().lower()
    return st if st in DATASET_SOURCE_TYPES else "sql"


def canonical_source_type_filter(value) -> str:
    """取数方式筛值归一：`''`/`all` = 不限，否则必须是 DATASET_SOURCE_TYPES 之一。

    未知值显式拒并给候选，不得静默当“不限”（筛过了却空清单会被误读成没有数据）。
    """
    raw = str(value or "").strip().lower()
    if raw in ("", "all"):
        return ""
    if raw in DATASET_SOURCE_TYPES:
        return raw
    raise ValueError(
        f"不支持的取数方式筛选：{value or '(空)'}；可选 "
        + " / ".join(f"{k}（{v}）" for k, v in SOURCE_TYPE_LABELS.items())
        + "，或留空表示不限")


# 数据集标签（DDL 见 docker/mysql/dataset_tags_migration.sql）：自由文本分类，
# 用于标记业务域（如「售后域」）、物化目的（如「大屏物化」）、共享范围等，
# **只做检索/归类**：不参与取数、不参与可见性/权限裁决（那仍是 owner/visibility/角色授权）。
# JSON 数组存储；pymysql 回读为字符串，读路径一律经 normalize_tags 归一。
MAX_DATASET_TAGS = 12
MAX_TAG_LENGTH = 32


def normalize_tags(value) -> list[str]:
    """标签归一（**容错读路径**）：字符串/JSON 字符串/数组 → 去空去重、保持原顺序、截断上限。

    读存量行时不得因历史脏值抛错（那会让整个清单 500）；写路径的越界校验由
    `validate_tags` 显式拒绝（fail-loud）。
    """
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        parsed = _parse_json(text, None) if text[:1] in ("[", "{") else None
        items = parsed if isinstance(parsed, list) else [text]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        return []
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        tag = item.strip()
        if not tag or tag in out:
            continue
        if len(tag) > MAX_TAG_LENGTH:
            tag = tag[:MAX_TAG_LENGTH]
        out.append(tag)
        if len(out) >= MAX_DATASET_TAGS:
            break
    return out


def validate_tags(value) -> list[str]:
    """写路径标签校验：格式/长度/数量越界**显式拒绝**，不静默截断后入库。"""
    if value is None:
        return []
    if not isinstance(value, (list, tuple, str)):
        raise ValueError("标签必须是字符串数组")
    if isinstance(value, str):
        text = value.strip()
        if text[:1] == "[":
            parsed = _parse_json(text, None)
            if not isinstance(parsed, list):
                raise ValueError("标签必须是字符串数组")
            raw_items = parsed
        else:
            raw_items = text.split(",")
    else:
        raw_items = list(value)
    tags: list[str] = []
    for item in raw_items:
        if not isinstance(item, str):
            raise ValueError("标签必须是字符串数组")
        tag = item.strip()
        if not tag:
            continue
        if len(tag) > MAX_TAG_LENGTH:
            raise ValueError(f"单个标签最多 {MAX_TAG_LENGTH} 个字符: {tag[:MAX_TAG_LENGTH]}…")
        if tag not in tags:
            tags.append(tag)
    if len(tags) > MAX_DATASET_TAGS:
        raise ValueError(f"单个数据集最多 {MAX_DATASET_TAGS} 个标签（当前 {len(tags)} 个）")
    return tags


def parse_tag_filter(value) -> list[str]:
    """筛选入参 → 标签列表（支持逗号分隔字符串或数组；空值 = 不筛）。"""
    if value in (None, "", []):
        return []
    if isinstance(value, (list, tuple)):
        items = list(value)
    else:
        items = str(value).split(",")
    out: list[str] = []
    for item in items:
        tag = str(item or "").strip()
        if tag and tag not in out:
            out.append(tag)
    return out


# 归属与可见性（DDL/回填见 docker/mysql/dataset_ownership_visibility_migration.sql）：
#   private    仅属主可见（admin 在管理面可见可编辑）—— chat / Playground 等个人产物
#   workspace  角色授权可见（adh_role_dataset_access）—— 内置/人工建模、已显式共享
#   public     保留枚举位但**未启用**：页面不提供开关，裁决也不因它放行（避免提前开一个
#              没有产品口径的口子；将来启用时必须同批改 dataset_visible_to 与用例）。
DATASET_VISIBILITIES = ("private", "workspace", "public")
VISIBILITY_LABELS = {"private": "仅创建者", "workspace": "按角色共享", "public": "全体可见"}


def normalize_visibility(value, default: str = "workspace") -> str:
    """可见性取值归一：未识别/为空按 default（存量行历史上等价于 workspace）。"""
    v = str(value or "").strip().lower()
    return v if v in DATASET_VISIBILITIES else default


def default_visibility(identity: dict) -> str:
    """新建数据集的默认可见性（服务端裁决，不信请求体）。

    管理员在数据集页建的是**系统内置/治理资源**，按角色分发（workspace，存量口径）；
    其余人建的是**个人产物**（chat/Playground 渠道同理），默认只给属主（private），
    要给同角色用必须走显式共享（`set_dataset_sharing`），不得靠补授角色“顺带”共享。
    """
    return "workspace" if is_admin_role(identity.get("role")) else "private"


def dataset_visible_to(ds: dict, identity: dict,
                       allowed_ids: set | None = None) -> bool:
    """数据集可见性**唯一裁决**（清单/详情/取数/挂图共用，不得另写一套）。

    - 无可信身份 → 不可见（fail-closed，护栏 §2）；
    - `identity.role_id`（嵌入按角色绑定）→ 只认角色数据集授权（adh_role_dataset_access）
      且须为 workspace 可见，不做 admin/属主旁路；
    - admin → 全可见（管理面展示语义；数据行仍由 permission_enforcer 按查看者治理）；
    - 属主 → 恒可见（含 private：自己的产物必须自己能看到、能用）；
    - 其余 → 仅 `visibility='workspace'` 且命中角色数据集授权；空授权 = 不可见。

    `public` 刻意不放行：枚举位保留但未启用（见常量区注释）。
    """
    if not ds:
        return False
    user_id = int(identity.get("user_id") or 0)
    if not user_id:
        return False
    role_id = int(identity.get("role_id") or 0)
    if role_id:
        # 嵌入按角色绑定：只认角色数据集授权，绑定 admin 角色也不走 admin 旁路
        if allowed_ids is None:
            from backend.core.role_service import role_service
            with role_service.bound_role_context(role_id):
                allowed_ids = {int(v) for v in role_service.get_user_allowed_datasets(-role_id)}
        if normalize_visibility(ds.get("visibility")) != "workspace":
            return False
        return int(ds.get("id") or 0) in {int(v) for v in allowed_ids}
    if is_admin_role(identity.get("role")):
        return True
    if int(ds.get("owner_id") or 0) == user_id:
        return True
    if normalize_visibility(ds.get("visibility")) != "workspace":
        return False
    if allowed_ids is None:
        from backend.core.role_service import role_service

        allowed_ids = {int(v) for v in role_service.get_user_allowed_datasets(user_id)}
    return int(ds.get("id") or 0) in {int(v) for v in allowed_ids}


def _assert_dataset_visible(ds: dict, identity: dict, *, action: str = "访问") -> None:
    """不可见时显式拒绝（fail-loud）：文案带业务名与出路，但不含任何内部标识。"""
    if dataset_visible_to(ds, identity):
        return
    visibility = normalize_visibility(ds.get("visibility"))
    name = str(ds.get("name") or "").strip() or "该数据集"
    if visibility == "private":
        raise PermissionError(
            f"数据集「{name}」是创建者的个人数据集（仅创建者可见），未共享给当前角色，"
            f"不能{action}。需要多人使用时，请让创建者或在数据集页发布共享（按角色授权）。")
    raise PermissionError(
        f"当前角色未被授权数据集「{name}」，不能{action}。"
        "可申请角色授权（角色权限 → 数据集），或改用有权限的数据集。")


def _parse_json(value, default):
    if isinstance(value, (dict, list)):
        return value
    if value in (None, ""):
        return default
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return default


def _sql_str(v) -> str:
    """SQL 字符串字面量安全转义(单数据源 MySQL 方言; 值来自管理员配置的 scope)."""
    return "'" + str(v).replace("\\", "\\\\").replace("'", "''") + "'"


# ═══════════════════════════════════════════════════════════════════
# CRUD
# ═══════════════════════════════════════════════════════════════════

def _derive_source_type(object_key: str, sql_query: str) -> str:
    """展示用来源标注(不驱动分支): 双定义并存时为 'both'。

    ES 型不再是这里的一个取值：内置通道（`source_type='es'`）已随阶段三退役，
    ES 数据集是 `source_type='sql'` + ES 型数据源，执行通道的判定单一靠 `execution_is_es`。
    """
    has_obj, has_sql = bool(object_key), bool(sql_query)
    return "both" if has_obj and has_sql else ("semantic" if has_obj else "sql")


def execution_is_es(ds: dict, *, db_type: str | None = None) -> bool:
    """该数据集的执行通道是否 Elasticsearch —— **判定层、前端与清单筛选的唯一口径**。

    历史缺陷（2026-11-13）：前端拿 `source_type === 'es'`（内置通道标记）判 ES，
    而 ES 数据源化（阶段二）后存量集都是 `source_type='sql'` + ES 型数据源，该标记恒为 false
    → 数据集详情页照旧把维度/度量当运行时二次聚合发出去，被 ES 护栏显式拒（同一份数据
    在看板上能出、在预览里必失败）。判定必须与执行分派同源，不得在消费侧另推一套。
    内置通道（阶段三第 2 步）退役后，ES 只剩一种形态：挂在 ES 型数据源上的数据集。

    `db_type` 供**清单类循环**传入该行的执行源 db_type（调用方一次目录查询已带回）：
    判据仍是同一个 `adh_datasources.db_type` × `is_es_db_type`，只是不再逐行回库。
    历史缺陷（2026-11-13 实测）：清单逐行不传时 82 行 = 82 次远端往返，
    `GET /api/datasets/` 被拖到 3.2s（元数据库在公网另一侧，单程 ~43ms）。
    传 `""`（源行已删除）与非 ES 同解，与回库查不到的结果一致。
    """
    if db_type is not None:
        from backend.common.db_types import is_es_db_type

        return is_es_db_type(db_type)
    return _es_source_dataset(ds)


# 内置 Elasticsearch 通道（`.env` 托管、数据集行用 `source_type='es'` + `es_pattern` 登记）已于
# 阶段三退役：库里 0 行，通道机件（`config.ES_*`、`es_client.legacy_ctx`、`_query_es`）同批删除。
# 下面的拒绝口留着是因为**历史调用与旧前端包仍可能递交 `es_pattern`**：静默丢弃会让用户
# 以为配好了 ES 数据集，实际存成一条普通 SQL 集（no-silent-degradation）。
_ES_CHANNEL_RETIRED_MESSAGE = (
    "内置 Elasticsearch 通道已退役（2026-11-13）：ES 现在是正式数据源，行/列权限与审计均按治理口执行。"
    "请在「数据源」页登记 `db_type=es` 的数据源，并在数据集上选它、把索引别名写进 SQL 正文；"
    "不要向用户展示空结果当作“没数据”。")


def _reject_builtin_es_request(scene: str = "配置") -> None:
    """要求走内置 ES 通道的请求显式拒（fail-loud），并给出可行的路。"""
    raise ValueError(f"无法{scene}内置 Elasticsearch 数据集：{_ES_CHANNEL_RETIRED_MESSAGE}")


# 能承载数据集取数的**内置 MCP 通道**声明已随阶段三退役（`BUILTIN_MCP_SERVICES` 已置空），
# 因此不再对清单页渲「取数通道」选项。ES 型数据集现在都是普通数据源型，按数据源筛即可。


def _canonical_channel_filter(channel: Any) -> str:
    """把「取数通道」筛选值归一：`''` = 不限，`es` = 执行通道为 ES 型数据源。

    `es` 的语义随阶段二/三换过一次内核：以前指内置 MCP 通道（不挂数据源），
    现在指「正文执行在 ES 型数据源上」，判据用 `execution_is_es`（与取数分派同源）。
    `mcp:<服务名>` 那套按服务分维度的写法随内置服务下线取消；未知值显式拒并给出候选，
    不得静默当“不限”——那会把“筛过了但空清单”误读成“没数据集”。
    """
    raw = str(channel or "").strip().lower()
    if raw in ("", "all"):
        return ""
    if raw == "es":
        return "es"
    raise ValueError(f"不支持的取数通道筛选：{channel or '(空)'}；可选 es（执行通道为 ES 型数据源），或留空表示不限")


# ═══════════════════════════════════════════════════════════════════
# 可用数据源范围(一份定义 × N 个源, 同构本体 deploy_sites)
# ═══════════════════════════════════════════════════════════════════
# datasource_id=0 = 默认引擎(平台元数据库), 不参与角色数据源授权裁决
# (既有 governed_execute 对 0/None 不做源级 RBAC, 存量行为零变化)。
_DEFAULT_ENGINE_ID = 0
_DEFAULT_ENGINE_LABEL = "默认引擎"
# ES 型数据集的"执行源"位显示业务名：它挂在 ES 型数据源上，走 `_datasource_name_by_id`。


def _load_datasource_catalog() -> dict[str, dict]:
    """数据源业务名 → {id, name, db_type, site_code}（供按名解析）。

    不落共享缓存：这张表是权限/范围判定的事实源，跨进程缓存会让“新建/改名源”在
    TTL 内被解成「已不存在」（误报失效），且测试把 execute_query 换为假表时会将假数据
    写进共享 Redis、污染在线进程。调用方自己按“一次操作内复用”传 catalog（见 list_datasets）。
    """
    rows = execute_query("SELECT id, name, db_type, site_code FROM adh_datasources") or []
    return {str(r["name"]): {"id": int(r["id"]), "name": str(r["name"]),
                             "db_type": str(r.get("db_type") or ""),
                             "site_code": str(r.get("site_code") or "")} for r in rows}


def _datasource_name_by_id(datasource_id: int, catalog: dict[str, dict] | None = None) -> str:
    """数据源 id → 业务名（找不到返回空串，由调用方决定是否标注失效）。"""
    did = int(datasource_id or 0)
    if not did:
        return ""
    for row in (catalog if catalog is not None else _load_datasource_catalog()).values():
        if int(row["id"]) == did:
            return str(row.get("name") or "")
    return ""


def available_source_names(ds: dict, catalog: dict[str, dict] | None = None) -> list[str]:
    """数据集可用范围的业务名清单 = [执行源名] + available_datasources（去重保序）。

    执行源隐式属于可用范围（无需在 available_datasources 里重复登记），与
    本体 `deploy_sites` 「主源 ∪ 路由源」口径一致。
    """
    cat = catalog if catalog is not None else _load_datasource_catalog()
    names: list[str] = []
    exec_name = _datasource_name_by_id(int(ds.get("datasource_id") or 0), cat)
    if exec_name:
        names.append(exec_name)
    raw = _parse_json(ds.get("available_datasources"), [])
    if not isinstance(raw, list):
        raw = []
    for item in raw:
        nm = str(item or "").strip()
        if nm and nm not in names:
            names.append(nm)
    return names


def usable_sources(ds: dict,
                   catalog: dict[str, dict] | None = None) -> tuple[list[dict], list[str]]:
    """可用范围 → (已解析源清单 [{id,name,db_type,site_code}], 悬空/失效名清单)。

    悬空名（源已删/改名）不得静默丢弃：随错误文案对外暴露（no-silent-degradation）。
    """
    cat = catalog if catalog is not None else _load_datasource_catalog()
    ds_id = int(ds.get("datasource_id") or 0)
    usable: list[dict] = []
    missing: list[str] = []
    if ds_id == _DEFAULT_ENGINE_ID:
        # 默认引擎（元数据库）始终可用，不依赖角色源授权
        usable.append({"id": _DEFAULT_ENGINE_ID, "name": "", "db_type": "mysql",
                       "site_code": ""})
    for nm in available_source_names(ds, cat):
        row = cat.get(nm)
        if not row:
            if nm not in missing:
                missing.append(nm)
            continue
        if int(row["id"]) not in {u["id"] for u in usable}:
            usable.append({"id": int(row["id"]), "name": nm,
                           "db_type": row["db_type"], "site_code": row["site_code"]})
    if ds_id and ds_id not in {u["id"] for u in usable}:
        # 执行源行已不存在（id 查不到名）：登记为失效项，不得当"没有可用源"静默处理
        missing.append(f"执行数据源(id:{ds_id} 已不存在)")
    return usable, missing


def _allowed_source_ids(identity: dict) -> set[int]:
    """角色已授权数据源 id 集（唯一裁决点，空=无权，不得解释为全量）。"""
    from backend.core.role_service import role_service

    return {int(i) for i in (role_service.get_user_allowed_datasources(
        int(identity.get("user_id") or 0), int(identity.get("workspace_id") or 0)) or [])}


def usable_scope(ds: dict, identity: dict, *, catalog: dict[str, dict] | None = None,
                 allowed_ds: set[int] | None = None) -> tuple[list[dict], list[str]]:
    """当前身份可执行的源 = 可用范围 ∩ 角色授权源（默认引擎直通）。

    admin 不开后门：enforcer Step 1 的源级 RBAC 对 admin 同样生效（旁路在 Step 3），
    此处口径必须与取数侧一致，否则出现"列表看得见、一取数就报错"的空承诺。
    `allowed_ds` 供清单类循环一次取授权集后复用（避免 N 次角色查询）。
    """
    usable, missing = usable_sources(ds, catalog)
    allowed = allowed_ds if allowed_ds is not None else _allowed_source_ids(identity)
    return ([s for s in usable if s["id"] == _DEFAULT_ENGINE_ID or s["id"] in allowed],
            missing)


def _scope_label(items: list[dict]) -> str:
    return "、".join((s.get("name") or _DEFAULT_ENGINE_LABEL) for s in items) or "无"


def resolve_effective_source(ds: dict, identity: dict, *, site: str = "",
                            datasource: str = "", preferred_id: int = 0,
                            model_id: int = 0,
                            catalog: dict[str, dict] | None = None) -> int:
    """生效数据源解析（服务端定源，LLM/前端只给业务名，不猜源）。

    顺序固定（不得调序）：
      1. 显式 `site`（站点业务名/代码）或 `datasource`（源业务名）→ 必落在可用范围∩授权集内；
      2. `preferred_id`（会话生效源/看板上下文）∈ 交集 → 用它；
      3. 数据集执行源 ∈ 交集 → 用执行源（存量行为零变化）；
      4. 交集唯一 → 自动选定；
      5. 交集多义 → 抛含候选业务名的错误；
      6. 交集为空 → 报错（该数据集对当前身份不可用）。
    """
    scope, missing = usable_scope(ds, identity, catalog=catalog)
    exec_id = int(ds.get("datasource_id") or 0)
    ds_name = str(ds.get("name") or "")
    range_hint = ("；可用数据源范围：" + _scope_label(scope)) if scope else ""

    # ── 1. 显式指定 ──────────────────────────────────────────────
    want_ds = str(datasource or "").strip()
    if want_ds:
        hit = next((s for s in scope if s["name"] == want_ds), None)
        if hit:
            return int(hit["id"])
        if want_ds in available_source_names(ds, catalog):
            # 在可用范围内但角色无授权 → 越权（不换成别的源重试）
            raise PermissionError(
                f"当前角色无权访问数据源「{want_ds}」，无法在数据集「{ds_name}」上执行；"
                f"当前可执行的数据源：{_scope_label(scope)}。请如实告知用户，不要换源重试。")
        raise ValueError(
            f"数据集「{ds_name}」不适用数据源「{want_ds}」{range_hint}"
            + (f"；配置中的失效源：{'、'.join(missing)}" if missing else "")
            + "。请用 list_datasources 查看候选，或询问用户，不要猜源名。")
    want_site = str(site or "").strip()
    if want_site:
        from backend.core.site_service import SiteError, resolve_site_to_source

        # 只在"具体可用且已授权"的源集内解析：传空清单会让 site_service 不按授权过滤
        # （datasources_of_site 的 IN 筛选会被跳过），等于越权拿同站任意源。
        real_ids = [s["id"] for s in scope if s["id"] != _DEFAULT_ENGINE_ID]
        if not real_ids:
            raise ValueError(
                f"数据集「{ds_name}」无可按站点「{want_site}」执行的数据源"
                + ("（仅在默认引擎上执行；要跨站执行请把站点数据源登记到可用数据源范围）"
                   if any(s["id"] == _DEFAULT_ENGINE_ID for s in scope)
                   else f"；当前可执行的数据源：{_scope_label(scope)}")
                + "。请如实告知用户，不要换站重试。")
        try:
            hit_id = resolve_site_to_source(want_site, real_ids, model_id=int(model_id or 0))
        except SiteError as e:
            # SiteError 文案只含站点名与源业务名（护栏 §7），原样外抛可诊断
            raise ValueError(f"数据集「{ds_name}」按站点定源失败：{e}") from e
        return int(hit_id)

    # ── 2. 会话/看板偏好源 ────────────────────────────────────────
    pref = int(preferred_id or 0)
    if pref:
        hit = next((s for s in scope if s["id"] == pref), None)
        if hit:
            return int(hit["id"])

    # ── 3. 执行源 ─────────────────────────────────────────────────
    if any(s["id"] == exec_id for s in scope):
        return exec_id

    # ── 4/5. 交集唯一 / 多义 ──────────────────────────────────────
    if len(scope) == 1:
        return int(scope[0]["id"])
    if scope:
        raise ValueError(
            f"数据集「{ds_name}」可在 {len(scope)} 个数据源上执行（{_scope_label(scope)}），"
            f"无法确定取哪个；请用 site（站点业务名）或 datasource（数据源业务名）指定其一，"
            f"或询问用户。")

    # ── 6. 交集为空 ───────────────────────────────────────────────
    all_usable, _miss = usable_sources(ds, catalog)
    detail = (f"（配置中的失效源：{'、'.join(missing)}）" if missing
              else (f"（可用范围：{_scope_label(all_usable)}）" if all_usable else "（未配置可用范围）"))
    raise PermissionError(
        f"当前角色无权访问数据集「{ds_name}」的任何可用数据源{detail}。"
        f"请检查角色数据源授权或改选其他数据集，勿向用户展示连接细节。")


def effective_source_name(effective_id: int) -> str:
    """生效源 id → 对外业务名（默认引擎给可读标注，绝不回裸 id）。"""
    if not int(effective_id or 0):
        return _DEFAULT_ENGINE_LABEL
    return _datasource_name_by_id(int(effective_id)) or _DEFAULT_ENGINE_LABEL


def list_datasets(identity: dict, keyword: str = "", datasource_id: int = 0,
                  channel: str = "", tags="", origin: str = "",
                  source_type: str = "", *, exclude_adhoc: bool = False,
                  object_key: str = "", limit: int | None = None, offset: int = 0,
                  keep_unexecutable: bool = False) -> list[dict]:
    """列出数据集(按角色授权过滤可见性, admin bypass); datasource_id>0 时按可用范围筛选。

    可见性 = 角色数据集授权 ∧ (可用数据源范围 ∩ 角色授权源 ≠ ∅)：
    只有 B 权限的用户也能看到“执行源为 A、但 B 在可用范围内”的数据集（并能在 B 上跑）；
    完全无交集的直接隐藏，避免“点得开、一取数就报错”的空承诺。

    `channel` = 按**执行通道**筛：''=不限，`es`=执行通道为 ES 型数据源（判据 `execution_is_es`，
    与取数分派同源）。内置 ES 通道退役前这里指“不挂数据源的内置通道行”；现在 ES 集就挂在
    ES 型数据源上，所与 `datasource_id` 筛选不再互斥（两者可以同时给：先按源筛、再按通道筛）。
    传错值显式拒，不静默当“不限”（no-silent-degradation）。
    """
    channel = _canonical_channel_filter(channel)

    catalog = _load_datasource_catalog()
    filter_name = _datasource_name_by_id(int(datasource_id or 0), catalog) if datasource_id else ""
    if datasource_id and not filter_name and int(datasource_id) != _DEFAULT_ENGINE_ID:
        return []                      # 筛选的源已不存在 → 无命中（不静默当"全部"）
    select_sql, _where, params, allowed_ids, user_role, user_id = _list_sql(
        identity, keyword=keyword, datasource_id=datasource_id, filter_name=filter_name,
        tags=parse_tag_filter(tags), origin=origin, source_type=source_type,
        exclude_adhoc=exclude_adhoc, object_key=object_key)
    if limit is not None:
        lim = max(1, min(int(limit), 200))
        off = max(0, int(offset or 0))
        rows = execute_query(
            select_sql + " ORDER BY d.updated_at DESC, d.id DESC LIMIT %s OFFSET %s",
            tuple(params) + (lim, off)) or []
    else:
        rows = execute_query(
            select_sql + " ORDER BY d.updated_at DESC, d.id DESC LIMIT 200",
            tuple(params)) or []

    # 数据源筛选（数据集页顶栏选择器）：语义 = 该源在可用范围内（含执行源）。
    # 按可用范围/交集的判定要拿全量源清单与授权集，故在 Python 侧一次算好（源表行数个位数）。
    # 执行通道判定复用这份目录（与 dict_memo 同一纪律）：不传 db_type 时 `execution_is_es`
    # 会逐行发一条 `SELECT db_type FROM adh_datasources WHERE id=%s`，而元库在公网另一侧，
    # 82 行清单实测 3.5s（占整个接口 95%+）。判据不变，只是免掉逐行往返。
    db_type_by_id = {int(v["id"]): str(v.get("db_type") or "") for v in catalog.values()}
    out = _hydrate_dataset_rows(
        rows, identity=identity, allowed_ids=allowed_ids, catalog=catalog,
        db_type_by_id=db_type_by_id, channel=channel, datasource_id=datasource_id,
        keep_unexecutable=keep_unexecutable)
    _fill_param_summaries(out)
    return out


def count_datasets(identity: dict, keyword: str = "", datasource_id: int = 0, *,
                   exclude_adhoc: bool = False, object_key: str = "") -> int:
    """与 `list_datasets` 同谓词的可见总数 COUNT(*)（供语义工具分页信封 `total`）。"""
    catalog = _load_datasource_catalog()
    filter_name = _datasource_name_by_id(int(datasource_id or 0), catalog) if datasource_id else ""
    if datasource_id and not filter_name and int(datasource_id) != _DEFAULT_ENGINE_ID:
        return 0
    _select, where_sql, params, _ids, _role, _uid = _list_sql(
        identity, keyword=keyword, datasource_id=datasource_id, filter_name=filter_name,
        exclude_adhoc=exclude_adhoc, object_key=object_key)
    row = execute_query(f"SELECT COUNT(*) AS n FROM adh_datasets d{where_sql}",
                        tuple(params), fetchone=True) or {}
    return int(row.get("n") or 0)


_LIST_SELECT = (
    "SELECT d.id, d.name, d.description, d.source_type, d.object_key, "
    "d.datasource_id, d.available_datasources, d.chart_type, d.chart_preset, d.owner_id, "
    "d.status, d.origin, d.visibility, d.tags, "
    "COALESCE(u.username, '') AS owner_name, "
    "d.field_config, d.created_at, d.updated_at, COALESCE(ref.n, 0) AS `references`, "
    # 入参证据只用于服务端算摘要，算完即剥（见 _fill_param_summaries）：
    # 一趟带回而不是二次回源，清单的往返次数不随行数增长（有契约用例锁）。
    "d.variables, d.sql_query, d.sql_bodies "
    "FROM adh_datasets d "
    "LEFT JOIN adh_users u ON u.id = d.owner_id "
    "LEFT JOIN (SELECT source_id, COUNT(*) AS n FROM adh_charts "
    "WHERE source_type='dataset' GROUP BY source_id) ref ON ref.source_id = d.id"
)


def _list_sql(identity: dict, *, keyword: str = "", datasource_id: int = 0,
              filter_name: str = "", visibility: str = "", owner_id: int = 0,
              tags=None, origin: str = "", source_type: str = "",
              exclude_adhoc: bool = False, object_key: str = ""):
    """清单与分页共用的 SELECT/WHERE 构造（唯一谓词来源，禁止两套漂移）。

    返回 `(select_sql, where_sql, params, allowed_ids, user_role, user_id)`；
    `where_sql` 供 COUNT(*) 直接拼（用不到 JOIN，避免被引用计数放大）。
    筛选/搜索全部下推 SQL（list-pagination §2），前端不再二次过滤。
    """
    from backend.core.role_service import role_service

    user_id = int(identity.get("user_id") or 0)
    user_role = identity.get("role") or ""
    where = " WHERE d.status='active'"
    params: list = []

    # 可见性唯一裁决（与 dataset_visible_to 同口径）：admin 全可见；
    # 其余 = 属主（含 private 个人产物）∪ 角色授权（仅 workspace 行）。
    allowed_ids: set = set()
    if not is_admin_role(user_role):
        allowed_ids = {int(v) for v in role_service.get_user_allowed_datasets(user_id)}
        ph = ",".join(["%s"] * len(allowed_ids)) if allowed_ids else ""
        where += (" AND (d.owner_id = %s OR (d.visibility = 'workspace'"
                  + (f" AND d.id IN ({ph})" if ph else " AND 1=0") + "))")
        params.append(user_id)
        params.extend(sorted(allowed_ids))

    if keyword:
        where += " AND (d.name LIKE %s OR d.description LIKE %s OR d.object_key LIKE %s)"
        like = f"%{keyword}%"
        params += [like, like, like]

    if int(datasource_id or 0):
        # 必要条件：执行源命中，或可用范围（JSON 文本）里出现该源业务名。
        # Python 侧仍按 usable_scope 精判（多源交集），这里只是把大多数行先筛掉。
        where += " AND (d.datasource_id = %s OR d.available_datasources LIKE %s)"
        params += [int(datasource_id), f'%"{filter_name}"%']

    vis = str(visibility or "").strip().lower()
    if vis:
        if vis not in DATASET_VISIBILITIES:
            raise ValueError("可见范围只能是 private / workspace / public")
        where += " AND d.visibility = %s"
        params.append(vis)

    if int(owner_id or 0) > 0:
        where += " AND d.owner_id = %s"
        params.append(int(owner_id))

    # 标签筛（多标签 = AND：同时含有这些标签）：JSON_CONTAINS 下推 SQL，
    # 不在前端拉全量再 filter（list-pagination §2）。
    for tag in parse_tag_filter(tags):
        where += " AND JSON_CONTAINS(d.tags, %s)"
        params.append(json.dumps(tag, ensure_ascii=False))

    # 来源筛（人工定义 / 看板收编 / AI 会话产物）：白名单枚举，直接下推 SQL；
    # 未知值由 canonical_origin_filter 显式拒（不静默当“不限”）。
    ori = canonical_origin_filter(origin)
    if ori:
        where += " AND d.origin = %s"
        params.append(ori)

    # 取数方式筛（SQL / 语义对象 / 两种并存）：与上行同口径（白名单 + 下推），
    # 值=行上「来源」列显示的那一位，筛完能用行核验。
    st = canonical_source_type_filter(source_type)
    if st:
        where += " AND d.source_type = %s"
        params.append(st)

    obj_key = str(object_key or "").strip()
    if obj_key:
        where += " AND d.object_key = %s"
        params.append(obj_key)

    # 会话直建产物隔离（语义 list_datasets 默认开启；管理页默认 False 零影响）：
    # 同时兼容存量 origin 尚未标 ai_session 但描述带「会话直建产物」标记的旧行。
    if exclude_adhoc:
        where += (" AND NOT (COALESCE(d.origin,'manual') = 'ai_session'"
                  " OR d.description LIKE '%会话直建产物%')")

    return _LIST_SELECT + where, where, params, allowed_ids, user_role, user_id


def _hydrate_dataset_rows(rows: list[dict], *, identity: dict, allowed_ids: set,
                          catalog: dict, db_type_by_id: dict, channel: str,
                          datasource_id: int, keep_unexecutable: bool = False) -> list[dict]:
    """清单行加工（归属/可见性/可用源/通道位），清单与分页同源。

    `keep_unexecutable=True` 用于分页：无可用源的行不再静默丢弃（那会让服务端 total 与
    渲染行数不一致），改为带 `executable=False` 显式下发，前端标“无可用源”。
    """
    user_id = int(identity.get("user_id") or 0)
    user_role = identity.get("role") or ""
    allowed_ds = _allowed_source_ids(identity)
    # 语义字典按数据源复用（一次请求内同一源只取一遍）：不得逐行回源。
    dict_memo: dict[int, tuple[list, list]] = {}

    out: list[dict] = []
    for r in rows:
        # 口径来源显示业务名（ui-resource-display）：前端不得自己映射枚举
        r["origin"] = normalize_origin(r.get("origin"))
        r["origin_label"] = ORIGIN_LABELS[r["origin"]]
        # 标签归一（JSON 列回读为字符串）：前端直接当数组渲染，不自己 JSON.parse
        r["tags"] = normalize_tags(r.get("tags"))
        # 归属与可见性（页面展示“创建者/可见范围”；不得回退成裸 id）
        r["visibility"] = normalize_visibility(r.get("visibility"))
        r["visibility_label"] = VISIBILITY_LABELS[r["visibility"]]
        r["owner_name"] = str(r.get("owner_name") or "") or "未知创建者"
        r["editable"] = bool(
            is_admin_role(user_role) or int(r.get("owner_id") or 0) == user_id)
        r["is_owner"] = int(r.get("owner_id") or 0) == user_id
        # 与裁决函数同口径兜底（SQL 已过滤；这里挡住可见性列缺失的旧库行被误展示）
        if not dataset_visible_to(r, identity, allowed_ids=allowed_ids):
            continue
        usable, _missing = usable_scope(r, identity, catalog=catalog, allowed_ds=allowed_ds)
        # 执行通道位与取数分派同源（内置通道已退役：ES = 挂在 ES 型数据源上的普通 SQL 集）
        r["is_es"] = execution_is_es(
            r, db_type=db_type_by_id.get(int(r.get("datasource_id") or 0), ""))
        if channel == "es" and not r["is_es"]:
            continue                   # 只要 ES 执行通道：非 ES 源的集不命中
        r["executable"] = bool(usable)
        if not usable and not keep_unexecutable:
            continue                   # 全量模式保持旧语义：无可用源不出现
        if datasource_id and datasource_id not in {u["id"] for u in usable}:
            continue
        r["chart_preset"] = _parse_json(r.get("chart_preset"), {})
        r["field_count"] = len(resolve_fields(r, memo=dict_memo))
        # 资源引用一律显示业务名（ui-resource-display）：前端不得回退成 `ID:${id}`
        r["datasource_name"] = _datasource_name_by_id(
            int(r.get("datasource_id") or 0), catalog) or _DEFAULT_ENGINE_LABEL
        r["available_source_names"] = [u["name"] or _DEFAULT_ENGINE_LABEL
                                       for u in usable_sources(r, catalog)[0]]
        r["usable_now"] = [u["name"] or _DEFAULT_ENGINE_LABEL for u in usable]
        out.append(r)
    return out


def list_datasets_page(identity: dict, *, page: int = 1, page_size: int = 20,
                       keyword: str = "", datasource_id: int = 0, channel: str = "",
                       visibility: str = "", owner_id: int = 0, tags="",
                       origin: str = "", source_type: str = "") -> dict:
    """数据集管理页服务端分页（`{items,total,page,page_size}`）。

    - `total` = 同筛选条件下服务端 `COUNT(*)`，不是当前页长度；
    - 当前页 `LIMIT/OFFSET` 由服务端算（不接受调用方递 offset）；
    - 筛选/搜索全部下推 SQL；排序含唯一 tiebreaker（`id DESC`）防跨页重行。
    没传 `page_size` 的调用方走 `list_datasets`（全量，供选择面板），两档接口显式不同。
    """
    page = max(int(page or 1), 1)
    page_size = max(1, min(int(page_size or 20), 200))    # 服务端夹死，越界不照单全收
    channel = _canonical_channel_filter(channel)

    catalog = _load_datasource_catalog()
    filter_name = _datasource_name_by_id(int(datasource_id or 0), catalog) if datasource_id else ""
    if datasource_id and not filter_name and int(datasource_id) != _DEFAULT_ENGINE_ID:
        return {"items": [], "total": 0, "page": page, "page_size": page_size}

    select_sql, where_sql, params, allowed_ids, _role, _uid = _list_sql(
        identity, keyword=keyword, datasource_id=datasource_id, filter_name=filter_name,
        visibility=visibility, owner_id=owner_id, tags=parse_tag_filter(tags),
        origin=origin, source_type=source_type)

    row = execute_query(f"SELECT COUNT(*) AS n FROM adh_datasets d{where_sql}",
                        tuple(params), fetchone=True) or {}
    total = int(row.get("n") or 0)
    rows = execute_query(
        select_sql + " ORDER BY d.updated_at DESC, d.id DESC LIMIT %s OFFSET %s",
        tuple(params) + (page_size, (page - 1) * page_size)) or []

    db_type_by_id = {int(v["id"]): str(v.get("db_type") or "") for v in catalog.values()}
    items = _hydrate_dataset_rows(
        rows, identity=identity, allowed_ids=allowed_ids, catalog=catalog,
        db_type_by_id=db_type_by_id, channel=channel, datasource_id=datasource_id,
        keep_unexecutable=True)
    _fill_param_summaries(items)
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def _fill_param_summaries(rows: list[dict]) -> None:
    """给清单行补「逻辑参数摘要」：看板编辑器自动装配参数控件的唯一数据来源。

    摘要求的是 `variables` + 正文形状（`semantics.param_plan`，与取数翻译同一函数，
    不得前端另推一套），而正文属护栏 §7 的禁止外泄项 —— 所以在这里**算完就地剥掉**：
    清单响应只留业务可读的摘要，不留 SQL、不留 datasource 内部标识。
    """
    if not rows:
        return
    from backend.semantics import param_plan

    for r in rows:
        r["param_summary"] = param_plan.param_summary(r)
        for leak in ("variables", "sql_query", "sql_bodies"):
            r.pop(leak, None)


def list_dataset_tags(identity: dict, keyword: str = "", datasource_id: int = 0,
                      visibility: str = "", owner_id: int = 0) -> list[dict]:
    """标签筛选项（`[{name,count}]`）：可见性/搜索/源/范围谓词与清单**同源**。

    标签是自由文本、数量很小，这里不做分页而是 Python 侧聚合计数（筛选下拉不挂分页条，
    与 list-pagination §5 的“选择面板可取全量”一档一致）；筛选本身仍下推 `JSON_CONTAINS`。
    不新建第二套可见性判断：WHERE 一律来自 `_list_sql`。
    """
    catalog = _load_datasource_catalog()
    filter_name = _datasource_name_by_id(int(datasource_id or 0), catalog) if datasource_id else ""
    if datasource_id and not filter_name and int(datasource_id) != _DEFAULT_ENGINE_ID:
        return []
    _select, where_sql, params, _ids, _role, _uid = _list_sql(
        identity, keyword=keyword, datasource_id=datasource_id, filter_name=filter_name,
        visibility=visibility, owner_id=owner_id)
    rows = execute_query(
        f"SELECT d.tags FROM adh_datasets d{where_sql}", tuple(params)) or []
    counts: dict[str, int] = {}
    for r in rows:
        for tag in normalize_tags(r.get("tags")):
            counts[tag] = counts.get(tag, 0) + 1
    return [{"name": tag, "count": counts[tag]} for tag in sorted(counts)]


def list_dataset_origins(identity: dict, keyword: str = "", datasource_id: int = 0,
                         visibility: str = "", owner_id: int = 0) -> list[dict]:
    """来源筛选项（`[{value,label,count}]`）：计数口径与清单**同源**（`_list_sql`）。

    来源是**固定枚举**（`DATASET_ORIGINS` 唯一真值），所以选项由服务端下发而不是前端硬编码：
    以后新增来源时下拉自动跟上，不会出现“前端认得的来源比库里少”的漂移。
    计数为当前可见集内各来源的行数（0 也保留：选项存在但当前无命中是真实结果）。
    """
    catalog = _load_datasource_catalog()
    filter_name = _datasource_name_by_id(int(datasource_id or 0), catalog) if datasource_id else ""
    if datasource_id and not filter_name and int(datasource_id) != _DEFAULT_ENGINE_ID:
        return []
    _select, where_sql, params, _ids, _role, _uid = _list_sql(
        identity, keyword=keyword, datasource_id=datasource_id, filter_name=filter_name,
        visibility=visibility, owner_id=owner_id)
    rows = execute_query(
        f"SELECT d.origin FROM adh_datasets d{where_sql}", tuple(params)) or []
    counts: dict[str, int] = {}
    for r in rows:
        o = normalize_origin(r.get("origin"))
        counts[o] = counts.get(o, 0) + 1
    return [{"value": o, "label": ORIGIN_LABELS[o], "count": counts.get(o, 0)}
            for o in ORIGIN_LABELS]


def list_dataset_source_types(identity: dict, keyword: str = "", datasource_id: int = 0,
                              visibility: str = "", owner_id: int = 0) -> list[dict]:
    """取数方式筛选项（`[{value,label,count}]`）：计数口径与清单**同源**（`_list_sql`）。

    `sql` / `semantic` / `both` 是固定枚举（`DATASET_SOURCE_TYPES` 唯一真值），选项由服务端
    下发而不是前端硬编码。计数为当前可见集内各方式的行数（0 也保留：选项存在但无命中是真实结果），
    与行上「来源」列同一个值，筛完能逐行核验。
    """
    catalog = _load_datasource_catalog()
    filter_name = _datasource_name_by_id(int(datasource_id or 0), catalog) if datasource_id else ""
    if datasource_id and not filter_name and int(datasource_id) != _DEFAULT_ENGINE_ID:
        return []
    _select, where_sql, params, _ids, _role, _uid = _list_sql(
        identity, keyword=keyword, datasource_id=datasource_id, filter_name=filter_name,
        visibility=visibility, owner_id=owner_id)
    rows = execute_query(
        f"SELECT d.source_type FROM adh_datasets d{where_sql}", tuple(params)) or []
    counts: dict[str, int] = {}
    for r in rows:
        st = normalize_source_type(r.get("source_type"))
        counts[st] = counts.get(st, 0) + 1
    return [{"value": st, "label": SOURCE_TYPE_LABELS[st], "count": counts.get(st, 0)}
            for st in SOURCE_TYPE_LABELS]


def get_dataset(dataset_id: int) -> dict | None:
    row = execute_query(
        "SELECT * FROM adh_datasets WHERE id = %s", (dataset_id,), fetchone=True)
    if row is not None:
        # 详情页的 ES 判定靠这一位（与取数分派同源），不是 `source_type === 'es'`
        row["is_es"] = execution_is_es(row)
        # 标签归一（JSON 列回读为字符串）：详情/编辑面板直接当数组用
        row["tags"] = normalize_tags(row.get("tags"))
        # 退役字段不再对外下发（列保留供跨环境核对历史值）：下发一个永远为空的字段
        # 会被后人当成“还没接通的配置面”，正是本轮要拆掉的双口径源头
        row.pop("es_pattern", None)
    return row


def dataset_paginable(ds: dict) -> bool:
    """该数据集的结果是不是“可按页取的明细行集”（数据集级口径，不是图表的）。

    为什么放在数据集而不是图表：能不能翻到第 N 页由正文形状决定（明细行集 vs 统计
    汇总），而正文只在数据集层；图表只决定“要不要按页展示”。
    列缺失（未应用迁移的库）按 False 处理 —— 不开分页是原行为，不算错。
    """
    return bool(int(ds.get("paginable") or 0))


def _paging_request(ds: dict, params: dict) -> tuple[int, int] | None:
    """取数参数 → (page_size, page_num)；数据集未声明支持分页时返回 None（不按页取）。

    不报错而是回 None：统计展示型数据集本就整页返回，图表拿不到 paging 块即不画分页条。
    真被截断（行数撞到上限）时由结果里的 `truncated` 显式暴露，不靠这里拦。
    """
    from backend.core import es_pagination

    page = es_pagination.resolve_page(params)
    if page is None or not dataset_paginable(ds):
        return None
    return page


def get_dataset_by_name(name: str) -> dict | None:
    return execute_query(
        "SELECT * FROM adh_datasets WHERE name = %s AND status='active'",
        (name,), fetchone=True)


def _validate_and_normalize(req: dict, existing: dict | None = None) -> dict:
    """保存前校验（预制 SQL 正文只读、参数声明可渲染、字段声明合法）。

    不通过直接拒（fail-loud），不存下来等上线静默报错。返回服务端归一化产物
    （touched_tables 由正文静态提取，不信请求体自报）。
    """
    from backend.modules.viz.services.dataset_registry import (
        validate_definition)

    merged = dict(existing or {})
    merged.update({k: v for k, v in (req or {}).items() if k in (
        "sql_query", "sql_bodies", "variables", "field_config", "dialect",
        # datasource_id 参与判定：ES 正文能不能过 sqlglot 由**执行源类型**决定（阶段二终态），
        # 不带它就认不出 ES 源，会掉回按 mysql 语法走的跨引擎校验链（拿错的语法判 ES 正文）。
        "source_type", "object_key", "datasource_id")})
    if not str(merged.get("sql_query") or "").strip() \
            and not merged.get("sql_bodies"):
        return {}                      # 纯语义对象数据集: 无预制 SQL, 不跑正文校验
    try:
        errors, stored = validate_definition(merged)
    except Exception as e:  # noqa: BLE001 — 校验器自身异常也必须拒，不得默认放行
        logger.exception("[dataset] 定义校验异常")
        raise ValueError(f"数据集校验未完成: {str(e)[:200]}") from e
    if errors:
        raise ValueError("数据集定义不符合规范，已拒绝保存: " + "; ".join(errors[:8]))
    return stored or {}


def _validate_es_source_scope(datasource_id: int, names: list[str], catalog: dict[str, dict]) -> None:
    """ES 源数据集的可用数据源范围必须同型（全为 ES 源）。

    ES 正文只能在 ES 引擎上跑（无派生表/`.keyword` 子字段/必带 LIMIT）：混进一个 MySQL 源
    就能被 `resolve_effective_source` 选中，结果是拿 mysql 语法跑 ES 正文——存下来就是错数，
    所以保存这一关直接拒（而不是运行期由引擎回 400）。
    """
    from backend.semantics.dialect import is_es_db_type

    bad = [nm for nm in names if not is_es_db_type((catalog.get(nm) or {}).get("db_type"))]
    if bad:
        raise ValueError(f"ES 数据源数据集的可用数据源范围只能包含 Elasticsearch 源，"
                         f"下列不是 ES 型：{'、'.join(bad)}；"
                         "ES 正文无法在其他引擎上执行（跨引擎请另建数据集并登记对应方言正文）")


def _normalize_available_datasources(value, catalog: dict[str, dict]) -> str:
    """可用数据源范围归一化（存业务名数组）。

    未知名直接拒（fail-loud）：存下来等于把“配了但永远解不到源”的坑推到运行期。
    不校验调用者对该源有无权限：数据集是全局资产，管理源权限 ≠ 使用源权限。
    """
    if value in (None, ""):
        return "[]"
    if isinstance(value, str):
        value = _parse_json(value, None)
    if not isinstance(value, list):
        raise ValueError("available_datasources 必须是数据源业务名数组")
    names: list[str] = []
    unknown: list[str] = []
    for item in value:
        nm = str(item or "").strip()
        if not nm or nm in names:
            continue
        if nm in catalog:
            names.append(nm)
        else:
            unknown.append(nm)
    if unknown:
        known = "、".join(sorted(catalog)) or "（尚未注册数据源）"
        raise ValueError(f"可用数据源不存在: {'、'.join(unknown)}；已注册数据源: {known}。"
                         f"请从清单选择，不要手输 id 或不存在的源名。")
    return json.dumps(names, ensure_ascii=False)


def _dialect_coverage_warnings(ds_row: dict, catalog: dict[str, dict]) -> list[str]:
    """可用范围内各源的方言覆盖检查（保存时显式告警，不阻断）。

    告警而非静默：跨引擎正文缺失会在运行期由编译器 `DatasetCompileError` 拒绝（不回退其
    他方言正文），但建模者应该在保存时就看到缺口，而不是上线后用户报错才知道。
    """
    from backend.semantics import dialect as sem_dialect
    from backend.semantics.sql_params import pick_body

    sql_query = str(ds_row.get("sql_query") or "").strip()
    bodies = _parse_json(ds_row.get("sql_bodies"), {})
    if not sql_query and not bodies:
        return []                      # 纯语义对象数据集: 无预制正文, 不涉及方言
    usable, _missing = usable_sources(ds_row, catalog)
    base_family = sem_dialect.family_of(_dataset_db_type(ds_row))
    warnings: list[str] = []
    for s in usable:
        db_type = s["db_type"] or "mysql"
        engine = sem_dialect.engine_of(db_type)
        family = sem_dialect.family_of(db_type)
        label = s["name"] or _DEFAULT_ENGINE_LABEL
        _body, err = pick_body(ds_row.get("sql_bodies"), sql_query, engine, family)
        if err:
            warnings.append(f"数据源「{label}」({db_type}) 无可执行正文: {err}")
        elif not bodies and family != base_family:
            warnings.append(
                f"数据源「{label}」方言族为 {family}，与执行源({base_family}) 不同且未登记"
                f"多方言正文(sql_bodies 为空)，跨引擎可能语法不兼容；请为该引擎补登正文或从可用范围移除")
    return warnings


def create_dataset(req: dict, identity: dict, *, origin: str = "manual") -> dict:
    """新建数据集。

    `origin` 为**仅限服务端调用方的**关键字参数（收编脚本/会话产物沉淠）：
    REST 请求体里的同名字段不参与判定（否则任何人可把自己的口径伪造成
    「AI 会话产物」或反向洗白），API 层不传即按 manual 落库。

    归属与可见性：`owner_id` = 服务端身份；`visibility` 由 `default_visibility`
    裁决（管理员建 = workspace，其余 = private），**不接受请求体指定**——
    要共享必须建后走 `set_dataset_sharing`（dataset:manage 把关），
    避免“建的时候顺手勾一下”就成了同角色可见。
    """
    from backend.modules.viz.services import dataset_registry

    visibility = default_visibility(identity)
    name = (req.get("name") or "").strip()
    if not name:
        raise ValueError("数据集名称必填")
    object_key = (req.get("object_key") or "").strip()
    sql_query = (req.get("sql_query") or "").strip()
    datasource_id = int(req.get("datasource_id") or 0)
    if (str(req.get("es_pattern") or "").strip()
            or str(req.get("source_type") or "").strip().lower() == "es"):
        # 不静默存成普通 SQL 集：那会吞掉用户的 ES 配置并给出“数据集已建好”的假回执
        _reject_builtin_es_request("新建")

    # 双定义并存: 至少一种查询定义, 两者可互转
    if not object_key and not sql_query:
        raise ValueError("数据集至少需要一种查询定义: 绑定本体对象或提供执行 SQL(两者可并存互转)")
    # ES 数据源型（阶段二终态，也是现在唯一的 ES 形态）：正文是 ES SQL，不能过按治理方言写的
    # `_validate_select`；它的只读/单表/必带 LIMIT/开放范围四件套由
    # `_validate_and_normalize` → ES 校验支兼领。
    es_source_mode = dataset_registry.is_es_source_definition({"datasource_id": datasource_id})
    if sql_query and not es_source_mode:
        _validate_select(sql_query)
    stored = _validate_and_normalize(req)

    # 可用数据源范围：按业务名校验（未知名拒绝）+ 跨引擎正文覆盖告警
    catalog = _load_datasource_catalog()
    available_json = _normalize_available_datasources(req.get("available_datasources"), catalog)
    if es_source_mode:
        _validate_es_source_scope(datasource_id, json.loads(available_json or "[]"), catalog)

    if execute_query("SELECT id FROM adh_datasets WHERE name=%s", (name,), fetchone=True):
        raise ValueError(f"数据集名称已存在: {name}")

    field_config = json.dumps(req.get("field_config") or [], ensure_ascii=False)
    # 标签：只做分类检索（域/物化目的等），不参与任何取数或权限裁决。写路径越界显式拒。
    tags = validate_tags(req.get("tags"))
    new_id = int(execute_query("SELECT COALESCE(MAX(id),0)+1 AS n FROM adh_datasets",
                               fetchone=True)["n"])
    execute_write(
        "INSERT INTO adh_datasets (id, name, description, source_type, object_key, es_pattern, "
        "datasource_id, available_datasources, sql_query, sql_bodies, variables, touched_tables, field_config, "
        "chart_type, chart_preset, paginable, owner_id, origin, visibility, tags, status) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'active')",
        (new_id, name, req.get("description") or "",
         _derive_source_type(object_key, sql_query), object_key, "",
         datasource_id, available_json, sql_query,
         (stored.get("sql_bodies") or json.dumps(req.get("sql_bodies") or {}, ensure_ascii=False)),
         _as_json_text(req.get("variables"), "{}"),
         stored.get("touched_tables"),
         field_config,
         (req.get("chart_type") or "").strip(),
         json.dumps(req.get("chart_preset") or {}, ensure_ascii=False),
         1 if req.get("paginable") else 0,
         int(identity.get("user_id") or 0), normalize_origin(origin), visibility,
         json.dumps(tags, ensure_ascii=False)))
    ds = get_dataset(new_id) or {}
    warnings = _dialect_coverage_warnings(
        {**ds, "available_datasources": available_json}, catalog)
    for w in warnings:
        logger.warning("[dataset] %s: %s", name, w)
    if warnings:
        ds["warnings"] = warnings
    return ds


def _as_json_text(value, fallback: str) -> str:
    """声明类字段入库存 JSON 文本（已给字符串则原样保留）。"""
    if value in (None, ""):
        return fallback
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def update_dataset(dataset_id: int, req: dict, identity: dict) -> dict:
    from backend.modules.viz.services import dataset_registry

    ds = get_dataset(dataset_id)
    if not ds:
        raise ValueError("数据集不存在")
    _require_editor(ds, identity)
    # 有效口径 = patch 叠在存量行上（改定义类型/改范围常只带局部字段）
    merged = {**ds, **{k: v for k, v in req.items() if v is not None}}
    if (str(req.get("es_pattern") or "").strip()
            or str(req.get("source_type") or "").strip().lower() == "es"):
        # 内置 ES 通道已退役：`es_pattern` 不再是可写字段（库里 0 行，写入只会存成跑不通的定义）
        _reject_builtin_es_request("修改")
    # ES 数据源型（阶段二终态，也是现在唯一的 ES 形态）：正文是 ES SQL，治理方言校验链
    # （`_validate_select`/sqlglot 只读门）对它不成立，改走 ES 正文专用校验（与取数侧同一个
    # `es_client.parse_select` 实现）。
    es_source_mode = dataset_registry.is_es_source_definition(merged)
    updates, params = [], []
    for col in ("description", "object_key", "sql_query"):
        if req.get(col) is not None:
            updates.append(f"{col} = %s")
            params.append(req[col])
    for col in ("sql_bodies", "variables"):
        if req.get(col) is not None:
            updates.append(f"{col} = %s")
            params.append(_as_json_text(req[col], "{}" if col == "variables" else "{}"))
    if req.get("certified") is not None:
        # 认证是口径背书：只能由编辑者显式给出，服务端记录认证人
        updates.append("certified = %s")
        params.append(1 if req["certified"] else 0)
        updates.append("approved_by = %s")
        params.append(str(identity.get("username") or identity.get("user_id") or ""))
    if req.get("chart_type") is not None:
        updates.append("chart_type = %s")
        params.append(str(req["chart_type"]).strip())
    if req.get("paginable") is not None:
        # “结果是明细行集还是统计汇总”由数据集作者声明（表值图能不能真翻页靠它）
        updates.append("paginable = %s")
        params.append(1 if req["paginable"] else 0)
    if req.get("chart_preset") is not None:
        if not isinstance(req["chart_preset"], dict):
            raise ValueError("chart_preset 必须是对象 {xCol,yCol,groupCol,limit}")
        updates.append("chart_preset = %s")
        params.append(json.dumps(req["chart_preset"], ensure_ascii=False))
    if req.get("tags") is not None:
        # 标签只做分类检索：格式/长度/数量越界显式拒，不静默截断后入库
        updates.append("tags = %s")
        params.append(json.dumps(validate_tags(req["tags"]), ensure_ascii=False))
    if req.get("datasource_id") is not None:
        updates.append("datasource_id = %s")
        params.append(int(req["datasource_id"]))
    if req.get("available_datasources") is not None:
        # 可用数据源范围（业务名数组）：未知名直接报错，不存下来等运行期发现问题
        names = json.loads(_normalize_available_datasources(
            req["available_datasources"], _load_datasource_catalog()))
        if es_source_mode:
            _validate_es_source_scope(int(merged.get("datasource_id") or 0), names,
                                      _load_datasource_catalog())
        updates.append("available_datasources = %s")
        params.append(json.dumps(names, ensure_ascii=False))
    if req.get("field_config") is not None:
        updates.append("field_config = %s")
        params.append(json.dumps(req["field_config"], ensure_ascii=False))
    if req.get("status") in ("active", "inactive"):
        updates.append("status = %s")
        params.append(req["status"])
    # 更新后至少保留一种查询定义(语义对象/执行 SQL), source_type 随之重算
    object_key = str(req["object_key"] if req.get("object_key") is not None
                     else ds.get("object_key") or "").strip()
    sql_query = str(req["sql_query"] if req.get("sql_query") is not None
                    else ds.get("sql_query") or "").strip()
    if not object_key and not sql_query:
        raise ValueError("数据集至少需要一种查询定义: 绑定本体对象或提供执行 SQL(两者可并存互转)")
    # 改 SQL 必须重新过校验（只读正文 + 参数声明 + 字段声明），不通过不保存
    body_touched = any(req.get(k) is not None for k in
                       ("sql_query", "sql_bodies", "variables", "field_config"))
    if sql_query and not es_source_mode and (req.get("sql_query") or body_touched):
        _validate_select(sql_query)
    stored = _validate_and_normalize(req, existing=ds) if body_touched else {}
    if stored.get("touched_tables") is not None:
        updates.append("touched_tables = %s")
        params.append(stored["touched_tables"])
    if stored.get("sql_bodies") is not None and req.get("sql_bodies") is None:
        updates.append("sql_bodies = %s")
        params.append(stored["sql_bodies"])
    # 正文/参数/字段变更即认证失效（防"改完仍挂已认证"）
    if any(req.get(k) is not None for k in ("sql_query", "sql_bodies", "variables",
                                            "field_config")) and req.get("certified") is None:
        updates.append("certified = %s")
        params.append(0)
        updates.append("approved_by = %s")
        params.append(None)
    updates.append("source_type = %s")
    params.append(_derive_source_type(object_key, sql_query))
    if updates:
        execute_write(f"UPDATE adh_datasets SET {', '.join(updates)} WHERE id = %s",
                      tuple(params) + (dataset_id,))
    saved = get_dataset(dataset_id) or {}
    # 保存后重算方言覆盖告警（显式返回，不静默；运行期仍由编译器拒绝无正文的源）
    warnings = _dialect_coverage_warnings(saved, _load_datasource_catalog())
    for w in warnings:
        logger.warning("[dataset] %s: %s", saved.get("name"), w)
    if warnings:
        saved["warnings"] = warnings
    # 口径刚改完，不得拿几十秒前的去重结果回答“改对了没”（测试也靠这条隔离）。
    # 清全部键是粗粒度但无害的：这只是一份性能备忘录，不是数据源。
    from backend.common import query_dedup
    query_dedup.clear()
    return saved


def delete_dataset(dataset_id: int, identity: dict) -> dict:
    ds = get_dataset(dataset_id)
    if not ds:
        raise ValueError("数据集不存在")
    _require_editor(ds, identity)
    refs = _references(dataset_id)
    if refs:
        raise ValueError(
            "数据集被看板引用, 无法删除: " + ", ".join(r["dashboard_name"] for r in refs[:5]))
    execute_write("DELETE FROM adh_dataset_scopes WHERE dataset_id = %s", (dataset_id,))
    execute_write("DELETE FROM adh_role_dataset_access WHERE dataset_id = %s", (dataset_id,))
    execute_write("DELETE FROM adh_datasets WHERE id = %s", (dataset_id,))
    return {"success": True}


def _require_editor(ds: dict, identity: dict):
    if is_admin_role(identity.get("role")):
        return
    if int(ds.get("owner_id") or 0) != int(identity.get("user_id") or 0):
        raise ValueError("仅创建者或管理员可编辑/删除该数据集")


# ── 归属共享（private ⇄ workspace）───────────────────────────────────────
#
# 语义：`private` 只给属主；`workspace` 按 adh_role_dataset_access 分给角色。
# 发布/收回都是**显式动作**，不得由创建路径暗自补授（历史缺陷：AI 建屏
# 把数据集授给创建者所有角色，同角色人互相看得见）。

def _dataset_role_grants(dataset_id: int) -> list[dict]:
    rows = execute_query(
        "SELECT r.id, r.name, COALESCE(NULLIF(r.display_name, ''), r.name) AS label "
        "FROM adh_role_dataset_access rda JOIN adh_roles r ON r.id = rda.role_id "
        "WHERE rda.dataset_id = %s ORDER BY label, r.id", (dataset_id,)) or []
    return [{"id": int(r["id"]), "name": r.get("label") or r.get("name") or ""}
            for r in rows]


def owner_name_of(owner_id: int) -> str:
    """属主业务名（页面展示用；ui-resource-display：不得回退成裸 id）。"""
    oid = int(owner_id or 0)
    if not oid:
        return "未知创建者"
    row = execute_query("SELECT username FROM adh_users WHERE id=%s", (oid,), fetchone=True)
    return str((row or {}).get("username") or "") or "未知创建者"


def dataset_sharing(dataset_id: int, identity: dict) -> dict:
    """读取数据集归属与共享配置（共享对话框数据源；仅属主/管理员可读）。"""
    ds = get_dataset(dataset_id)
    if not ds:
        raise ValueError("数据集不存在")
    _require_editor(ds, identity)
    owner_id = int(ds.get("owner_id") or 0)
    refs = _references(dataset_id)
    return {
        "dataset_id": dataset_id,
        "name": ds.get("name") or "",
        "visibility": normalize_visibility(ds.get("visibility")),
        "visibility_label": VISIBILITY_LABELS[normalize_visibility(ds.get("visibility"))],
        "owner_name": owner_name_of(owner_id),
        "is_owner": (is_admin_role(identity.get("role"))
                     or owner_id == int(identity.get("user_id") or 0)),
        "roles": _dataset_role_grants(dataset_id),
        "references": refs,
    }


def publish_dataset_to_roles(dataset_id: int, role_ids, *, visibility: str = "workspace") -> list[int]:
    """把数据集发布给指定角色（服务端内部唯一写入口，**不做权限校验**）。

    调用方必须是已经过权限校验的入口（`set_dataset_sharing`）或服务端链路（AI 建屏
    共享看板时级联发布）。幂等：全量替换该数据集的角色授权行。
    """
    roles = sorted({int(r) for r in (role_ids or []) if str(r).strip()})
    if not roles:
        raise ValueError("共享数据集时至少要选择一个角色（否则选「仅创建者」）")
    target = normalize_visibility(visibility, "workspace")
    if target != "workspace":
        raise ValueError("只有 workspace（按角色共享）可以写入角色授权")
    ph = ",".join(["%s"] * len(roles))
    exists = execute_query(f"SELECT id FROM adh_roles WHERE id IN ({ph})", tuple(roles)) or []
    found = {int(r["id"]) for r in exists}
    missing = [str(r) for r in roles if r not in found]
    if missing:
        raise ValueError(f"角色不存在或已删除：{'、'.join(missing)}（请刷新角色清单后重选）")
    execute_write("UPDATE adh_datasets SET visibility='workspace' WHERE id=%s", (dataset_id,))
    execute_write("DELETE FROM adh_role_dataset_access WHERE dataset_id=%s", (dataset_id,))
    for rid in roles:
        execute_write(
            "INSERT IGNORE INTO adh_role_dataset_access (role_id, dataset_id) VALUES (%s,%s)",
            (rid, int(dataset_id)))
    return roles


def grant_dataset_to_roles(dataset_id: int, role_ids) -> list[int]:
    """把数据集**追加**发布给指定角色（幂等，不清除既有授权）。

    用途只有一类：共享看板时的级联（看板已授给这批角色 → 它引用的数据集必须一并
    可用，否则查看者能打开看板却取不到数）。多个看板引用同一数据集时，这里是并集
    而不是全量替换，不得把别的看板共享出去的访问撤掉。
    """
    roles = sorted({int(r) for r in (role_ids or []) if str(r).strip()})
    if not roles:
        return []
    ph = ",".join(["%s"] * len(roles))
    exists = execute_query(f"SELECT id FROM adh_roles WHERE id IN ({ph})", tuple(roles)) or []
    found = {int(r["id"]) for r in exists}
    live = [r for r in roles if r in found]
    if not live:
        return []
    execute_write("UPDATE adh_datasets SET visibility='workspace' WHERE id=%s", (dataset_id,))
    for rid in live:
        execute_write(
            "INSERT IGNORE INTO adh_role_dataset_access (role_id, dataset_id) VALUES (%s,%s)",
            (rid, int(dataset_id)))
    return live


def revoke_dataset_sharing(dataset_id: int) -> None:
    """收回共享：回 private + 清角色授权（服务端内部唯一写入口，不做权限校验）。"""
    execute_write("UPDATE adh_datasets SET visibility='private' WHERE id=%s", (dataset_id,))
    execute_write("DELETE FROM adh_role_dataset_access WHERE dataset_id=%s", (dataset_id,))


def set_dataset_sharing(dataset_id: int, req: dict, identity: dict) -> dict:
    """显式共享/收回（HTTP 入口）：属主或管理员 + dataset:manage。

    body: `{visibility: 'private'|'workspace', role_ids: [int]}`。
    收回共享时若数据集仍被看板引用，返回 warnings 显式提醒（不阻断：属主有权收回，
    但那些看板的查看者会取不到数，必须让人看得见这个后果）。
    """
    ds = get_dataset(dataset_id)
    if not ds:
        raise ValueError("数据集不存在")
    _require_editor(ds, identity)
    _require_manage(identity, f"/api/datasets/{dataset_id}/sharing")
    target = normalize_visibility(req.get("visibility"), "")
    if target == "public":
        raise ValueError("「全体可见」尚未开放；请选择「仅创建者」或「按角色共享」")
    if target not in ("private", "workspace"):
        raise ValueError("visibility 必须是 private（仅创建者）或 workspace（按角色共享）")
    if target == "private":
        revoke_dataset_sharing(dataset_id)
    else:
        publish_dataset_to_roles(dataset_id, req.get("role_ids") or [])
    out = dataset_sharing(dataset_id, identity)
    if target == "private":
        refs = out.get("references") or []
        if refs:
            out["warnings"] = [
                f"已收回共享：以下 {len(refs)} 个看板仍引用该数据集，其查看者将取不到数——"
                + "、".join(str(r.get("dashboard_name") or "") for r in refs[:5])]
    return out


def _validate_select(sql: str):
    """SQL 源校验: 只允许 SELECT/WITH 单语句(复用护城河 validate_sql).

    缺 LIMIT 的扫描先补默认 LIMIT 再校验(不放行无界扫描, 护栏 §5)。
    """
    from backend.core.query_executor import validate_sql
    probe = sql.strip().rstrip(";")
    if "limit" not in probe.lower():
        probe += f" LIMIT {_INNER_LIMIT}"
    ok, msg = validate_sql(probe)
    if not ok:
        raise ValueError(f"SQL 校验失败: {msg}")


# ═══════════════════════════════════════════════════════════════════
# 语义对象 × SQL 互转(双定义)
# ═══════════════════════════════════════════════════════════════════

def _require_manage(identity: dict, path: str):
    """编译/映射类操作把关: 角色须持有 dataset:manage(fail-closed, 与 API 中间件同口径)."""
    from backend.common.api_permission import check_api_permission
    if not check_api_permission(identity.get("role") or "", "POST", path):
        raise PermissionError("角色未授予「dataset:manage」权限, 无法编译 SQL 或对齐语义字段")


def compile_from_semantic(req: dict, identity: dict) -> dict:
    """语义对象 → 执行 SQL: 把声明式意图编译为 SQL, 供固化为数据集执行定义.

    护栏 §7 例外: 编译 SQL 仅回显给持有 dataset:manage 的数据集编辑者(人工编辑面板),
    不进 LLM/聊天/图表响应。未解析词直接拒绝(宁缺勿错, 不静默绑定)。
    """
    _require_manage(identity, "/api/datasets/compile-from-semantic")
    object_key = (req.get("object_key") or "").strip()
    if not object_key:
        raise ValueError("object_key 必填(请先选择本体对象)")
    datasource_id = int(req.get("datasource_id") or 0)
    from backend.semantics.binding_resolver import resolve_binding
    from backend.semantics.intent import parse_intent
    from backend.semantics.planner import plan

    payload = {
        "object": object_key,
        "metrics": req.get("measures") or req.get("metrics") or [],
        "dimensions": req.get("dimensions") or [],
        "filters": req.get("filters") or [],
        "order": req.get("order") or [],
        "limit": min(int(req.get("limit") or _DEFAULT_LIMIT), _MAX_LIMIT),
        "datasource_id": datasource_id,
    }
    q, err, _notes = parse_intent(payload)
    if err:
        raise ValueError(f"查询意图非法: {err}")
    binding, _bw = resolve_binding(q.object, datasource_id=q.datasource_id)
    if binding is None:
        raise ValueError(f"对象 '{q.object}' 未绑定到任何物理表, 请检查本体模型")
    p = plan(q, binding)
    unresolved = list((p.provenance or {}).get("unresolved_terms") or [])
    if unresolved:
        raise ValueError("存在未解析的业务词, 拒绝编译(请先在语义层补齐字典/别名): "
                         + ", ".join(str(t) for t in unresolved))
    if not p.sql:
        raise ValueError("语义层护栏拒绝了本次编译: "
                         + "; ".join(str(w) for w in (p.warnings or [])))
    return {"sql": p.sql, "dialect": p.dialect,
            "dimensions": list(q.dimensions or []), "measures": list(q.metrics or []),
            "warnings": list(p.warnings or [])}


def explain_dataset_sql(dataset_id: int, params: dict | None, identity: dict) -> dict:
    """查看数据集本次取数对应的 SQL（**只编译不执行**）。

    - 语义取数（有 object_key、无执行 SQL）：intent → binding → plan → `run_gates`，
      回 `sql`（语义层编译产物）与 `secured_sql`（按**当前身份**叠加 RLS/列级后的正文），
      以及闸门拒绝原因（拒绝也要能看“拒在哪一步”，不得静默返回空 SQL）；
    - 执行 SQL 型：正文经 `dataset_compiler` 编译（参数/维度/指标渲染）后同样按当前身份
      走 `enforcer.enforce_sql` 得 `secured_sql`，与运行期同一条治理改写链。

    护栏 §7 例外：SQL 仅回显给持有 `dataset:manage` 的数据集编辑者/管理员（人工编辑面板），
    不进 LLM/聊天/图表响应；**不回** provenance/物理表列/数据源内部 id。
    """
    _require_manage(identity, "/api/datasets/explain-sql")
    ds = get_dataset(dataset_id)
    if not ds or ds.get("status") != "active":
        raise ValueError("数据集不存在或已停用")
    _assert_dataset_visible(ds, identity, action="查看执行 SQL")
    _require_editor(ds, identity)
    req = params or {}
    if req.get("datasource_id"):
        raise ValueError("不接受数据源内部 id：请用 site（站点业务名）或 datasource（数据源业务名）指定")
    effective = resolve_effective_source(
        ds, identity,
        site=str(req.get("site") or ""),
        datasource=str(req.get("datasource") or ""),
        preferred_id=int(req.get("preferred_datasource_id") or 0),
        model_id=int(req.get("model_id") or 0))
    ds = {**ds, "datasource_id": effective}
    ctx = {"user_id": int(identity.get("user_id") or 0),
           "username": identity.get("username") or "",
           "workspace_id": int(identity.get("workspace_id") or 0)}
    if (ds.get("sql_query") or "").strip():
        out = _explain_sql_dataset(ds, req, identity)
    elif (ds.get("object_key") or "").strip():
        out = _explain_semantic_dataset(ds, req, identity, ctx)
    else:
        raise ValueError("数据集缺少执行定义: 请配置执行 SQL 或绑定本体对象")
    out["dataset"] = {"id": int(ds.get("id") or dataset_id),
                      "name": ds.get("name") or "",
                      "source_type": ds.get("source_type") or ""}
    # 对外只回生效源**业务名**（与取数同口径，不回 id/host/账号）
    out["datasource"] = effective_source_name(effective)
    return out


def _explain_semantic_dataset(ds: dict, params: dict, identity: dict, ctx: dict) -> dict:
    """语义型：跑 1~5 闸门 + RLS 改写（不执行），回 base/secured SQL 与拒绝原因。"""
    from backend.semantics.binding_resolver import resolve_binding
    from backend.semantics.gates import run_gates
    from backend.semantics.intent import parse_intent
    from backend.semantics.planner import plan

    scopes = _scope_filters(int(ds.get("id") or 0), identity)
    filters = list(params.get("filters") or [])
    filters += [{"dim": s["field"], "op": s["op"], "value": s["value"]} for s in scopes]
    payload = {
        "object": ds.get("object_key") or "",
        "metrics": params.get("measures") or params.get("metrics") or [],
        "dimensions": params.get("dimensions") or [],
        "filters": filters,
        "order": params.get("order") or [],
        "limit": min(int(params.get("limit") or _DEFAULT_LIMIT), _MAX_LIMIT),
        "datasource_id": int(ds.get("datasource_id") or 0),
    }
    for key in ("time_window", "time_column", "time_grain",
                "time_range", "time_start", "time_end"):
        if params.get(key) not in (None, "", [], {}):
            payload[key] = params[key]
    q, err, _notes = parse_intent(payload)
    if err:
        raise ValueError(f"查询意图非法: {err}")
    binding, _bw = resolve_binding(q.object, datasource_id=q.datasource_id)
    if binding is None:
        raise ValueError(f"对象 '{q.object}' 未绑定到任何物理表, 请检查本体模型")
    p = plan(q, binding)
    se = run_gates(q, binding, p, ctx)
    # 拒绝态也回 base_sql（“拒在哪一步/什么形状”才可诊断），但不下发任何数据行
    base_sql = se.base_sql or p.sql
    return {
        "execution_path": "semantic",
        "object_key": q.object,
        "dialect": p.dialect,
        "route": p.route,
        "sql": base_sql,
        "secured_sql": se.secured_sql or "",
        "allowed": bool(se.allowed),
        "blocked_at": se.blocked_at or "",
        "reason": se.reason or "",
        "needs_approval": bool(se.needs_approval),
        "applied_rls": list(se.applied_rls or []),
        "masked_columns": list(se.masked_columns or []),
        "scopes_applied": len(scopes),
        "dimensions": list(q.dimensions or []),
        "measures": list(q.metrics or []),
        "warnings": list(p.warnings or se.warnings or []),
    }


def _explain_sql_dataset(ds: dict, params: dict, identity: dict) -> dict:
    """执行 SQL 型：编译器渲染后按当前身份过治理改写（不执行）。"""
    from backend.core.enforcer import permission_enforcer
    from backend.core.query_executor import validate_sql
    from backend.semantics.dataset_compiler import DatasetCompileError, compile_dataset

    args = params.get("args") or params.get("variables") or {}
    try:
        compiled = compile_dataset(
            ds,
            args=args if isinstance(args, dict) else {},
            dimensions=params.get("dimensions") or [],
            measures=params.get("measures") or params.get("metrics") or [],
            filters=params.get("filters") or [],
            order=params.get("order") or [],
            limit=params.get("limit"),
            time_grain=params.get("time_grain"),
            db_type=_dataset_db_type(ds),
        )
    except DatasetCompileError as e:
        raise ValueError(str(e))
    scopes = _scope_filters(int(ds.get("id") or 0), identity)
    sql = compiled.sql
    if scopes:
        where = _build_where(scopes)
        limit = min(int(params.get("limit") or _DEFAULT_LIMIT), _MAX_LIMIT)
        sql = _scoped_sql(sql, where, limit)
    ok, msg = validate_sql(sql)
    if not ok:
        raise ValueError(f"SQL 校验失败: {msg}")
    effective_id = int(ds.get("datasource_id") or 0)
    try:
        secured, res = permission_enforcer.enforce_sql(
            sql, int(identity.get("user_id") or 0),
            int(identity.get("workspace_id") or 0), effective_id)
    except Exception as e:  # noqa: BLE001 — 与执行口同口径：策略加载失败即拒（不编译未脱敏 SQL）
        raise ValueError(f"权限策略改写失败, 拒绝展示未脱敏 SQL: {e}")
    allowances = getattr(res, "allowed", None)
    # 列级策略：hidden 为不出列，masked 为脱敏出列（与 enforcer.PermissionResult 字段同源）
    masked = sorted(set(getattr(res, "hidden_columns", []) or [])
                    | set((getattr(res, "masked_columns", {}) or {}).keys()))
    return {
        "execution_path": "sql",
        "object_key": ds.get("object_key") or "",
        "dialect": getattr(compiled, "dialect", "") or "",
        "route": "sql",
        "sql": sql,
        "secured_sql": secured or sql,
        "allowed": bool(allowances) if allowances is not None else True,
        "blocked_at": "" if (allowances in (None, True)) else "permission",
        "reason": "" if (allowances in (None, True)) else str(getattr(res, "reason", "") or ""),
        "needs_approval": False,
        "applied_rls": list(getattr(res, "policies_applied", []) or []),
        "masked_columns": masked,
        "scopes_applied": len(scopes),
        "dimensions": [],
        "measures": [],
        "warnings": list(compiled.warnings or []),
    }


def extract_from_sql(req: dict, identity: dict) -> dict:
    """执行 SQL → 语义字段映射建议: 探测输出列, 按 精确名→name_en→别名 匹配语义字段.

    未命中列显式回抛待映射(maps_to 为空 + 候选业务名), 不静默绑定
    (ontology-modeling §7 宁缺勿错)。探测取数经 governed_execute 治理入口。
    """
    _require_manage(identity, "/api/datasets/extract-from-sql")
    sql = (req.get("sql_query") or "").strip()
    if not sql:
        raise ValueError("SQL 不能为空")
    _validate_select(sql)
    uid = int(identity.get("user_id") or 0)
    if not uid:
        raise NoIdentityError("缺少可信用户身份, 拒绝探测取数")
    datasource_id = int(req.get("datasource_id") or 0)
    inner = sql.rstrip(";")
    if "limit" not in inner.lower():
        inner += f" LIMIT 1"
    probe = f"SELECT * FROM ({inner}) AS _ds_extract LIMIT 1"
    from backend.core.governed_query import governed_execute
    result = governed_execute(probe, datasource_id or None, uid,
                              int(identity.get("workspace_id") or 0),
                              identity.get("username") or "")
    columns = [str(c) for c in (result.get("columns") or [])]
    first_row = (result.get("rows") or [{}])[0]
    semantic = _semantic_fields(datasource_id, (req.get("object_key") or "").strip())
    by_name = {f["field"]: f for f in semantic}
    by_en = {str(f.get("label") or ""): f for f in semantic if f.get("label")}
    by_alias: dict = {}
    for f in semantic:
        for a in f.get("aliases") or []:
            by_alias.setdefault(str(a), f)

    fields = []
    for col in columns:
        f = by_name.get(col)
        source = "name"
        if f is None:
            f = by_en.get(col)
            source = "name_en"
        if f is None:
            f = by_alias.get(col)
            source = "alias"
        if f is not None:
            fields.append({"field": col, "maps_to": f["field"],
                           "role": f.get("role") or "dimension", "match_source": source})
        else:
            v = (first_row or {}).get(col)
            role = "measure" if isinstance(v, (int, float)) and not isinstance(v, bool) else "dimension"
            fields.append({"field": col, "maps_to": "", "role": role, "match_source": "none",
                           "candidates": [sf["field"] for sf in semantic][:10]})
    return {"fields": fields,
            "semantic_fields": [f["field"] for f in semantic],
            "unmapped": [f["field"] for f in fields if not f["maps_to"]]}


# ═══════════════════════════════════════════════════════════════════
# 字段定义
# ═══════════════════════════════════════════════════════════════════

def field_formats_for(ds: dict, columns: list) -> dict:
    """数据集字段声明的显示格式 → 按本次输出列筛出要下发的那几项（列名 → 格式令牌）。

    为什么**随取数结果下发**而不是复制进图表 config：字段格式属于数据集口径，
    挂到每张图上就多了 N 份第二事实源（改一次要重挂每张图，且看板引入时容易丢）。
    跟着结果走，存量图表下次刷新即生效，各渲染面（轴标签 / tooltip / 表值图 / 明细表）
    拿到的永远是同一份声明。

    匹配键同时认 SQL 输出列名（`field`）与语义字段业务名（`maps_to`）：SQL 路出前者、
    语义路出后者（SLS ASCII 槽位已由 `apply_output_header` 映回业务名）。
    只回本次结果里真实出现的列，空清单不下发（不给前端塞一个永远用不上的键）。
    """
    config = _parse_json(ds.get("field_config"), [])
    if not isinstance(config, list) or not columns:
        return {}
    by_name: dict = {}
    for entry in config:
        if not isinstance(entry, dict):
            continue
        fmt = str(entry.get("display_format") or "").strip()
        if not fmt:
            continue
        for key in (str(entry.get("field") or "").strip(),
                    str(entry.get("maps_to") or "").strip()):
            if key:
                by_name.setdefault(key, fmt)
    return {col: by_name[col] for col in columns if col in by_name}


def resolve_fields(ds: dict, datasource_id: int | None = None, *, memo: dict | None = None) -> list[dict]:
    """数据集字段: 绑定语义对象时以语义字典为主(随本体自动演进),
    field_config 保存「SQL 输出列 → 语义字段」映射(maps_to)与 SQL 独有列;纯 SQL 源读 field_config.

    每项带 from 标记('semantic' 语义字典演进 | 'config' field_config 手工),
    供前端区分可编辑范围(仅 config 项可改名/改角色)。
    `datasource_id` 可指定按哪个源取字典（跨源数据集切到生效源后，字典行按生效源或
    ds=0 全局行取，否则出现"能取数但字段/口径目录空"的半截功能）。
    `memo` 为调用方提供的请求级字典缓存（{datasource_id: (metrics, dims)}），
    清单类循环传入以免 N×2 次字典回源。
    """
    config = _parse_json(ds.get("field_config"), [])
    object_key = (ds.get("object_key") or "").strip()
    if not object_key:
        for e in config:
            e["from"] = "config"
        return config
    semantic = _semantic_fields(int(ds.get("datasource_id") or 0)
                                if datasource_id is None else int(datasource_id),
                                object_key, memo=memo)
    for f in semantic:
        f["from"] = "semantic"
    if not config:
        return semantic
    by_name = {f["field"]: dict(f) for f in semantic}
    fields = list(by_name.values())
    for e in config:
        target = str(e.get("maps_to") or "")
        if target in by_name:
            by_name[target]["sql_column"] = str(e.get("field") or "")
            # 显示格式是「这个字段怎么给人看」的声明，语义字典行没有承载位，只能由
            # field_config 补到映射后的语义字段上（否则格式配在 SQL 列名上、语义路
            # 输出的是业务名，配了等于没配）。
            fmt = str(e.get("display_format") or "").strip()
            if fmt:
                by_name[target]["display_format"] = fmt
        else:
            extra = dict(e)
            extra["from"] = "config"
            extra["unmapped"] = bool(target)  # 有 maps_to 但语义字段不存在 = 悬空映射
            fields.append(extra)
    return fields


def _semantic_fields(datasource_id: int, object_key: str,
                     *, memo: dict | None = None) -> list[dict]:
    try:
        from backend.semantics.mdl_compiler import _get_dimensions, _get_metrics

        # 字典行本身不缓存（改字典必须即时可见），只在一次请求内按源复用
        rows = memo.get(datasource_id) if memo is not None else None
        if rows is None:
            rows = (_get_metrics(datasource_id), _get_dimensions(datasource_id))
            if memo is not None:
                memo[datasource_id] = rows
        metrics, dims = rows
        metrics = [m for m in metrics if (m.get("bound_object_key") or "") == object_key]
        dims = [d for d in dims if (d.get("bound_object_key") or "") == object_key]
    except Exception as e:  # noqa: BLE001
        logger.warning("[dataset] semantic fields failed ds=%s obj=%s: %s",
                       datasource_id, object_key, e)
        return []
    fields = []
    for d in dims:
        fields.append({
            "field": d["name"], "label": d.get("name_en") or d["name"],
            "role": "dimension", "is_time": (d.get("category") or "") == "时间",
            "aliases": d.get("aliases") or [], "enum": d.get("value_labels") or {},
            "description": d.get("description") or "",
        })
    for m in metrics:
        fields.append({
            "field": m["name"], "label": m.get("name_en") or m["name"],
            "role": "measure", "unit": m.get("unit") or "",
            "aliases": m.get("aliases") or [],
            "calculation": m.get("formula") or "",
            "description": m.get("description") or "",
        })
    return fields


# ═══════════════════════════════════════════════════════════════════
# 行级范围(分享时生效; 只收紧不放宽)
# ═══════════════════════════════════════════════════════════════════

def list_scopes(dataset_id: int) -> list[dict]:
    rows = execute_query(
        "SELECT * FROM adh_dataset_scopes WHERE dataset_id = %s ORDER BY id",
        (dataset_id,)) or []
    for r in rows:
        r["filters"] = _parse_json(r.get("filters"), [])
    return rows


def set_scopes(dataset_id: int, scopes: list[dict], identity: dict) -> dict:
    """全量替换数据集行范围. 每条: {subject_type, subject_id, filters:[{field,op,value}]}"""
    ds = get_dataset(dataset_id)
    if not ds:
        raise ValueError("数据集不存在")
    _require_editor(ds, identity)
    if _es_source_dataset(ds) and (scopes or []):
        # 行级 scope 靠 `SELECT * FROM (正文) AS _ds_scoped WHERE ...` 子查询包裹注入，
        # ES SQL 不接受这种形状（无论内置通道还是 ES 数据源，都无派生表）。存下 scope
        # 等于配了一个永不生效的权限开关，比不配更糟（no-silent-degradation），所以显式拒。
        raise ValueError("ES 型数据集不支持行级范围（靠子查询包裹注入，ES SQL 不成立）；"
                         "请把收窄条件直接写进查询正文；要按角色隔离行可见性，"
                         "请给该 ES 数据源配「行级策略」（治理层会把谓词 AND 进顶层 WHERE）")
    cleaned = []
    for s in scopes or []:
        st = s.get("subject_type")
        if st not in ("user", "role"):
            raise ValueError("subject_type 仅支持 user|role")
        sid = int(s.get("subject_id") or 0)
        if not sid:
            raise ValueError("subject_id 必填")
        filters = []
        for f in (s.get("filters") or []):
            field = str(f.get("field") or "")
            op = str(f.get("op") or "eq")
            if not _FIELD_RE.match(field) or op not in _OPS:
                raise ValueError(f"非法 scope 条件: field={field} op={op}")
            if f.get("value") is None:
                continue
            filters.append({"field": field, "op": op, "value": f["value"]})
        if filters:
            cleaned.append((st, sid, json.dumps(filters, ensure_ascii=False)))
    execute_write("DELETE FROM adh_dataset_scopes WHERE dataset_id = %s", (dataset_id,))
    for st, sid, fj in cleaned:
        execute_write(
            "INSERT INTO adh_dataset_scopes (dataset_id, subject_type, subject_id, filters) "
            "VALUES (%s,%s,%s,%s)", (dataset_id, st, sid, fj))
    return {"success": True, "count": len(cleaned)}


def _scope_filters(dataset_id: int, identity: dict) -> list[dict]:
    """当前用户命中的全部行范围条件(个人 + 角色), AND 合并（嵌入按角色绑定时只取绑定角色）。"""
    uid = int(identity.get("user_id") or 0)
    if not uid:
        return []
    role_id = int(identity.get("role_id") or 0)
    if role_id:
        params: list = [dataset_id, role_id]
        ph = "(subject_type='role' AND subject_id=%s)"
    else:
        params = [dataset_id, uid]
        ph = "(subject_type='user' AND subject_id=%s)"
        role_name = identity.get("role") or ""
        if role_name:
            role = execute_query("SELECT id FROM adh_roles WHERE name=%s",
                                 (role_name,), fetchone=True)
            if role:
                ph += " OR (subject_type='role' AND subject_id=%s)"
                params.append(int(role["id"]))
    rows = execute_query(
        f"SELECT filters FROM adh_dataset_scopes WHERE dataset_id=%s AND ({ph})",
        tuple(params)) or []
    merged: list[dict] = []
    for r in rows:
        merged.extend(_parse_json(r.get("filters"), []))
    return merged


# ═══════════════════════════════════════════════════════════════════
# ES 型数据源数据集（现在唯一的 ES 形态）：正文权威 + 治理口执行
# ═══════════════════════════════════════════════════════════════════
# 阶段二终态：ES 挂在正式数据源上，治理与 SQL 源同一口径（不是“只读通道”）。
# 消费面：看板/数据集预览的溯源标注与查询审计都读这一份，不在前端另写一句。
_ES_SOURCE_GOVERNANCE_NOTE = {
    "channel": "elasticsearch_datasource",
    "column_policy": "compiled_into_sql",
    "row_filter": "compiled_into_sql",
    "gate": "permission_enforcer+index_allowlist",
    "note": "Elasticsearch 数据源：列级屏蔽/脱敏编译进待执行 SQL，行级策略以 AND 写进顶层 WHERE；"
            "可查范围另受数据源登记的索引别名/模式硬门约束。",
}

# 写给建模人员的方言规则：每条都有实机凭据（集群 ES 8.9.1，探针 logs/probe_es_sql_shapes{,2,3,4}.py），
# 不凭通用 SQL 直觉写。唯一对外返回的文案源（避免前端另写一份飘移）。
_ES_SQL_HINT = (
    "Elasticsearch SQL 是受限方言（以下均经本集群实测）：只能单条 SELECT、FROM 只能一个索引模式、"
    "无 JOIN/CTE，必须显式 LIMIT。索引名含连字符与点，不包双引号会被当成减法；必须写 "
    'FROM "模式名"（模式原样复制，不展开成具体月索引）。字段名同样要双引号："@timestamp"'
    "（反引号不行，实测报 parsing_exception）。日期轴用 DATE_TRUNC('DAY'|'WEEK'|'MONTH'|"
    "'QUARTER', \"字段\")；DATE_FORMAT 实测会语法通过但把格式串当常量返回（错数），已拒收。"
    "text 字段可直接 GROUP BY（ES 自动取 .keyword 子字段）。时间片段接在模式末尾（如 \"logs-*2026.11\"）"
    "只收窄**索引**、不收窄行（实测该模式仍含上月数据）；要按时间收行请写 WHERE \"@timestamp\" 范围。"
    "全模式聚合（实测 2.7 亿行）会超过默认 20s 超时，请靠 WHERE/时间片段收小后再挂图。"
)


def _es_default_window(ds: dict, args: dict) -> tuple[dict, dict]:
    """ES 正文引用了 `start_time`/`end_time` 而值为空时，由服务端补滚动窗。

    为何只能在服务端补（全部为本集群实测，不是推测）：ES SQL 拿不到可用的“本地当前时刻”——
    - `NOW()` 不支持；`CURRENT_TIMESTAMP` 返回 UTC ISO 串（含 `T`/`Z`），与库里
      `yyyy-MM-dd HH:mm:ss` 的本地时间串**不能按字典序比**（同日会被判错方向）；
    - `DATE_FORMAT(x, 'yyyy-MM-dd HH:mm:ss')` 把格式串当**字面量**返回（实测得到字串本身）；
    - 拿日期算式直接比 text 列会退化成不过滤（实测 COUNT 与全量一致）。
    不补的代价：留空 = 全量扫所有月度索引（App 使用趋势实测 20s 读超时），
    并把几年历史灌进图表缓存。MySQL 侧同一口径写在正文里（`COALESCE(NULLIF(p,''), NOW())`），
    这里等价补齐，并把实际窗口回显在结果的 `default_window` 里告知调用方，
    不留“看不见的默认值”（no-silent-degradation）。
    """
    from datetime import datetime, timedelta

    from backend.semantics.sql_params import parse_variables

    body = str(ds.get("sql_query") or "")
    out = dict(args or {})
    applied: dict = {}
    if "${start_time}" not in body and "${end_time}" not in body:
        return out, applied
    try:
        days = max(1, int((parse_variables(ds.get("variables")).get("days") or {}).get("default") or 30))
    except (TypeError, ValueError):
        days = 30
    now = datetime.now()
    for key, value in (("start_time", (now - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")),
                       ("end_time", now.strftime("%Y-%m-%d %H:%M:%S"))):
        if f"${{{key}}}" not in body or str(out.get(key) or "").strip():
            continue          # 正文未引用 / 调用方显式给了值 → 不覆盖
        out[key] = value
        applied[key] = value
    if applied:
        applied["days"] = days
        applied["reason"] = "未传时间参数，服务端按数据集默认窗口补齐（ES SQL 无本地当前时刻表达式）"
    return out, applied


def _render_es_body(ds: dict, args: dict) -> str:
    """数据集正文 + 运行参数 → 可下发 ES SQL（参数按声明渲染成受控字面量）。

    未声明参数/缺参/类型不符全部报错（与编译层同口径），不静默丢参数后跑一条
    “少了一个筛选条件”的查——那会直接多数。
    """
    from backend.semantics.sql_params import parse_variables, render_body

    decls = parse_variables(ds.get("variables"))
    body, errs = render_body(str(ds.get("sql_query") or ""), decls, args if isinstance(args, dict) else {})
    if errs:
        raise ValueError("; ".join(errs[:6]))
    return body.strip().rstrip(";")


def _es_audit(identity: dict, ds: dict, sql: str, *, ok: bool, row_count: int = 0,
              reason: str = "") -> None:
    """ES 取数审计：只记索引模式与行数，**不记数据行**（避免审计成为敏感数据的第二副本）。

    失败不得影响主链路（护栏 §9），但失败本身必须可查：成功与拒绝均落一行。
    """
    try:
        from backend.common.auth import log_audit
        from backend.core import es_client

        # 索引范围优先取本次正文；去重命中时传的是空串（不拿备忘录里那份 SQL 记审计），
        # 就回取数据集正文模板里的索引引用（不随时间参数漂移）
        indexes = ",".join(es_client.from_indexes(sql)
                          or es_client.from_indexes(str(ds.get("sql_query") or ""))
                          or []) or "-"
        log_audit(
            int(identity.get("user_id") or 0), str(identity.get("username") or ""),
            action="es_dataset_query" if ok else "es_dataset_query_denied",
            target_type="elasticsearch", target_id=int(ds.get("id") or 0),
            detail=(f"dataset={ds.get('name')} index={indexes} rows={row_count}"
                    + (f" reason={reason}" if reason else "")),
        )
    except Exception as exc:  # noqa: BLE001 — 审计不得影响取数主链路
        logger.debug("[dataset] es audit skipped: %s", exc)


def _es_dedup_key(ds: dict, params: dict, identity: dict) -> tuple | None:
    """同参数去重的键；返回 None = 本次不去重（宁可多跑一次，不能复用错的东西）。

    键 = 数据集版本 + 身份 + **params 全量规范化**。这里故意不用“白名单取几个键”：
    图表刷新路径带的是 `{args, limit, filters, order, dimensions, measures, datasource}`
    一整块（见 `dashboard_service.refresh_chart`），只拾 args/limit 会让真路径永远不去重；
    反过来，把整个 params 进键 = 任何影响结果的输入不同就不共用，不会漏维度。

    身份进键是硬要求：角色授权/RLS/脱敏策略按人不同，不同用户绝不共用一份结果。
    数据集 `updated_at` 进键：改完正文就是另一个键（写路径另外显式 clear）。
    """
    if _paging_request(ds, params):
        # 翻页带 search_after 游标上下文，复用会打乱页序（且翻页是交互行为，不是批量重复）
        return None
    try:
        blob = json.dumps(params, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return None
    return (int(ds.get("id") or 0), str(ds.get("updated_at") or ""),
            int(identity.get("user_id") or 0), int(identity.get("workspace_id") or 0), blob)


def _query_es_deduped(ds: dict, params: dict, identity: dict, run: Callable[[], dict]) -> dict:
    """ES 两支取数共用的同参数去重外壳（设计前提见 `backend/common/query_dedup`）。

    为什么只套 ES 两支：重查询超读预算发生在“一张板多张卡打同一条聚合”上，而 ES
    日志集正是这种形状（单条 13s / 预算 20s，4 张卡并发时互相拖到全部超时）；
    MySQL/Doris 等 SQL 分支与语义分支不在本次改动里顺手改动（改动面越小越容易判断对不对）。
    """
    from backend.common import query_dedup
    from backend.common.config import ES_QUERY_DEDUP_TTL_SEC

    key = _es_dedup_key(ds, params, identity)
    if not key or ES_QUERY_DEDUP_TTL_SEC <= 0:
        return run()
    result, source = query_dedup.run(key, run, ttl=ES_QUERY_DEDUP_TTL_SEC)
    if query_dedup.shared_source(source):
        # 命中不发 ES 请求，但审计照旧落一行（护栏 §9：成功与拒绝均落审计），并把
        # “这次没真跑”写进原因与响应：去重不得被藏起来，否则排查时会以为真执行了。
        # 不拿备忘录里那份 SQL 去记审计：只记数据集与索引范围（首发那条已经记了完整索引清单）。
        _es_audit(identity, ds, "", ok=True, row_count=len(result.get("rows") or []),
                  reason=f"dedup:{source}")
        result["query_dedup"] = source
    return result


def _es_source_dataset(ds: dict) -> bool:
    """该 SQL 数据集的执行源是否 ES 型（阶段二迁移后的 ES 数据集判据）。

    判据只用数据源 db_type（单一事实源），不再拿 `es_pattern` 当辅助信号（迁移后会残留旧值）；
    实现下沉到 L0 `datasource_db.is_es_datasource`，与语义层编译门（planner）同一个口径。
    """
    from backend.common.db.datasource_db import is_es_datasource

    return is_es_datasource(int(ds.get("datasource_id") or 0))


def _es_paging_scope_label(ds: dict, source_id: int) -> str:
    """翻页上下文的作键分量：执行源 + 正文 FROM 引用的索引（两者都不随时刻变化）。

    与 `es_pagination.paging_key` 同一纪律：拿渲染后的正文算会因滚动窗逐秒漂移，
    第 2 页永远找不到首页留下的游标。迁移后不再有 `es_pattern`，索引目标改从正文模板取。
    """
    from backend.core import es_client

    refs = ",".join(sorted(set(es_client.from_indexes(str(ds.get("sql_query") or "")))))
    return f"source:{source_id}|{refs or '-'}"


def _query_es_on_source(ds: dict, params: dict, scopes: list[dict], identity: dict) -> dict:
    """挂在 ES 数据源上的数据集取数（阶段二终态）：正文权威 + 治理口执行。

    与 `_query_sql` 主分支的四处不同都是 ES SQL 引擎边界决定的，不是简化实现：
    1. **不套** `SELECT * FROM (…) AS _ds_base`：ES 无派生表（实机：包裹后子字段 `.keyword`
       不透传、谓词直接报错），外层二次聚合/过滤也无从表达 ⇒ 正文形状就是本次口径，
       与迁移前走内置通道时逐字一致（同一张图不得多一层或少一层聚合）。
    2. 翻页走 `es_pagination`（`/_sql/translate` + `search_after` 游标），经治理口的分页
       形态 `execute_es_page_with_permission`：ES SQL 语法里没有 OFFSET，
       `COUNT(*) FROM (…) AS x` 也不成立（实机均回 400）。
    3. 时间参数留空由服务端补滚动窗（`_es_default_window`），并把实际窗口回显给调用方。
    4. 行级 scope 不能用（它靠包裹子查询叠加）：ES 源的行级隔离请配「行级策略」，
       治理层会把谓词 AND 进顶层 WHERE（阶段一已落地并真机验证）。

    权限/RLS/列级脱敏/审计全部经统一取数执行口（护栏 §1），不再是内置通道的
    “白名单即闸门”口径 —— 这正是本次迁移的目的。
    """
    from backend.core import es_pagination
    from backend.core.governed_query import governed_execute
    from backend.core.query_executor import execute_es_page_with_permission
    from backend.semantics.dataset_compiler import _flat_detail_sql

    if scopes:
        raise ValueError("ES 型数据集不支持行级范围（scope 靠包裹子查询叠加，ES SQL 无派生表）；"
                         "请按角色配「行级策略」（ES 源支持顶层 WHERE 注入）")
    if params.get("filters") or params.get("order"):
        raise ValueError("ES 型数据集不支持运行时筛选器/排序追加（无外层 AST 改写可用）；"
                         "请把条件做成数据集参数 ${...} 写进正文")
    if params.get("dimensions") or params.get("measures") or params.get("metrics"):
        # 迁移前走内置通道时这两类参数被整体忽略（正文自己就是聚合口径）。现在显式拒
        # 而不是继续静默忽略：“图上绑了指标”与“实际出的数”必须是一回事（no-silent-degradation）。
        raise ValueError("ES 型数据集不支持运行时二次聚合（dimensions/measures）：ES SQL 无派生表，"
                         "外层再包一次 GROUP BY 不成立；请把聚合写在正文里，图表按输出列绑定字段")

    source_id = int(ds.get("datasource_id") or 0)
    raw_args = params.get("args") or params.get("variables") or {}
    es_args, default_window = _es_default_window(ds, raw_args)
    # 行数上限与正文自带的尾部 LIMIT 取小值合一（与编译器 flat 形态同一实现）：
    # 不套壳就不能把 limit 写在外层，拿“图上只显 20 行、实际拉 500 行”的口径偏差不可接受。
    page = _paging_request(ds, params)
    limit = min(int(params.get("limit") or _DEFAULT_LIMIT), _MAX_LIMIT)
    if page:
        limit = min(limit, page[0])
    sql = _flat_detail_sql(_render_es_body(ds, es_args), limit)

    uid = int(identity.get("user_id") or 0)
    ws = int(identity.get("workspace_id") or 0)
    user_context = {"user_id": uid, "username": identity.get("username") or ""}
    paged: dict | None = None
    try:
        if page:
            paged = execute_es_page_with_permission(
                sql, source_id, user_context, ws,
                page_size=page[0], page_num=page[1],
                context_key=es_pagination.paging_key(
                    _es_paging_scope_label(ds, source_id),
                    str(ds.get("sql_query") or ""), raw_args, page[0]))
            result = {"columns": paged["columns"], "rows": paged["rows"],
                      "row_count": paged["row_count"], "elapsed_ms": paged.get("elapsed_ms")}
        else:
            result = governed_execute(sql, source_id, uid, ws, identity.get("username") or "")
    except NoIdentityError:
        raise
    except es_pagination.EsPagingUnsupported as exc:
        # 正文形态不可按页取（聚合/表达式/列映射对不上）：指名怎么改，不回“空结果”充数
        _es_audit(identity, ds, sql, ok=False, reason=str(exc))
        raise ValueError(str(exc)) from exc
    except PermissionError as exc:
        # 治理拒绝文案（行/列策略、越权）可诊断，原样外抛（不含地址/凭据）
        _es_audit(identity, ds, sql, ok=False, reason=str(exc))
        raise
    except Exception as exc:  # noqa: BLE001  原始报错仅进日志，对外按错因分类
        logger.error("[dataset] es-source execution failed ds=%s: %s", ds.get("id"), exc)
        _es_audit(identity, ds, sql, ok=False, reason=type(exc).__name__)
        raise ValueError(_exec_fail_text(str(exc), "es", _exec_category_of(exc))) from exc

    result["dataset"] = ds.get("name")
    result["execution_mode"] = "es"
    # 治理标注必须随结果下发（前端不得再按 `execution_mode==='es'` 硬编码“未施加策略”）：
    # 数据源型 ES 集恰恰**在治理域内**（列级屏蔽/脱敏与行过滤都编译进待执行 SQL），
    # 沿用内置通道那句话就是反向陈述，管理员会按“这里没权限生效”去做错误判断。
    result["governance"] = _ES_SOURCE_GOVERNANCE_NOTE
    try:
        result["es_indexes"] = list(es_client.from_indexes(sql) or [])
    except Exception:  # noqa: BLE001 — 标注取不到不影响取数，退为空（前端显 '-'）
        result["es_indexes"] = []
    _es_audit(identity, ds, sql, ok=True, row_count=int(result.get("row_count") or 0))
    if paged is not None:
        result["total"] = paged.get("total")
        result["paging"] = {
            "mode": paged.get("paging_mode"),
            "page_size": paged.get("page_size"),
            "page_num": paged.get("page_num"),
            "total": paged.get("total"),
            # 集群无 PIT ⇒ 游标式只能往后走（随机跳页不可得）：前端据此只给顺序按钮
            "can_jump": False,
            # 正文的 sort + `search_after` 补的 `_doc` 全序 tiebreaker ⇒ 行序恒确定
            "stable_order": True,
        }
    else:
        # 不分页：与 SQL 路同一说法判“本次是否取完”（撞线=可能还有更多，不得冒充全量）
        if len(result.get("rows") or []) >= _sql_row_cap(sql):
            result["truncated"] = True
        else:
            result["unpaged"] = True
    if default_window:
        result["default_window"] = default_window
    return result


# ═══════════════════════════════════════════════════════════════════
# 统一取数入口(看板/预览/Chat 共用)
# ═══════════════════════════════════════════════════════════════════

# 在途相同查询合并（single-flight）：仅生命周期 = 单次真实执行期间，不落库、不跨请求留存。
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT_RUNS: dict[str, dict] = {}
_INFLIGHT_WAIT_TIMEOUT_SEC = 75.0


def _inflight_key(ds: dict, effective: int, params: dict, scopes: list, identity: dict) -> str:
    payload = {
        "ds": int(ds.get("id") or 0),
        "src": int(effective or 0),
        "sql": ds.get("sql_query") or "",
        "obj": ds.get("object_key") or "",
        "params": params or {},
        "scopes": scopes or [],
        "uid": int(identity.get("user_id") or 0),
        "rid": int(identity.get("role_id") or 0),
        "uname": str(identity.get("username") or ""),
    }
    return json.dumps(payload, sort_keys=True, default=str, ensure_ascii=False)


def _run_inflight_coalesced(key: str, fn: Callable[[], dict]) -> dict:
    with _INFLIGHT_LOCK:
        entry = _INFLIGHT_RUNS.get(key)
        is_leader = entry is None
        if is_leader:
            entry = {"event": threading.Event()}
            _INFLIGHT_RUNS[key] = entry

    if not is_leader:
        # 同批在途请求：等待首个执行的结果；若异常超时未完成则自行执行（绝不无限死等）
        if entry["event"].wait(timeout=_INFLIGHT_WAIT_TIMEOUT_SEC):
            if "error" in entry:
                raise entry["error"]
            return copy.deepcopy(entry["result"])
        return fn()

    try:
        entry["result"] = fn()
    except BaseException as exc:  # noqa: BLE001  原样传播给所有同批等待方与自身
        entry["error"] = exc
    finally:
        with _INFLIGHT_LOCK:
            _INFLIGHT_RUNS.pop(key, None)
        entry["event"].set()
    if "error" in entry:
        raise entry["error"]
    return entry["result"]


def query_dataset(dataset_id: int, params: dict, identity: dict) -> dict:
    """按当前身份取数: 权限/RLS/敏感屏蔽/审计/scopes 全部服务端施加.

    params: {dimensions[], measures[], filters[], order[{by,desc}], limit,
             args{}, site?, datasource?, preferred_datasource_id?,
             page_size?, page_num?}
    分页两件是表值图真分页专用：`page_size` 每页行数（服务端硬上限 100）、`page_num` 页号（从 1 起）。
    偏移量由服务端算，不接受调用方递交 offset；**也没有 `count_sql`**：统计语句不得由调用方递交，
    统一由服务端从数据集编译产物生成。
    是否真的按页取还看数据集的 `paginable`（明细行集 vs 统计汇总）：未开启则分页参数无效，
    整结果集一次返回（上限 `_MAX_LIMIT`，撞到即标 `truncated`）。
    `site`/`datasource` 是业务名（唯一可接受的选源入参，服务端在可用范围∩授权集内
    解析为 id）；本函数**不接受** datasource_id（§7 黑盒，内部 id 不得由外部供给）。
    semantic 源走七闸门链; sql 源走 governed_execute(scope 以子查询包裹);
    ES 型数据源走 `governed_execute`/`execute_es_page_with_permission`（同一治理口，
    差别只在正文形状与翻页手法，见 `_query_es_on_source`）。

    `identity.role_id` 存在（嵌入按角色绑定）时，在取数线程内部激活绑定角色上下文
    （ContextVar 不会自动跨 viz_query_pool 线程池传播，必须在 worker 内 set）。
    """
    role_id = int((identity or {}).get("role_id") or 0)
    if role_id:
        from backend.core.role_service import role_service
        with role_service.bound_role_context(role_id):
            return _query_dataset_impl(dataset_id, params, identity)
    return _query_dataset_impl(dataset_id, params, identity)


def _query_dataset_impl(dataset_id: int, params: dict, identity: dict) -> dict:
    ds = get_dataset(dataset_id)
    if not ds or ds.get("status") != "active":
        raise ValueError("数据集不存在或已停用")
    # 归属/可见性同口径校验（列表隐藏 ≠ 取不到数，这里才是真闸门）：
    # 属主/admin/workspace+角色授权 可过；他人 private 或未授权的 workspace 一律拒。
    _assert_dataset_visible(ds, identity, action="取数")
    if params.get("datasource_id"):
        raise ValueError("不接受数据源内部 id：请用 site（站点业务名）或 datasource（数据源业务名）指定")
    scopes = _scope_filters(dataset_id, identity)
    # 生效源解析（服务端定源，不猜）：可用数据源范围 ∩ 角色授权集
    effective = resolve_effective_source(
        ds, identity,
        site=str(params.get("site") or ""),
        datasource=str(params.get("datasource") or ""),
        preferred_id=int(params.get("preferred_datasource_id") or 0),
        model_id=int(params.get("model_id") or 0))
    # 生效源注回副本：下游（方言正文/编译方言/执行源/字段目录）一律按生效源，
    # 跨引擎时不得拿执行源的 db_type 去编译（历史单源假设）。
    ds = {**ds, "datasource_id": effective}
    # 执行路径显式选择(非降级): 执行 SQL 是实际执行通道; 仅绑定语义对象时走七闸门语义链。
    if (ds.get("sql_query") or "").strip():
        exec_fn = lambda: _query_sql(ds, params, scopes, identity)
    elif (ds.get("object_key") or "").strip():
        exec_fn = lambda: _query_semantic(ds, params, scopes, identity)
    else:
        raise ValueError("数据集缺少执行定义: 请配置执行 SQL 或绑定本体对象")
    # 同一整板并发刷新时，多张 KPI 卡常共用同一数据集与完全相同的参数（实测 4 张 KPI
    # 同时打同一条告警全表扫，互相拖慢至 30s 读超时）。这里只合并**同一时刻在途**的
    # 完全相同执行（含身份/行级 scopes/生效源/SQL 版本，防跨用户或跨口径串数据）：
    # 不是 TTL 缓存——执行完成即从注册表移除，下一次刷新必定重查源库；失败异常也原样
    # 抛给每个等待方，不吞错不降级。
    flight_key = _inflight_key(ds, effective, params, scopes, identity)
    # 浅拷贝顶层字典：leader 随后补 field_formats/datasource 等键时不会改到刚发布给
    # 在途等待方的 entry['result']；嵌套 rows 仅由各自持有方读取（等待方已 deepcopy）。
    result = dict(_run_inflight_coalesced(flight_key, exec_fn))
    # 类型归一（Decimal→float、时间→字符串）：三条通道（SQL / 语义 / ES）在这里**收口**，
    # 与 Chat 图表卡同一实现（`report_document_service.normalize_chart_rows`）。
    # 为什么必须做：取数链路的序列化层次随引擎与依赖版本而变，DECIMAL 落到结果里可能是
    # Decimal 对象、也可能是 float；不归一就会把 Decimal 原样交给 JSON —— 写进
    # `adh_charts.data_cache` 时它只能变成字符串（"0.0080"），前端按**首行取值类型**识别
    # 数值列，字符串形态认不出 Y 轴，KPI 卡直接渲染失败（线上「订单完成率」即此形态）。
    # 归一无损：只改类型不改取值；且必须在校验/落缓存之前做（校验对象 = 前端将拿到的形状）。
    from backend.modules.viz.services.report_document_service import normalize_chart_rows
    result["columns"], result["rows"] = normalize_chart_rows(
        result.get("columns") or [], result.get("rows") or [])
    # 对外只回生效源**业务名**（看板/报表/Chat 可诊断"这次跑的哪个源"），不回 id
    result.pop("datasource_id", None)
    result["datasource"] = effective_source_name(effective)
    # 字段显示格式随结果下发（数据集是权威源），渲染面据此把 ISO 时间串归成人读值
    formats = field_formats_for(ds, result.get("columns") or [])
    if formats:
        result["field_formats"] = formats
    return result


def _query_semantic(ds: dict, params: dict, scopes: list[dict], identity: dict) -> dict:
    from backend.semantics.binding_resolver import resolve_binding
    from backend.semantics.gates import execute_semantic
    from backend.semantics.intent import parse_intent
    from backend.semantics.planner import plan

    if _paging_request(ds, params):
        # 语义链（七闸门）只出 `LIMIT n`，没有 OFFSET/COUNT 形状可用；翻页需要包裹
        # 子查询，会绕过闸门编译产物。不做“只改显示行”的假分页（那会把同一页当第二页）。
        # 能走到这里说明数据集已标 `paginable`，而语义型根本翻不了 —— 指名改配置。
        raise ValueError("语义型数据集不支持按页取数（七闸门产物无 OFFSET/行总数形状）；"
                         "请改挂 SQL 型数据集，或在数据集关闭「支持分页」")

    filters = list(params.get("filters") or [])
    filters += [{"dim": s["field"], "op": s["op"], "value": s["value"]} for s in scopes]
    payload = {
        "object": ds.get("object_key") or "",
        "metrics": params.get("measures") or params.get("metrics") or [],
        "dimensions": params.get("dimensions") or [],
        "filters": filters,
        "order": params.get("order") or [],
        "limit": min(int(params.get("limit") or _DEFAULT_LIMIT), _MAX_LIMIT),
        "datasource_id": int(ds.get("datasource_id") or 0),
    }
    # 相对时间窗（近 7 天/本月/今年）与时间列/粒度必须能进来：否则直建大屏的图
    # 刷新时只剩维度/指标，时间过滤被默默丢掉 → “建屏时对、刷新后变成全量”。
    # 统一交 `parse_intent` 校验（形状不合法就报错，不静默丢）。
    for key in ("time_window", "time_column", "time_grain",
                "time_range", "time_start", "time_end"):
        if params.get(key) not in (None, "", [], {}):
            payload[key] = params[key]
    q, err, notes = parse_intent(payload)
    if err:
        raise ValueError(f"查询意图非法: {err}")

    binding, _bw = resolve_binding(q.object, datasource_id=q.datasource_id)
    if binding is None:
        raise ValueError(f"对象 '{q.object}' 未绑定到任何物理表, 请检查本体模型")
    p = plan(q, binding)
    if not p.sql:
        raise ValueError("语义层护栏拒绝了本次查询")
    try:
        se = execute_semantic(q, binding, p, {
            "user_id": int(identity.get("user_id") or 0),
            "username": identity.get("username") or "",
            "workspace_id": int(identity.get("workspace_id") or 0),
        }, question=f"dataset:{ds.get('name')}")
    except Exception as e:  # noqa: BLE001  原始报错仅进日志
        logger.error("[dataset] semantic execution failed ds=%s: %s", ds.get("id"), e)
        raise ValueError(_exec_fail_text(str(e), _dataset_db_type(ds), _exec_category_of(e)))
    if not se.allowed:
        # 执行阶段失败按错因分类给文案; 策略拒绝(权限/护栏)回声明式原因
        if getattr(se, "blocked_at", "") == "execute":
            logger.error("[dataset] semantic execute-stage denied: %s", se.reason)
            raise PermissionError(_exec_fail_text(str(se.reason), _dataset_db_type(ds)))
        raise PermissionError(se.reason or "查询被安全闸门拦截")
    result = dict(se.result or {})
    # SLS/Presto 编译产物的外层列名是 ASCII 槽位（o0/o1…）：语义路与 SQL 路必须同一口径映回业务名。
    # 旧写法只在 SQL 路（compiled.header_map）映、语义路直接下发槽位，看板/报表把“o0”当列名给用户。
    from backend.semantics.execute import apply_output_header
    result = apply_output_header(result, p.output_header_map or {})
    rows = result.get("rows") or []
    if len(rows) > _MAX_LIMIT:
        result["rows"] = rows[:_MAX_LIMIT]
        result["truncated"] = True
    else:
        result["unpaged"] = True   # 语义路不按页取数，未撞线即完整（与 SQL/ES 路同口径）
    result["applied_rls"] = se.applied_rls
    result["masked_columns"] = se.masked_columns
    result["dataset"] = ds.get("name")
    result["execution_mode"] = "semantic"
    return result


def _dataset_db_type(ds: dict) -> str:
    """数据集执行数据源的 db_type（决定正文变体与编译方言）；查不到回落 mysql。"""
    ds_id = int(ds.get("datasource_id") or 0)
    if not ds_id:
        return "mysql"
    try:
        from backend.common.db.datasource_db import get_datasource_by_id

        return str((get_datasource_by_id(ds_id) or {}).get("db_type") or "mysql")
    except Exception as e:  # noqa: BLE001 — 查不到不阻断，但保守用 mysql 族
        logger.warning("[dataset] db_type lookup failed for ds=%s: %s", ds_id, e)
        return "mysql"


def has_row_scopes(dataset_id: int) -> bool:
    """该数据集是否配了行级范围（供语义层绑定前判定）。"""
    row = execute_query(
        "SELECT COUNT(*) AS n FROM adh_dataset_scopes WHERE dataset_id = %s",
        (int(dataset_id or 0),), fetchone=True)
    return bool(row and int(row.get("n") or 0) > 0)


def _query_sql(ds: dict, params: dict, scopes: list[dict], identity: dict) -> dict:
    """SQL 数据集取数：编译委托 `semantics.dataset_compiler`（与语义层同一实现）。

    参数渲染/方言正文选择/输出列聚合全在编译器；本函数只负责把
    行级 scope 以子查询包裹叠加（只收紧不放宽）并送治理执行口。
    服务端分页（看板表值图「服务端分页」）也在这里施加：行数上限用外层
    `LIMIT n OFFSET m`（MySQL 系与 Presto/SLS 同语法），行总数用 COUNT 包裹统计——
    **两条都由服务端基于数据集编译产物生成**，不接受调用方递交的 count SQL
    （旧的 `count_sql` 参数是一条可任意递交的裸 SQL 取数通道，已废除）。
    """
    from backend.core.query_executor import validate_sql
    from backend.core.governed_query import governed_execute
    from backend.semantics.dataset_compiler import DatasetCompileError, compile_dataset

    if _es_source_dataset(ds):
        # ES 型执行源另走一条形态：编译器会给正文套一层派生表（`FROM (…) AS _ds_base`），
        # 而 ES SQL 无派生表也无 OFFSET —— 详见 `_query_es_on_source`。
        # 现网 App 使用类数据集就落在这一支（source_type=sql + ES 数据源），所以去重必须套在这里。
        return _query_es_deduped(ds, params, identity,
                                 lambda: _query_es_on_source(ds, params, scopes, identity))

    args = params.get("args") or params.get("variables") or {}
    try:
        compiled = compile_dataset(
            ds,
            args=args if isinstance(args, dict) else {},
            dimensions=params.get("dimensions") or [],
            measures=params.get("measures") or params.get("metrics") or [],
            filters=params.get("filters") or [],
            order=params.get("order") or [],
            limit=params.get("limit"),
            time_grain=params.get("time_grain"),
            db_type=_dataset_db_type(ds),
        )
    except DatasetCompileError as e:
        # 参数非法/无本引擎正文: 直接告诉调用方原因（fail-loud，不换通道不降级）
        raise ValueError(str(e))
    for w in compiled.warnings:
        logger.info("[dataset] %s: %s", ds.get("name"), w)

    sql = compiled.sql
    if scopes:
        where = _build_where(scopes)
        limit = min(int(params.get("limit") or _DEFAULT_LIMIT), _MAX_LIMIT)
        sql = _scoped_sql(sql, where, limit)

    total = None
    page = _paging_request(ds, params)
    stable_order = True
    if page:
        sql, total, stable_order = _apply_server_pagination(sql, page[0], page[1], ds, identity)

    ok, msg = validate_sql(sql)
    if not ok:
        raise ValueError(f"SQL 校验失败: {msg}")

    try:
        result = governed_execute(
            sql, int(ds.get("datasource_id") or 0) or None,  # 0 → 默认引擎(与 Playground 同口径)
            int(identity.get("user_id") or 0),
            int(identity.get("workspace_id") or 0),
            identity.get("username") or "")
    except NoIdentityError:
        raise
    except Exception as e:  # noqa: BLE001  原始报错(含主机/账号)仅进日志, 对外按错因分类
        logger.error("[dataset] sql execution failed ds=%s: %s", ds.get("id"), e)
        raise ValueError(_exec_fail_text(str(e), _dataset_db_type(ds), _exec_category_of(e)))
    result["dataset"] = ds.get("name")
    result["execution_mode"] = "sql"
    if compiled.resolved_tables:
        result["resolved_tables"] = compiled.resolved_tables
    # SLS/Presto 拒非 ASCII 标识符：编译器外层投影用 ASCII 槽位 o{i} + header_map 映回业务名。
    # 与 semantics.execute._to_result 同口径，使数据集页/看板/报表看到中文列名。
    if compiled.header_map:
        cols = result.get("columns") or []
        result["columns"] = [compiled.header_map.get(c, c) for c in cols]
        rows = result.get("rows") or []
        if rows and isinstance(rows[0], dict):
            result["rows"] = [
                {compiled.header_map.get(k, k): v for k, v in r.items()} for r in rows
            ]
    if total is not None:
        result["total"] = total
    if page:
        result["paging"] = {
            "mode": "offset",
            "page_size": page[0],
            "page_num": page[1],
            "total": total,
            # LIMIT/OFFSET 可随机定位：页码直接可点（与 ES 游标式同一字段不同值，前端据此分流）
            "can_jump": True,
            # 正文顶层没有 ORDER BY 时，行序由执行引擎自定 → 相邻页会重行/漏行。
            # 分页参数没错，错在集合本身没有可翻的顺序 —— 必须显式说出来（前端出提醒）
            "stable_order": stable_order,
        }
    else:
        # 不分页：按编译产物尾部的 LIMIT 判断这次是不是把行取完了（撞线=可能还有更多）。
        # 与 ES 路同一件事必须同一说法：truncated / unpaged 二选一，渲染面据此决定
        # “要不要重查”“共 N 行能不能当成全量”。
        if len(result.get("rows") or []) >= _sql_row_cap(sql):
            result["truncated"] = True
        else:
            result["unpaged"] = True
    return result


# 编译产物尾部总是形如 `LIMIT n`（或 SLS flat 形态下正文自带的 `LIMIT n OFFSET m`）
_TRAILING_LIMIT_RE = re.compile(r"\s+LIMIT\s+\d+(\s+OFFSET\s+\d+)?\s*$", re.IGNORECASE)
_TOP_LEVEL_ORDER_RE = re.compile(r"\bORDER\s+BY\b", re.IGNORECASE)


def _sql_row_cap(sql: str) -> int:
    """不分页时本次查询的行数上限 = 编译产物尾部 `LIMIT n`；没有尾部 LIMIT 则按全局上限算。

    撞线就不能宣称“这就是全部”（引擎只是按上限截了返回），必须标 truncated。
    """
    m = _TRAILING_LIMIT_RE.search(sql)
    if not m:
        return _MAX_LIMIT
    return int(m.group(0).split()[1])


def _has_top_level_order_by(sql: str) -> bool:
    """正文最外层有没有 ORDER BY（括号深度 0，跳过引号内文本与注释）。

    翻页能不能稳就取决于它：没有顶层排序时 `LIMIT n OFFSET m` 的行序由执行引擎自定
    （活库实测：RUM 明细正文无 ORDER BY，相邻两页出过同一行），于是会重行/漏行。
    窗口函数 `OVER (ORDER BY …)` 与子查询里的排序都在括号内，不算。
    """
    depth = 0
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            while i < n:
                if sql[i] == "\\" and quote != "`":
                    i += 2
                    continue
                if sql[i] == quote:
                    break
                i += 1
        elif ch == "-" and sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j
        elif ch == "/" and sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif depth == 0 and _TOP_LEVEL_ORDER_RE.match(sql, i):
            return True
        i += 1
    return False


def _apply_server_pagination(sql: str, page_size: int, page_num: int,
                             ds: dict, identity: dict) -> tuple[str, "int | None", bool]:
    """把已编译的数据集查询改成「取第 N 页」，并统计行总数。

    返回 (分页 SQL, 总数|None, 行序是否确定)。偏移量在这里由页号算出（`(page_num-1)*page_size`），
    调用方不递 offset；页大小已由 `es_pagination.resolve_page` 收到 ≤100。
    总数每页都统计（不只首页）：分页条要拿它算总页数，少了它就只能显“本批 N 行”、
    把“共 20 行”当成全量挂在实际上几万行的明细表上。
    统计口径 = 本次可执行的查询能返回的行数（不拿全表计数冒充）。
    不替正文补 ORDER BY：“按哪些列排”是口径，猜一个就是拿错的序冒充对的页。
    """
    from backend.core.query_executor import validate_sql
    from backend.core.governed_query import governed_execute

    base = _TRAILING_LIMIT_RE.sub("", sql).strip()
    page_offset = max(0, (int(page_num) - 1) * int(page_size))

    count_sql = f"SELECT COUNT(*) AS cnt FROM ({base}) AS _ds_cnt"
    ok, msg = validate_sql(count_sql, require_limit=False)
    if not ok:
        raise ValueError(f"行数统计 SQL 校验失败: {msg}")
    try:
        counted = governed_execute(
            count_sql, int(ds.get("datasource_id") or 0) or None,
            int(identity.get("user_id") or 0),
            int(identity.get("workspace_id") or 0),
            identity.get("username") or "")
    except NoIdentityError:
        raise
    except Exception as e:  # noqa: BLE001  原始报错仅进日志
        logger.error("[dataset] count query failed ds=%s: %s", ds.get("id"), e)
        # 不能静默去掉总数（前端会错读成“共 N 行”），也不能假成 0：带因报错。
        # 措辞不得断言成因（可能是正文不可包裹，也可能是数据源/表当前不可用），
        # 否则会把“源坏了”误报成“你 SQL 写错了”（no-silent-degradation：可诊断）。
        raise ValueError("分页的行数统计失败：统计查询在数据源上未执行成功"
                         "（可能是该正文形态不支持 COUNT 包裹，或数据源/物理表当前不可用）。"
                         "请在数据集页确认该正文能正常取数；若它是统计汇总结果，"
                         "请关闭数据集的「支持分页」。") from e
    total: int | None = None
    rows = counted.get("rows") or []
    if rows:
        first = rows[0]
        raw = first.get("cnt") or first.get("count(*)") or first.get("COUNT(*)") \
            or (list(first.values())[0] if first else 0)
        try:
            total = int(raw)
        except (TypeError, ValueError):
            total = None

    # 行序确定性与分页参数无关，但决定翻出去的两页会不会是同一批行：
    # 没有顶层 ORDER BY 就如实回 false，由前端在分页条上说出“翻页可能重行/漏行”
    return (f"{base} LIMIT {int(page_size)} OFFSET {page_offset}", total,
            _has_top_level_order_by(base))


def _scoped_sql(sql: str, where: str, limit: int) -> str:
    """行范围 scope 以子查询包裹叠加（只收紧不放宽）。

    SLS/Presto 拒子查询内的 WITH：编译产物若是顶层 WITH 形状（漏斗/两级聚合），
    必须把 CTE 前缀提到语句最前，否则一配 scope 就 100% 报 `logstore <cte> does not exist`
    （2026-12-15 实测；执行口与 explain 口共用本函数，保证“所见即所执行”）。
    """
    from backend.semantics.dataset_compiler import hoist_top_level_with

    head, main = hoist_top_level_with(sql)
    return (f"{head}\n" if head else "") + \
        f"SELECT * FROM ({main}) AS _ds_scoped{where} LIMIT {limit}"


def _build_where(filters: list[dict]) -> str:
    parts = []
    for f in filters:
        field, op, value = str(f["field"]), str(f.get("op") or "eq"), f.get("value")
        if not _FIELD_RE.match(field) or op not in _OPS:
            continue
        col = f"`{field}`"
        if op == "in" and isinstance(value, (list, tuple)):
            vals = ", ".join(_sql_str(v) for v in value[:100])
            if vals:
                parts.append(f"{col} IN ({vals})")
        elif op == "like":
            parts.append(f"{col} LIKE {_sql_str('%' + str(value) + '%')}")
        else:
            sym = {"eq": "=", "ne": "<>", "gt": ">", "gte": ">=",
                   "lt": "<", "lte": "<="}[op]
            lit = value if isinstance(value, (int, float)) else _sql_str(value)
            parts.append(f"{col} {sym} {lit}")
    return (" WHERE " + " AND ".join(parts)) if parts else ""


# ═══════════════════════════════════════════════════════════════════
# 引用关系(看板图表)
# ═══════════════════════════════════════════════════════════════════

def _references(dataset_id: int) -> list[dict]:
    # dashboard_id 必须回带：数据集页「引用」用它拼看板编辑/预览链接，
    # 缺了前端会跳到 /dashboard/editor/undefined 而报「看板不存在」。
    return execute_query(
        "SELECT c.id AS chart_id, c.name AS chart_name, "
        "c.dashboard_id, d.name AS dashboard_name "
        "FROM adh_charts c JOIN adh_dashboards d ON d.id = c.dashboard_id "
        "WHERE c.source_type = 'dataset' AND c.source_id = %s",
        (dataset_id,)) or []


