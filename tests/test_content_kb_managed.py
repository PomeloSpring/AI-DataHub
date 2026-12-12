"""内容知识库标记（``adh_knowledge_bases.is_content_kb``）与归属判据的契约用例。

用户口径（2026-12-12）：知识库以内容管理为主体，稿件**只**同步进内容知识库，
Studio「知识库」面板也只列归属它的条目。做错这四件事中的任何一件，口径就会
悄悄退回成「什么库都算」——而那种退回是**静默**的：面板照样有内容，只是内容错了。

锁住：
1. 迁移 SQL 幂等（加列前查 information_schema、标记按业务名精确命中）且不写死库名；
2. ``kb_docs_service.list_bases()`` 把标记如实透出，缺列按 0 处理（fail-closed，
   绝不把「迁移没跑」读成「全部库都是内容知识库」）；
3. ``content_service.list_articles(kb_names=)`` 只回归属条目：孤儿水位线（条目被删后
   ``adh_content_kb_sync`` 没清，历史上真实存在 26 条）不得借历史行蒙混过关，
   最新一行指向别处的也不算归属；
4. ``content_kb_sync_service.sync_to_kb()`` 对非内容知识库显式 409，且这条闸门排在
   「库不存在 / 不可写」之后 —— 先把配置问题说清楚，再谈归属。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from backend.modules.platform.services import content_kb_sync_service as sync  # noqa: E402
from backend.modules.platform.services import content_service as cs  # noqa: E402
from backend.modules.platform.services import kb_docs_service as kb  # noqa: E402

MIGRATION = os.path.join(os.path.dirname(__file__), "..", "docker", "mysql",
                         "content_kb_managed_migration.sql")
CONTENT_KB = "AI-Datahub内容知识库"


# ── 1. 迁移 SQL：幂等 + 不写死库名 ────────────────────────────────────────────

def _migration_sql() -> str:
    with open(MIGRATION, encoding="utf-8") as f:
        return f.read()


def test_migration_is_idempotent_and_does_not_hardcode_schema():
    sql = _migration_sql()
    # 加列前必须查 information_schema：重复执行不得报 Duplicate column
    assert "information_schema.columns" in sql
    assert "ADD COLUMN" in sql and "is_content_kb" in sql
    assert "NOT NULL DEFAULT 0" in sql, "缺省必须是 0（不认），不是 NULL（会被读成未判定）"
    # 临时存储过程用完即弃，否则重复执行会撞「already exists」
    assert "DROP PROCEDURE IF EXISTS adh_ckb_add_column" in sql
    assert "\nDROP PROCEDURE adh_ckb_add_column;" in sql
    # 标记按业务名精确命中。`IS NULL` 之类兜底判据在 DEFAULT 0 下恒 0 行 —— 等于静默不生效
    assert f"WHERE name = '{CONTENT_KB}'" in sql
    assert "IS NULL" not in sql.split("UPDATE adh_knowledge_bases")[-1]
    # 库由连接配置决定：写死 `USE <库名>` 会静默打到另一套 schema
    assert not any(line.strip().upper().startswith("USE ")
                   for line in sql.splitlines()), "迁移不得写死库名"


@pytest.mark.skipif(os.getenv("ADH_TEST_CONTENT_KB_MYSQL") != "1",
                    reason="需显式启用：连真库核验迁移二次执行 0 变更")
def test_migration_rerun_changes_nothing():
    """二次执行必须 0 变更：列已存在则不再 ADD，标记按业务名命中则受影响行数不再变化。"""
    from backend.common.db import execute_query, execute_write

    col = execute_query(
        "SELECT COLUMN_DEFAULT AS col_default, IS_NULLABLE AS is_nullable "
        "FROM information_schema.columns "
        "WHERE table_schema=DATABASE() AND table_name='adh_knowledge_bases' "
        "AND column_name='is_content_kb'", fetchone=True)
    assert col is not None, "迁移没跑到：列不存在"
    assert str(col["is_nullable"]).upper() == "NO" and str(col["col_default"]) == "0"

    before = execute_query("SELECT is_content_kb, COUNT(*) AS n FROM adh_knowledge_bases "
                           "GROUP BY is_content_kb ORDER BY is_content_kb")
    execute_write("UPDATE adh_knowledge_bases SET is_content_kb = 1 WHERE name = %s", (CONTENT_KB,))
    execute_write("UPDATE adh_knowledge_bases SET is_content_kb = 1 WHERE name = %s", (CONTENT_KB,))
    after = execute_query("SELECT is_content_kb, COUNT(*) AS n FROM adh_knowledge_bases "
                          "GROUP BY is_content_kb ORDER BY is_content_kb")
    assert [(int(r["is_content_kb"]), int(r["n"])) for r in after] == \
        [(int(r["is_content_kb"]), int(r["n"])) for r in before], "二次执行不得改变标记分布"
    assert any(int(r["is_content_kb"]) == 1 for r in after), "内容知识库标记丢了"


# ── 2. list_bases 透传标记（缺列 fail-closed）─────────────────────────────────

def test_list_bases_passes_through_content_kb_mark(monkeypatch):
    rows = [
        {"name": CONTENT_KB, "description": "", "kb_type": "qmind", "status": "active",
         "source_config": "{}", "qmind_notebook_id": "nb-1", "is_content_kb": 1},
        {"name": "系统知识库", "description": "", "kb_type": "qmind", "status": "active",
         "source_config": "{}", "qmind_notebook_id": "nb-2", "is_content_kb": 0},
    ]
    monkeypatch.setattr(kb, "execute_query", lambda sql, params=None, fetchone=False: rows)
    by = {b["name"]: b for b in kb.list_bases()}
    assert by[CONTENT_KB]["is_content_kb"] is True
    assert by["系统知识库"]["is_content_kb"] is False
    # 可写性与标记是两件事：系统知识库照样 can_edit（它有人工文档通道），
    # 拒它的是同步入口的归属闸门，不是能力闸门
    assert by["系统知识库"]["can_edit"] is True


def test_list_bases_treats_missing_column_as_not_content_kb(monkeypatch):
    """迁移没跑（列不存在 → 驱动不返回该键）时一个库都不认，绝不回退成「全部都算」。"""
    rows = [{"name": CONTENT_KB, "description": "", "kb_type": "qmind", "status": "active",
             "source_config": "{}", "qmind_notebook_id": "nb-1"}]
    monkeypatch.setattr(kb, "execute_query", lambda sql, params=None, fetchone=False: rows)
    assert kb.list_bases()[0]["is_content_kb"] is False


def test_content_kb_names_is_the_single_source_of_truth(monkeypatch):
    seen = {}

    def _q(sql, params=None, fetchone=False):
        seen["sql"] = sql
        return [{"name": CONTENT_KB}, {"name": ""}]

    monkeypatch.setattr(kb, "execute_query", _q)
    assert kb.content_kb_names() == [CONTENT_KB], "空名不得进清单（那会让 IN () 拼出坏 SQL）"
    assert "is_content_kb=1" in seen["sql"], "只认标记列，不按类型/名称推导"


# ── 3. 归属判据：只回最新一行命中的条目，孤儿行不出现 ─────────────────────────

class _ContentDB:
    """把「归属判据」翻译成行过滤的最小替身。

    真库判据在 ``content_service._kb_owned_predicate``：条目在 ``adh_content_kb_sync``
    的**最新一行** kb_name 命中。这里只模拟那一条 —— SQL 里带 EXISTS 谓词就只回
    「最新一行归属目标库」的条目；没有任何水位线行的条目（孤儿）与最新行指向别处的
    条目都不回。不带谓词 = 内容管理页照常看全量。
    """

    def __init__(self, rows, watermarks):
        self.rows = rows
        self.watermarks = watermarks      # {article_id: 最新一行的 kb_name}；没有键 = 孤儿
        self.sqls: list = []
        self.params_log: list = []

    def query(self, sql, params=None, fetchone=False):
        self.sqls.append(sql)
        self.params_log.append(tuple(params or ()))
        names = [p for p in tuple(params or ()) if isinstance(p, str)]
        owned = {aid: name for aid, name in self.watermarks.items() if name in names}
        if "EXISTS (SELECT 1 FROM adh_content_kb_sync" in sql:
            hits = [dict(r) for r in self.rows if owned.get(int(r["id"]))]
        else:
            hits = [dict(r) for r in self.rows]
        return {"n": len(hits)} if fetchone else hits


def _row(aid: int, title: str, **over) -> dict:
    row = {"id": aid, "title": title, "slug": f"slug-{aid}", "status": "published",
           "kind": "markdown", "live_revision_id": aid * 10}
    row.update(over)
    return row


def test_list_articles_kb_names_only_returns_owned_and_drops_orphans(monkeypatch):
    rows = [_row(1, "归属内容库"), _row(2, "最新一行指向系统库"), _row(3, "孤儿（条目已删）")]
    db = _ContentDB(rows, watermarks={1: CONTENT_KB, 2: "系统知识库"})   # 3 没有任何水位线行
    monkeypatch.setattr(cs, "execute_query", db.query)

    res = cs.list_articles(kb_names=[CONTENT_KB], page=1, page_size=20)
    assert [i["id"] for i in res["items"]] == [1]
    assert res["total"] == 1, "COUNT 必须与清单同判据，否则分页会虚报"
    # 谓词必须同时进 COUNT 与 SELECT（COUNT 用的 base 不含 _SELECT 的 JOIN）
    assert all("EXISTS (SELECT 1 FROM adh_content_kb_sync" in s for s in db.sqls), db.sqls

    # 不传 kb_names = 内容管理页照常看全量（存量一行不动）
    res_all = cs.list_articles(page=1, page_size=20)
    assert sorted(i["id"] for i in res_all["items"]) == [1, 2, 3]


def test_list_articles_kb_names_empty_is_fail_closed(monkeypatch):
    """传空列表 = 一个库都不认，回空页而不是全量（回退成全量会把系统库内容当内容条目）。"""
    called = {"n": 0}

    def _boom(*a, **k):
        called["n"] += 1
        raise AssertionError("空归属清单时不得发查询（fail-closed）")

    monkeypatch.setattr(cs, "execute_query", _boom)
    res = cs.list_articles(kb_names=[], page=1, page_size=20)
    assert res == {"items": [], "total": 0, "page": 1, "page_size": 20}
    assert called["n"] == 0


def test_kb_owned_predicate_keys_on_latest_watermark_row():
    sql, params = cs._kb_owned_predicate([CONTENT_KB, "另一个内容库"])
    assert "EXISTS" in sql and "adh_content_kb_sync" in sql
    assert "ORDER BY s4.id DESC LIMIT 1" in sql, "必须是**最新一行**，不是任意历史行"
    assert params == [CONTENT_KB, "另一个内容库"]
    # 不得引用 _SELECT 的 JOIN 别名 s（COUNT 用的 base 不含那个 JOIN → 会报未知列）
    assert "s.kb_name" not in sql and " s." not in sql


def test_articles_by_ids_applies_the_same_ownership_predicate(monkeypatch):
    rows = [_row(1, "归属内容库"), _row(2, "最新一行指向系统库")]
    db = _ContentDB(rows, watermarks={1: CONTENT_KB, 2: "系统知识库"})
    monkeypatch.setattr(cs, "execute_query", db.query)

    got = cs.articles_by_ids([1, 2, "abc"], kb_names=[CONTENT_KB])
    assert [a["id"] for a in got] == [1], "发送复验与清单必须同一判据"
    # 非法 id 由服务层丢弃（不是把整批拒掉），查不到由调用方显式拒
    assert cs.articles_by_ids(["abc"], kb_names=[CONTENT_KB]) == []
    assert cs.articles_by_ids([1], kb_names=[]) == [], "空归属清单同样 fail-closed"
    # 状态值必须参数化：裸拼进 SQL 会让 MySQL 把 'draft' 当列名解析
    # （真机 500：Unknown column 'draft' in 'where clause'；替身不执行 SQL，不锁就会再犯）
    assert all(cs.STATUS_DRAFT not in s for s in db.sqls), db.sqls
    assert any(cs.STATUS_DRAFT in p for p in db.params_log), db.params_log


# ── 4. 同步入口收窄：非内容知识库显式 409 ────────────────────────────────────

class _StubKb:
    KbDocError = kb.KbDocError

    def __init__(self, bases):
        self.bases = bases
        self.created: list = []
        self.saved: list = []

    def list_bases(self):
        return self.bases

    def content_kb_names(self):
        return [b["name"] for b in self.bases if b.get("is_content_kb")]

    def tree(self, kb_name):
        return {"nodes": [], "doc_count": 0, "folder_count": 0, "flat": True, "base": {}}

    def read_doc(self, kb_name, source_id):
        return {"source_id": source_id, "content": ""}

    def create_doc(self, kb_name, title, content, parent_id, actor, *, for_sync=False):
        self.created.append((kb_name, title))
        return {"source_id": "new-1", "title": title, "warnings": [], "message": "已新建文档"}

    def save_doc_for_sync(self, kb_name, source_id, content, *, actor=""):
        self.saved.append((kb_name, source_id))
        return {"source_id": "upd-1", "previous_source_id": source_id, "title": "x.md",
                "warnings": [], "message": "已更新语料"}

    def delete_source_for_sync(self, kb_name, source_id, *, actor=""):
        return {"deleted": True, "title": "x.md"}


def _patch_sync(monkeypatch, stub_kb):
    article = {"id": 11, "slug": "scan-accuracy", "status": "published",
               "kind": "markdown", "live_revision_id": 88, "version": 3}

    def _q(sql, params=None, fetchone=False):
        s = " ".join(str(sql).split())
        if s.startswith("SELECT id, slug, status, kind, live_revision_id, version"):
            return dict(article)
        if s.startswith("SELECT id FROM adh_knowledge_bases WHERE name="):
            return {"id": 5}
        return None if fetchone else []      # 水位线查询：从未同步过

    monkeypatch.setattr(sync, "execute_query", _q)
    monkeypatch.setattr(sync, "execute_write", lambda sql, params=None: 1)
    monkeypatch.setattr(sync, "kb", stub_kb)
    monkeypatch.setattr(cs, "get_article", lambda **kw: {
        "slug": "scan-accuracy", "title": "口内扫描精度", "summary": "摘要", "body": "正文一段",
        "category_label": "技术白皮书", "tags": [], "kind": "markdown",
        "published_at": "2026-11-04 16:56", "version": 3, "live_revision_id": 88})


def test_sync_refuses_non_content_kb_after_availability_check(monkeypatch):
    """归属闸门排在可用性之后：库不可写先说不可写，库可写才谈「不是内容知识库」。"""
    bases = [
        {"name": CONTENT_KB, "kb_type": "qmind", "status": "active",
         "supports_docs": True, "can_edit": True, "reason": "", "is_content_kb": True},
        {"name": "系统知识库", "kb_type": "qmind", "status": "active",
         "supports_docs": True, "can_edit": True, "reason": "", "is_content_kb": False},
        {"name": "停用库", "kb_type": "qmind", "status": "disabled",
         "supports_docs": True, "can_edit": False, "reason": "知识库状态是「disabled」，未启用",
         "is_content_kb": False},
    ]
    stub = _StubKb(bases)
    _patch_sync(monkeypatch, stub)

    # 停用库：先被可用性拒（说清是配置问题），不是先谈归属
    with pytest.raises(sync.SyncError) as exc:
        sync.sync_to_kb("scan-accuracy", "停用库", actor="editor")
    assert "未启用" in exc.value.detail and "内容知识库" not in exc.value.detail

    # 系统知识库：可用但不是内容知识库 → 409 + 现有内容知识库清单
    with pytest.raises(sync.SyncError) as exc:
        sync.sync_to_kb("scan-accuracy", "系统知识库", actor="editor")
    assert exc.value.status == 409
    assert "只同步到内容知识库" in exc.value.detail and CONTENT_KB in exc.value.detail
    assert not stub.created and not stub.saved, "被拒不许已经动过云端"

    # 内容知识库：放行（收窄的是目标集合，不是把同步关掉）
    out = sync.sync_to_kb("scan-accuracy", CONTENT_KB, actor="editor")
    assert out["kb_name"] == CONTENT_KB and stub.created