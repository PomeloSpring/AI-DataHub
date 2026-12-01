"""Phase 6.3 治理强制层 —— RLS/mask 视图化强制行为锁定。

- mask 表达式按方言/引擎生成（null/partial/hash × mysql/pg/sls），未知类型 fail-loud；
  partial 与结果侧 `permission_enforcer._partial_mask` 同口径（首尾各 2 字符）；
- 过滤视图体：hidden 剔除、masked 换表达式、row_filter 进 WHERE；列限制缺列清单拒绝生成；
- 表引用视图化改写：别名保留、无非法双重别名、JOIN 两侧天然覆盖（护栏 §4 行为迁至本层）；
- 视图按会话指纹注册，强制面在会话内真实生效（查询即过滤/脱敏）。
"""

import pyarrow as pa
import pytest

from backend.semantics.execution.session import SessionPool, policy_fingerprint
from backend.semantics.security import (
    PolicyViewManager,
    filtered_view_sql,
    mask_expr,
    rewrite_to_views,
    view_name,
)

# ── mask 表达式按方言/引擎生成 ─────────────────────────────────


def _partial_case(col_text: str, len_fn: str) -> str:
    """预期形状：首尾各保 2 字符、中间打星（长度<=4 全打星）—— 与结果侧 _partial_mask 一致。"""
    return (f"CASE WHEN {len_fn}({col_text}) <= 4 THEN REPEAT('*', {len_fn}({col_text})) "
            f"ELSE CONCAT(LEFT({col_text}, 2), "
            f"REPEAT('*', GREATEST({len_fn}({col_text}) - 4, 0)), RIGHT({col_text}, 2)) END")


def test_mask_expr_by_dialect():
    assert mask_expr("phone", "null", "mysql") == "NULL"
    assert mask_expr("phone", "full", "mysql") == "NULL"          # 敏感基线 full → 置空
    assert mask_expr("phone", "hash", "mysql") == "LEFT(SHA2(phone, 256), 16)"
    assert mask_expr("phone", "hash", "postgres") == "MD5(CAST(phone AS TEXT))"
    # mysql 用 CHAR_LENGTH（LENGTH 在 MySQL 是字节数，中文会多打星）
    assert mask_expr("phone", "partial", "mysql") == _partial_case("phone", "CHAR_LENGTH")
    assert mask_expr("phone", "partial", "pg") == _partial_case("CAST(phone AS TEXT)", "LENGTH")


def test_mask_expr_sls_uses_probed_functions_only():
    """SLS(PG 协议/Presto 子集) 分支：函数写法以**带 FROM 的实机探针**为凭。

    早探针用无 FROM 的常量 SELECT，走了常量折叠路径，把 `LEFT`/`RIGHT`/`REPEAT`/
    `MD5(varchar)` 全判成可用；真实查询里它们分别报 `Function left not registered` /
    `Expected: repeat(double, integer)` / `Expected: md5(varbinary)`——任何投影到
    partial 列的查询整条失败。下面钉住真实查询可用的写法：
      × `LEFT` / `RIGHT` 未注册 → 取子串只用三参 `SUBSTR`；
      × `REPEAT('*', n)` 第一参须 double、星号数会与长度脱钩 → 用 `LPAD('', n, '*')`；
      × `SUBSTR(x, -2)` 不报错但返回整串 → 取尾用 `SUBSTR(x, GREATEST(LENGTH(x)-1, 1), 2)`；
      × `MD5(varchar)` 须 varbinary → `MD5(TO_UTF8(cast))`。
    """
    col = 'CAST("net.ip" AS VARCHAR)'
    length = f"LENGTH({col})"
    expected_partial = (
        f"CASE WHEN {length} <= 4 THEN LPAD('', {length}, '*') "
        f"ELSE CONCAT(SUBSTR({col}, 1, 2), "
        f"SUBSTR(LPAD('', {length}, '*'), 1, GREATEST({length} - 4, 0)), "
        f"SUBSTR({col}, GREATEST({length} - 1, 1), 2)) END"
    )
    partial = mask_expr('"net.ip"', "partial", "postgres", "sls")
    assert partial == expected_partial
    # 禁用函数/写法一个都不能回来（回归时最容易被“顺手简化”带回常量探针的结论）
    for banned in ("LEFT(", "RIGHT(", "REPEAT(", "SUBSTR(" + col + ", -"):
        assert banned not in partial, banned
    assert mask_expr('"net.ip"', "hash", "postgres", "sls") \
        == f"SUBSTR(MD5(TO_UTF8({col})), 1, 16)"
    assert mask_expr('"net.ip"', "null", "postgres", "sls") == "NULL"
    # 族键 postgres 不等于引擎 sls：不传 engine 时仍出 PG 写法（不得串味）
    assert mask_expr('"net.ip"', "hash", "postgres") == 'MD5(CAST("net.ip" AS TEXT))'


def test_mask_expr_unknown_type_fails_loud():
    with pytest.raises(ValueError):
        mask_expr("phone", "plaintext", "mysql")  # 未知类型绝不放行原列


def test_renderer_faithful_gates_ast_rewrite():
    """AST 改写会整句重渲染：不保真就不能进（实测 SLS 上 `now()` → `CURRENT_TIMESTAMP` 会报错）。"""
    from backend.semantics.rls import renderer_faithful

    assert renderer_faithful("select phone from t_emp where region = 'x'", "mysql")
    assert not renderer_faithful(
        'SELECT "net.ip" FROM "logstore-rum" '
        "WHERE \"__time__\" >= to_unixtime(now() - INTERVAL '7 days')", "postgres")
    assert not renderer_faithful("这不是 SQL", "mysql")


def test_renderer_faithful_tolerates_wrapping_whitespace():
    """数据集编译器的包裹形状只差括号后的换行，不得被当成“不保真”。

    历史缺陷：`compile_dataset` 产出 `SELECT * FROM (\n正文\n) AS _ds_base`，渲染回来是
    `FROM (正文)`，旧归一化只折叠连续空白、不消括号/逗号两侧空白 → 判不保真 →
    每一条包装型数据集的列级 mask 全部退化到结果侧兜底（护栏 §7 要的源头脱敏被弱化）。
    """
    from backend.semantics.rls import renderer_faithful

    wrapped = (
        "SELECT * FROM (\n"
        "SELECT COUNT(DISTINCT CASE WHEN online_status = 1 THEN serial_number END) AS online_count "
        "FROM t_product_device_shadow LIMIT 5000\n"
        ") AS _ds_base\nLIMIT 200"
    )
    assert renderer_faithful(wrapped, "mysql")
    # 逗号两侧空白同样属装饰差异
    assert renderer_faithful("select `timestamp`,action,appCode from t order by `timestamp` desc limit 100", "mysql")
    # 但真正的语义改写仍必须被拦（`<>` 之外的函数替换在文本上不可等价）
    assert not renderer_faithful(
        "SELECT DATE_FORMAT(created_at, '%Y-%m') AS m FROM t LIMIT 10", "sls")


# ── 过滤视图体生成 ──────────────────────────────────────────────


def test_filtered_view_sql_no_restriction_returns_none():
    assert filtered_view_sql("t_user") is None
    assert filtered_view_sql("t_user", column_restriction={"hidden": [], "masked": {}}) is None


def test_filtered_view_sql_row_filter_only():
    sql = filtered_view_sql("t_user", row_filter="dept = 'sales'")
    assert sql == "SELECT * FROM t_user WHERE dept = 'sales'"


def test_filtered_view_sql_hidden_dropped_masked_rewritten():
    sql = filtered_view_sql(
        "t_user",
        row_filter="dept = 'sales'",
        column_restriction={"hidden": ["secret"], "masked": {"phone": "partial"}},
        columns=["id", "name", "phone", "secret"],
    )
    assert sql == (
        "SELECT id, name, " + _partial_case("phone", "CHAR_LENGTH") + " AS phone "
        "FROM t_user WHERE dept = 'sales'"
    )
    assert "secret" not in sql.split(" FROM ")[0]  # hidden 列不得出现在投影


def test_filtered_view_sql_column_restriction_requires_columns():
    with pytest.raises(ValueError):
        filtered_view_sql(
            "t_user", column_restriction={"hidden": ["secret"]}, columns=None,
        )


# ── 表引用视图化改写（护栏 §4 行为迁至本层） ────────────────────


def test_rewrite_preserves_aliases_no_double_alias():
    from backend.semantics.sql_guard import parse_query

    sql = "SELECT t1.id FROM t_user t1 JOIN t_user t2 ON t1.id = t2.id"
    out, applied = rewrite_to_views(sql, ["t_user"])
    assert applied == ["t_user"]
    assert "sec_t_user" in out and "AS t1" in out and "AS t2" in out   # 别名保留
    assert "AS t t1" not in out and "AS sec_t_user t1" not in out      # 无非法双重别名
    parse_query(out, "mysql")  # 可再解析 = 语法合法（非法双重别名必致解析失败）


def test_rewrite_covers_both_join_sides_and_subqueries():
    sql = (
        "SELECT * FROM t_user JOIN (SELECT id FROM t_user WHERE x=1) s ON t_user.id = s.id"
    )
    out, applied = rewrite_to_views(sql, ["t_user"])
    assert out.count("sec_t_user") == 2  # FROM 与子查询两侧都覆盖
    assert applied == ["t_user"]


def test_rewrite_no_targets_passthrough():
    sql = "SELECT 1 FROM t_other"
    assert rewrite_to_views(sql, ["t_user"]) == (sql, [])


def test_view_name_disambiguates_from_physical():
    assert view_name("t_user") == "sec_t_user"  # 同名遮蔽会递归，必须区别于物理表名


# ── 会话内强制生效（视图化集成） ────────────────────────────────


def test_policy_views_registered_and_enforced_in_session():
    pool = SessionPool(max_buckets=4)
    mgr = PolicyViewManager(pool=pool)
    policy = {"user_id": 42, "rls": {"t_user": "dept = 'sales'"}}
    fingerprint = policy_fingerprint(policy)

    # 急切解析：先注册底层表，再注册过滤视图
    ctx = pool.get(fingerprint)
    ctx.register_record_batches("t_user", [pa.table({
        "id": [1, 2], "name": ["a", "b"],
        "phone": ["13800000000", "13900000000"],
        "secret": ["s1", "s2"], "dept": ["sales", "hr"],
    }).to_batches()])

    registered = mgr.apply(
        policy,
        {"t_user": {
            "row_filter": "dept = 'sales'",
            "column_restriction": {"hidden": ["secret"], "masked": {"phone": "null"}},
        }},
        columns={"t_user": ["id", "name", "phone", "secret", "dept"]},
    )
    assert registered == ["sec_t_user"]
    assert mgr.view_sql_of(policy, "t_user").startswith("SELECT id, name, NULL AS phone")

    # 会话内查询强制面：行过滤 + hidden 剔除 + mask 生效
    result = ctx.sql("SELECT * FROM sec_t_user").to_pydict()
    assert result["id"] == [1]                       # 行过滤：只剩 sales
    assert "secret" not in result                     # hidden 剔除
    assert result["phone"] == [None]                  # mask(null) 生效

    # 改写后的业务查询引用视图即受强制
    rewritten, _ = rewrite_to_views(
        "SELECT id, name FROM t_user", ["t_user"],
    )
    assert ctx.sql(rewritten).to_pydict() == {"id": [1], "name": ["a"]}
