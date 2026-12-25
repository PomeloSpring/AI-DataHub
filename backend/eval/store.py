"""评测用例与运行结果的持久化（MySQL 元库）。

与 ``observability.store`` 的**关键差别**：那边是可观测旁路，写失败只记日志；
这里是**质量门禁的真值源**，写失败必须抛 ``EvalStoreError`` —— 结果丢了却说
"评测通过"就是典型的降级掩盖（no-silent-degradation §1）。调用方（API / Celery）
拿到异常后要显式报给用户，不得吞掉继续跑。

用例是 DB 管理的（页面可增删改查），因此这里的读写都是唯一入口；
``case_key`` 是跨版本对比的稳定标识，同 suite 内唯一。
"""

from __future__ import annotations

import json
import logging
import uuid

logger = logging.getLogger("eval.store")


class EvalStoreError(RuntimeError):
    """评测数据读写失败。必须显式暴露给用户，不得静默降级。"""


def _conn():
    from backend.common.db.metadata_db import get_metadata_conn
    return get_metadata_conn()


def _loads(val, default):
    if val is None or val == "":
        return default
    if isinstance(val, (dict, list)):
        return val
    try:
        return json.loads(val)
    except (TypeError, ValueError):
        return default


def _row(row) -> dict:
    """DB 行 → dict，并把 JSON 列解析出来。"""
    d = dict(row)
    for k in ("payload", "expected", "by_tag", "by_source", "regression", "sources"):
        if k in d:
            d[k] = _loads(d[k], {} if k != "regression" else {})
    return d


def _exec(sql: str, params: tuple = (), *, fetchone=False, fetchall=False):
    """执行 SQL；任何异常都包成 EvalStoreError 抛出（fail-loud）。

    返回值：读语句回行/行列表；**写语句回受影响行数**。
    写语句不能回 None —— 否则调用方 `bool(_exec(...))` 恒为 False，
    接口会把"删成功"报成"deleted:false"，是个骗人的假失败。
    """
    try:
        conn = _conn()
    except Exception as e:  # noqa: BLE001
        raise EvalStoreError(f"评测库连接失败: {e}") from e
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            if fetchone:
                r = cur.fetchone()
                out = _row(r) if r else None
            elif fetchall:
                out = [_row(r) for r in cur.fetchall()]
            else:
                out = int(cur.rowcount or 0)
        conn.commit()
        return out
    except EvalStoreError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception("[eval.store] SQL 执行失败")
        raise EvalStoreError(f"评测数据读写失败: {e}") from e
    finally:
        conn.close()


# ═══════════════════════════════════════════════════════════════════════════
# 用例 CRUD（页面调用）
# ═══════════════════════════════════════════════════════════════════════════

_CASE_COLS = ("id, case_key, suite, question, capability, case_status, status_note, tags, "
              "payload, expected, note, is_active, sort, created_by, created_at, updated_at")

#: 运行记录筛选取值域（与 ``adh_eval_runs`` 注释列同源）
RUN_STATUSES = ("queued", "running", "done", "failed")
RUN_TRIGGERS = ("manual", "celery", "ci")
#: 门禁视角：passed=跑完且双口径都过；breached=跑完但相对回退或低于绝对下限
GATE_VIEWS = ("all", "passed", "breached")
#: 启停用视角
ACTIVE_VIEWS = ("all", "enabled", "disabled")
#: 逐用例结果视角
RESULT_VIEWS = ("all", "failed", "passed")


def _one(value: str) -> str:
    return str(value or "").strip()


def _choice(name: str, value: str, allowed: tuple) -> str:
    """下拉筛选取值归一：空值=不设条件，未知取值 fail-loud。

    把未知值静默当“全部”是最坑的一种掩盖：用户选了个不存在的状态，
    看到全量结果会以为筛选已生效。
    """
    v = _one(value)
    if not v:
        return ""
    if v not in allowed:
        raise ValueError(f"{name} 无效：{value!r}，应为 {list(allowed)} 之一")
    return v


def _dates(date_from: str = "", date_to: str = "") -> tuple[str, str]:
    """日期边界归一（``YYYY-MM-DD``）：格式错就报错，不静默丢掉条件。"""
    from datetime import datetime
    out = []
    for label, raw in (("date_from", date_from), ("date_to", date_to)):
        v = _one(raw)
        if not v:
            out.append("")
            continue
        try:
            datetime.strptime(v, "%Y-%m-%d")
        except ValueError:
            raise ValueError(f"{label} 格式无效：{raw!r}，应为 YYYY-MM-DD") from None
        out.append(v)
    if out[0] and out[1] and out[0] > out[1]:
        raise ValueError(f"date_from {out[0]} 晚于 date_to {out[1]}")
    return out[0], out[1]


def _cases_where(suite: str = "", tags: str = "", active_only: bool = True,
                 case_status: str = "", capability: str = "", keyword: str = "",
                 active: str = "") -> tuple[str, list]:
    """用例清单/计数**共用**的谓词构造器（一处口径，避免清单与 total 不同源）。

    ``active_only`` 是历史内部调用方（runner / evolution）用的布尔开关；页面用
    三态 ``active``（all/enabled/disabled）。两者都给出时 ``active`` 优先。
    """
    from backend.eval.contract import SUITES
    from backend.eval.gate import CAPABILITIES, CASE_STATUSES

    cond, params = [], []
    suite = _one(suite)
    if suite:
        if suite not in SUITES:
            raise ValueError(f"suite 无效：{suite!r}，应为 {list(SUITES)}")
        cond.append("suite = %s")
        params.append(suite)
    view = _choice("active", active or ("enabled" if active_only else "all"), ACTIVE_VIEWS)
    if view == "enabled":
        cond.append("is_active = 1")
    elif view == "disabled":
        cond.append("is_active = 0")
    case_status = _one(case_status)
    if case_status:
        if case_status not in CASE_STATUSES:
            raise ValueError(f"case_status 无效：{case_status!r}，应为 {list(CASE_STATUSES)}")
        cond.append("case_status = %s")
        params.append(case_status)
    capability = _one(capability)
    if capability:
        if capability not in CAPABILITIES:
            raise ValueError(f"capability 无效：{capability!r}，应为 {list(CAPABILITIES)}")
        cond.append("capability = %s")
        params.append(capability)
    if _one(tags):
        for t in [x.strip() for x in tags.split(",") if x.strip()]:
            cond.append("FIND_IN_SET(%s, tags)")
            params.append(t)
    kw = _one(keyword)
    if kw:
        like = f"%{kw}%"
        cond.append("(question LIKE %s OR case_key LIKE %s OR note LIKE %s OR tags LIKE %s)")
        params += [like, like, like, like]
    where = ("WHERE " + " AND ".join(cond)) if cond else ""
    return where, params


def list_cases(suite: str = "", tags: str = "", active_only: bool = True,
               case_status: str = "", capability: str = "", keyword: str = "",
               active: str = "") -> list[dict]:
    where, params = _cases_where(suite=suite, tags=tags, active_only=active_only,
                                 case_status=case_status, capability=capability,
                                 keyword=keyword, active=active)
    return _exec(f"SELECT {_CASE_COLS} FROM adh_eval_cases {where} ORDER BY suite, sort, id",
                 tuple(params), fetchall=True) or []


def count_cases(**filters) -> int:
    where, params = _cases_where(**filters)
    row = _exec(f"SELECT COUNT(*) AS total FROM adh_eval_cases {where}", tuple(params), fetchone=True)
    return int((row or {}).get("total") or 0)


def page_cases(page: int = 1, page_size: int = 25, **filters) -> dict:
    """服务端分页取用例：total 来自 COUNT(*)，不是当页条数。

    历史实现把全表拉回前端切片，184 条用例一次进 DOM，检索条件也只能在
    「已加载的那一屏」里找 —— 换页/换层后结果口径不明，这里改为谓词下推。
    """
    page = max(1, int(page or 1))
    page_size = max(1, min(int(page_size or 25), 200))
    total = count_cases(**filters)
    where, params = _cases_where(**filters)
    rows = _exec(
        f"SELECT {_CASE_COLS} FROM adh_eval_cases {where} ORDER BY suite, sort, id "
        "LIMIT %s OFFSET %s",
        tuple(params) + (page_size, (page - 1) * page_size), fetchall=True) or []
    return {"items": rows, "total": total, "page": page, "page_size": page_size}


def case_tag_options() -> list[dict]:
    """标签候选（值 + 用例数）：页面据此渲染下拉，不让人手抄标签串。

    标签在库里是逗号分隔的自由串（评测 tag 分桶口径），这里摊平成清单；
    计数按**全量**算而不随当前筛选变 —— 下拉选项跳来跳去会让用户以为标签被删了。
    """
    rows = _exec("SELECT tags FROM adh_eval_cases", (), fetchall=True) or []
    counter: dict[str, int] = {}
    for r in rows:
        for t in [x.strip() for x in str(r.get("tags") or "").split(",") if x.strip()]:
            counter[t] = counter.get(t, 0) + 1
    return [{"value": k, "count": v}
            for k, v in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))]


def get_case(case_id: int) -> dict | None:
    return _exec(f"SELECT {_CASE_COLS} FROM adh_eval_cases WHERE id=%s", (int(case_id),), fetchone=True)


def get_case_by_key(suite: str, case_key: str) -> dict | None:
    return _exec(f"SELECT {_CASE_COLS} FROM adh_eval_cases WHERE suite=%s AND case_key=%s",
                 (suite, case_key), fetchone=True)


def create_case(data: dict, created_by: str = "") -> int:
    """新建用例。case_key 冲突时抛 EvalStoreError（不静默覆盖别人的用例）。"""
    from backend.eval.contract import CaseContractError, normalize_case
    try:
        case = normalize_case({**data, "is_active": data.get("is_active", 1)})
    except CaseContractError:
        raise
    if get_case_by_key(case.suite, case.case_key):
        raise EvalStoreError(f"用例标识「{case.case_key}」在 {case.suite} 集内已存在，请换一个")
    _exec(
        "INSERT INTO adh_eval_cases (case_key, suite, question, capability, case_status, "
        "status_note, tags, payload, expected, note, is_active, sort, created_by) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (case.case_key, case.suite, case.question, case.capability, case.case_status,
         case.status_note, ",".join(case.tags),
         json.dumps(case.payload, ensure_ascii=False, default=str),
         json.dumps(case.expected, ensure_ascii=False, default=str),
         case.note, case.is_active, int(data.get("sort") or 0), created_by))
    row = get_case_by_key(case.suite, case.case_key)
    return int(row["id"]) if row else 0


def update_case(case_id: int, data: dict) -> bool:
    """更新用例，返回是否真的改动了行。"""
    from backend.eval.contract import CaseContractError, normalize_case
    old = get_case(case_id)
    if not old:
        raise EvalStoreError(f"用例 {case_id} 不存在")
    merged = {**old, **data, "id": old["id"], "case_key": data.get("case_key", old["case_key"])}
    try:
        case = normalize_case(merged)
    except CaseContractError:
        raise
    dup = get_case_by_key(case.suite, case.case_key)
    if dup and int(dup["id"]) != int(case_id):
        raise EvalStoreError(f"用例标识「{case.case_key}」在 {case.suite} 集内已被 {dup['id']} 占用")
    _exec(
        "UPDATE adh_eval_cases SET case_key=%s, suite=%s, question=%s, capability=%s, "
        "case_status=%s, status_note=%s, tags=%s, payload=%s, "
        "expected=%s, note=%s, is_active=%s, sort=%s WHERE id=%s",
        (case.case_key, case.suite, case.question, case.capability, case.case_status,
         case.status_note, ",".join(case.tags),
         json.dumps(case.payload, ensure_ascii=False, default=str),
         json.dumps(case.expected, ensure_ascii=False, default=str),
         case.note, case.is_active, int(merged.get("sort") or 0), int(case_id)))
    return True  # 上面查到旧行且无重复冲突，UPDATE 必然作用到该行


def set_case_active(case_id: int, active: bool) -> bool:
    """启/停用用例，返回是否真的改动了行。"""
    return _exec("UPDATE adh_eval_cases SET is_active=%s WHERE id=%s",
                 (1 if active else 0, int(case_id))) > 0


def delete_case(case_id: int) -> bool:
    """硬删除用例，返回是否真的删掉了行。历史运行结果保留（按 case_key 关联），
    对比时可诊断为"已删"。"""
    return _exec("DELETE FROM adh_eval_cases WHERE id=%s", (int(case_id),)) > 0


# ═══════════════════════════════════════════════════════════════════════════
# 运行记录与结果
# ═══════════════════════════════════════════════════════════════════════════

def create_run(suite: str, trigger_type: str = "manual", created_by: str = "",
               run_key: str = "") -> int:
    """创建一条 queued 运行记录，返回 run_id。run_key 幂等：重复投递不重复建。"""
    key = run_key or f"eval-{uuid.uuid4().hex[:16]}"
    existing = _exec("SELECT id, status FROM adh_eval_runs WHERE run_key=%s", (key,), fetchone=True)
    if existing:
        return int(existing["id"])
    _exec(
        "INSERT INTO adh_eval_runs (run_key, suite, trigger_type, status, created_by, started_at) "
        "VALUES (%s,%s,%s,'queued',%s, NOW())",
        (key, suite, trigger_type, created_by))
    row = _exec("SELECT id FROM adh_eval_runs WHERE run_key=%s", (key,), fetchone=True)
    return int(row["id"]) if row else 0


def mark_run_running(run_id: int) -> None:
    _exec("UPDATE adh_eval_runs SET status='running', started_at=NOW() WHERE id=%s", (int(run_id),))


def finish_run(run_id: int, *, total: int, passed: int, accuracy: float,
               by_tag: dict, by_source: dict, baseline_run_id=None,
               baseline_ok: bool = True, regression: dict | None = None,
               floor_ok: bool = True, gate_verdict: str = "",
               active_count: int = 0, known_defect_count: int = 0,
               retired_count: int = 0, error: str = "",
               live_metrics: dict | None = None) -> None:
    """落一条运行的最终结果。

    error 非空表示运行级失败（如适配器异常）——照样落库并置 status='failed'，
    绝不静默留下一条“看起来跑过了”的记录。

    ``baseline_ok``（相对回退）与 ``floor_ok``（绝对下限）是两个正交口径，
    各存各列不得顶替：只存相对会造成“长期坏掉却报绿”（已发生的真实事故）。
    ``retired_count`` 一并落库，使“退役了多少”在历史运行里也可审计。

    ``live_metrics``：`runner --live` 真机回合产出的阶段门度量（正文装载率 / 自发调用 /
    委派耗时）。**没跑真机档一律留 NULL，不写空 dict** —— “本次没有真机回合”与
    “跑了但零观测”是两件事，混写会让下一个人把没跑读成跑过（阶段门 C 的装载率判据
    就靠这一列被复核）。迁移：docker/mysql/eval_live_metrics_migration.sql。
    """
    status = "failed" if error else "done"
    _exec(
        "UPDATE adh_eval_runs SET status=%s, total=%s, passed=%s, accuracy=%s, by_tag=%s, "
        "by_source=%s, baseline_run_id=%s, baseline_ok=%s, regression=%s, "
        "floor_ok=%s, gate_verdict=%s, active_count=%s, known_defect_count=%s, retired_count=%s, "
        "error=%s, finished_at=NOW() WHERE id=%s",
        (status, int(total), int(passed), float(accuracy),
         json.dumps(by_tag or {}, ensure_ascii=False, default=str),
         json.dumps(by_source or {}, ensure_ascii=False, default=str),
         int(baseline_run_id) if baseline_run_id else None,
         1 if baseline_ok else 0,
         json.dumps(regression or {}, ensure_ascii=False, default=str),
         1 if floor_ok else 0, gate_verdict or "", int(active_count),
         int(known_defect_count), int(retired_count),
         (error or "")[:1024], int(run_id)))
    if live_metrics is None:
        return
    # 单独一条 UPDATE 而不并进上面那句：迁移未应用（列不存在）时运行结论照常落库，
    # 只是度量缺失 —— 但必须 WARNING 把事实暴露出去，不得静默丢掉门禁数据。
    try:
        _exec("UPDATE adh_eval_runs SET live_metrics=%s WHERE id=%s",
              (json.dumps(live_metrics, ensure_ascii=False, default=str), int(run_id)))
    except Exception as e:  # noqa: BLE001
        logger.warning("真机度量落库失败（运行结论已落库，仅 live_metrics 缺失；"
                       "请确认已应用 docker/mysql/eval_live_metrics_migration.sql）: %s", e)


def save_results(run_id: int, results: list) -> None:
    """批量落逐用例结果（同一事务；冲突按 run_id+case_key 幂等覆盖）。"""
    if not results:
        return
    rows = []
    for r in results:
        rows.append((
            int(run_id), r.case_key, r.suite, 1 if r.passed else 0,
            (r.reason or "")[:1024],
            None if r.score is None else float(r.score),
            json.dumps(r.sources or {}, ensure_ascii=False, default=str),
            int(r.duration_ms or 0)))
    try:
        conn = _conn()
    except Exception as e:  # noqa: BLE001
        raise EvalStoreError(f"评测库连接失败: {e}") from e
    try:
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO adh_eval_results "
                "(run_id, case_key, suite, passed, reason, score, sources, duration_ms) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE passed=VALUES(passed), reason=VALUES(reason), "
                "score=VALUES(score), sources=VALUES(sources), duration_ms=VALUES(duration_ms)",
                rows)
        conn.commit()
    except Exception as e:  # noqa: BLE001
        logger.exception("[eval.store] 落逐用例结果失败")
        raise EvalStoreError(f"评测结果落库失败: {e}") from e
    finally:
        conn.close()


def get_run(run_id: int) -> dict | None:
    return _exec("SELECT * FROM adh_eval_runs WHERE id=%s", (int(run_id),), fetchone=True)


def _runs_where(suite: str = "", status: str = "", trigger: str = "", gate: str = "",
                keyword: str = "", date_from: str = "", date_to: str = "") -> tuple[str, list]:
    """运行记录清单/计数共用谓词（同 ``_cases_where``，不让 total 与 items 两套口径）。"""
    from backend.eval.contract import SUITES

    cond, params = [], []
    suite = _one(suite)
    if suite:
        if suite not in SUITES + ("all",):
            raise ValueError(f"suite 无效：{suite!r}，应为 all 或 {list(SUITES)}")
        cond.append("suite = %s")
        params.append(suite)
    status = _choice("status", status, ("all",) + RUN_STATUSES)
    if status and status != "all":
        cond.append("status = %s")
        params.append(status)
    trigger = _choice("trigger", trigger, ("all",) + RUN_TRIGGERS)
    if trigger and trigger != "all":
        cond.append("trigger_type = %s")
        params.append(trigger)
    gate = _choice("gate", gate, GATE_VIEWS)
    if gate == "passed":
        cond.append("status = 'done' AND baseline_ok = 1 AND floor_ok = 1")
    elif gate == "breached":
        cond.append("status = 'done' AND (baseline_ok = 0 OR floor_ok = 0)")
    kw = _one(keyword)
    if kw:
        like = f"%{kw}%"
        if kw.isdigit():
            # 纯数字兼顾运行 id（从轨迹/告警里拿到 id 直接粘进搜索框就能定位）
            cond.append("(run_key LIKE %s OR created_by LIKE %s OR id = %s)")
            params += [like, like, int(kw)]
        else:
            cond.append("(run_key LIKE %s OR created_by LIKE %s)")
            params += [like, like]
    start, end = _dates(date_from, date_to)
    # 排队/未写结束时间的行也要能被时间范围命中，故用 COALESCE 回退创建时间
    stamp = "COALESCE(finished_at, started_at, created_at)"
    if start:
        cond.append(f"{stamp} >= %s")
        params.append(f"{start} 00:00:00")
    if end:
        cond.append(f"{stamp} < DATE_ADD(%s, INTERVAL 1 DAY)")
        params.append(end)
    where = ("WHERE " + " AND ".join(cond)) if cond else ""
    return where, params


def page_runs(page: int = 1, page_size: int = 20, **filters) -> dict:
    """服务端分页取运行记录（id DESC 全序，相邻页不重行不漏行）。"""
    page = max(1, int(page or 1))
    page_size = max(1, min(int(page_size or 20), 200))
    where, params = _runs_where(**filters)
    row = _exec(f"SELECT COUNT(*) AS total FROM adh_eval_runs {where}", tuple(params), fetchone=True)
    rows = _exec(
        f"SELECT * FROM adh_eval_runs {where} ORDER BY id DESC LIMIT %s OFFSET %s",
        tuple(params) + (page_size, (page - 1) * page_size), fetchall=True) or []
    return {"items": rows, "total": int((row or {}).get("total") or 0),
            "page": page, "page_size": page_size}


#: 逐用例结果列：结果表只存判定事实（不冗余契约/问句），这里用 LEFT JOIN
#: 从用例表现取 —— 否则前端只能靠“已加载的那一页用例” join，分页后大量行拿不到
#: 问句/契约，就地处置（转候选/标缺陷）因找不到用例而失灵。
_RESULTS_COLS = (
    "r.run_id, r.case_key, r.suite, r.passed, r.reason, r.score, r.sources, r.duration_ms, "
    "c.id AS case_id, c.capability, c.question, c.case_status, "
    "IFNULL(NULLIF(JSON_UNQUOTE(JSON_EXTRACT(c.payload, '$.datasource_name')), 'null'), '') "
    "AS datasource_name"
)
_RESULTS_FROM = ("FROM adh_eval_results r LEFT JOIN adh_eval_cases c "
                 "ON c.suite = r.suite AND c.case_key = r.case_key")


def _results_where(run_id: int, state: str = "", keyword: str = "") -> tuple[str, list]:
    cond, params = ["r.run_id = %s"], [int(run_id)]
    view = _choice("state", state, RESULT_VIEWS)
    if view == "failed":
        cond.append("r.passed = 0")
    elif view == "passed":
        cond.append("r.passed = 1")
    kw = _one(keyword)
    if kw:
        like = f"%{kw}%"
        cond.append("(r.case_key LIKE %s OR r.reason LIKE %s OR c.question LIKE %s)")
        params += [like, like, like]
    return "WHERE " + " AND ".join(cond), params


def get_results(run_id: int, only_failed: bool = False) -> list[dict]:
    where, params = _results_where(run_id, state="failed" if only_failed else "all")
    return _exec(
        f"SELECT {_RESULTS_COLS} {_RESULTS_FROM} {where} ORDER BY r.passed, r.case_key",
        tuple(params), fetchall=True) or []


def page_results(run_id: int, state: str = "all", keyword: str = "",
                 page: int = 1, page_size: int = 50) -> dict:
    """分页取逐用例结果，并附**运行级**通过/失败计数（不受当页筛选影响）。

    运行一次可返 88+ 条结果，旧实现全量塞进抽屉并把失败平铺；这里把
    「只看失败 / 按词检索 / 翻页」下推 SQL，同时保留运行级分母，避免
    筛完后的条数被当成“本次共几条”。
    """
    page = max(1, int(page or 1))
    page_size = max(1, min(int(page_size or 50), 500))
    where, params = _results_where(run_id, state=state, keyword=keyword)
    total = _exec(f"SELECT COUNT(*) AS total {_RESULTS_FROM} {where}", tuple(params), fetchone=True)
    rows = _exec(
        f"SELECT {_RESULTS_COLS} {_RESULTS_FROM} {where} ORDER BY r.passed, r.case_key "
        "LIMIT %s OFFSET %s",
        tuple(params) + (page_size, (page - 1) * page_size), fetchall=True) or []
    # 运行级分母：抽屉头部要回答“跑多少、挂多少”，不能用筛选后的数字冒充
    stat = _exec(
        "SELECT COUNT(*) AS total, SUM(passed = 1) AS passed, SUM(passed = 0) AS failed "
        "FROM adh_eval_results WHERE run_id=%s", (int(run_id),), fetchone=True) or {}
    return {"items": rows, "total": int((total or {}).get("total") or 0),
            "page": page, "page_size": page_size,
            "run_total": int(stat.get("total") or 0),
            "run_passed": int(stat.get("passed") or 0),
            "run_failed": int(stat.get("failed") or 0)}


def latest_done_run(suite: str, exclude_run_id=None) -> dict | None:
    """最近一条已完成运行，用作默认基线（发布前检查）。"""
    if exclude_run_id:
        return _exec(
            "SELECT * FROM adh_eval_runs WHERE suite=%s AND status='done' AND id<>%s "
            "ORDER BY id DESC LIMIT 1", (suite, int(exclude_run_id)), fetchone=True)
    return _exec(
        "SELECT * FROM adh_eval_runs WHERE suite=%s AND status='done' ORDER BY id DESC LIMIT 1",
        (suite,), fetchone=True)


# ═══════════════════════════════════════════════════════════════════════
# 门禁策略与覆盖矩阵
# ═══════════════════════════════════════════════════════════════════════

def list_gate_policies() -> list[dict]:
    """全部门禁策略（页面可编辑，能力级行覆盖层级的整体行）。"""
    return _exec(
        "SELECT id, suite, capability, floor_accuracy, min_cases, max_live_cases_per_run, "
        "enabled, updated_by, updated_at FROM adh_eval_gate_policy "
        "ORDER BY suite, capability", (), fetchall=True) or []


def upsert_gate_policy(data: dict, updated_by: str = "") -> dict:
    """按 (suite, capability) 幂等写入策略。不合法由 ``gate.check_policy`` 抛错，不默认成“通过”。"""
    from backend.eval.gate import GateError, check_policy
    row = check_policy(data)
    if row["suite"] not in _known_suites():
        raise GateError(f"未知被测层 {row['suite']!r}，应为 {list(_known_suites())}")
    _exec(
        "INSERT INTO adh_eval_gate_policy (suite, capability, floor_accuracy, min_cases, "
        "max_live_cases_per_run, enabled, updated_by) VALUES (%s,%s,%s,%s,%s,%s,%s) "
        "ON DUPLICATE KEY UPDATE floor_accuracy=VALUES(floor_accuracy), "
        "min_cases=VALUES(min_cases), max_live_cases_per_run=VALUES(max_live_cases_per_run), "
        "enabled=VALUES(enabled), updated_by=VALUES(updated_by)",
        (row["suite"], row["capability"], row["floor_accuracy"], row["min_cases"],
         data.get("max_live_cases_per_run"), 1 if row["enabled"] else 0, updated_by))
    return _exec("SELECT id, suite, capability, floor_accuracy, min_cases, "
                 "max_live_cases_per_run, enabled FROM adh_eval_gate_policy "
                 "WHERE suite=%s AND capability=%s",
                 (row["suite"], row["capability"]), fetchone=True) or {}


def delete_gate_policy(policy_id: int) -> bool:
    return _exec("DELETE FROM adh_eval_gate_policy WHERE id=%s", (int(policy_id),)) > 0


def coverage_matrix() -> list[dict]:
    """capability × layer 覆盖矩阵。

    从 ``adh_eval_cases`` 直接算（不落反范式列），避免矩阵与用例表飘移。
    返回每格 ``{suite, capability, total, scored, retired, known_defect}``；
    实跑结果由 ``latest_result_matrix`` 联合得出（本函数只回答“有没有用例”）。
    """
    return _exec(
        """SELECT c.suite, c.capability,
                  COUNT(*) AS total,
                  SUM(CASE WHEN c.case_status IN ('active','known_defect') THEN 1 ELSE 0 END) AS scored,
                  SUM(CASE WHEN c.case_status = 'retired' THEN 1 ELSE 0 END) AS retired,
                  SUM(CASE WHEN c.case_status = 'known_defect' THEN 1 ELSE 0 END) AS known_defect
           FROM adh_eval_cases c GROUP BY c.suite, c.capability""", (), fetchall=True) or []


def latest_result_matrix(suite: str) -> dict:
    """最近一次完成运行的逐用例通过情况，按 capability 聚（联选用例表取契约，不反范式存）。"""
    run = latest_done_run(suite)
    if not run:
        return {}
    rows = _exec(
        "SELECT c.capability, r.passed, COUNT(*) AS total "
        "FROM adh_eval_results r JOIN adh_eval_cases c "
        "  ON c.suite=%s AND c.case_key = r.case_key "
        "WHERE r.run_id=%s AND c.case_status IN ('active','known_defect') "
        "GROUP BY c.capability, r.passed", (suite, int(run["id"])), fetchall=True) or []
    out: dict[str, dict] = {}
    for r in rows:
        cap = r.get("capability") or ""
        b = out.setdefault(cap, {"passed": 0, "total": 0})
        n = int(r.get("total") or 0)
        b["total"] += n
        if int(r.get("passed") or 0):
            b["passed"] += n
    for cap, b in out.items():
        b["accuracy"] = round(b["passed"] / b["total"], 4) if b["total"] else 0.0
        b["run_id"] = int(run["id"])
    return out


def _known_suites() -> tuple:
    from backend.eval.contract import SUITES
    return SUITES
